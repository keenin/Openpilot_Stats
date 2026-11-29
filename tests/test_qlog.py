from __future__ import annotations

from pathlib import Path

import capnp

from op_usage.qlog import (
    CONTROLS_SOURCE,
    GEAR_SOURCE,
    METERS_PER_MILE,
    PARSER_VERSION,
    SELFDRIVE_SOURCE,
    EnabledSample,
    MotionSample,
    StateSample,
    encode_synthetic_qlog,
    engaged_seconds,
    extract_engaged_time,
    extract_engaged_time_from_qlogs,
    extract_speed_miles_from_qlogs,
    integrate_speed_miles,
    load_event_module,
    override_seconds,
    pick_source,
    _load_stub_schema,
)
from op_usage.steady import MS_TO_MPH

NS = 1_000_000_000

# Independent of the bundled stub: cereal Event.valid @67 is outside the union.
_CEREAL_LIKE_SS_ID = "@0xaaaaaaaaaaaaaaa1;"
_CEREAL_LIKE_CS_ID = "@0xaaaaaaaaaaaaaaa2;"
_DEPRECATED_FILE_ID = "@0xbbbbbbbbbbbbbbbb;"


def _union_members(max_ordinal: int = 152) -> str:
    parts: list[str] = []
    for i in range(1, max_ordinal + 1):
        if i == 67:
            continue
        if i == 7:
            parts.append("    controlsState @7 :ControlsState;")
        elif i == 130:
            parts.append("    selfdriveState @130 :SelfdriveState;")
        else:
            parts.append(f"    u{i} @{i} :Void;")
    return "\n".join(parts)


def _controls_fields(*, deprecated_group: bool) -> str:
    # Ordinals + types must match cereal so the stub can read @19 enabled.
    prefix = """
  vEgo @0 :Float32;
  aEgo @1 :Float32;
  vPid @2 :Float32;
  vTargetLead @3 :Float32;
  upAccelCmd @4 :Float32;
  uiAccelCmd @5 :Float32;
  yActual @6 :Float32;
  yDes @7 :Float32;
  upSteer @8 :Float32;
  uiSteer @9 :Float32;
  aTargetMin @10 :Float32;
  aTargetMax @11 :Float32;
  jerkFactor @12 :Float32;
  angleSteers @13 :Float32;
  hudLead @14 :Int32;
  cumLagMs @15 :Float32;
  canMonoTime @16 :UInt64;
  radarStateMonoTime @17 :UInt64;
  mdMonoTime @18 :UInt64;
"""
    if deprecated_group:
        return prefix + "  deprecated :group {\n    enabled @19 :Bool;\n  }\n"
    return prefix + "  enabled @19 :Bool;\n"


def _write_schema(path: Path, *, file_id: str, deprecated_group: bool) -> None:
    path.write_text(
        f"""
{file_id}
struct SelfdriveState {{
  state @0 :UInt16;
  enabled @1 :Bool;
  active @2 :Bool;
}}
struct ControlsState {{
{_controls_fields(deprecated_group=deprecated_group)}
}}
struct Event {{
  logMonoTime @0 :UInt64;
  valid @67 :Bool = true;
  union {{
{_union_members()}
  }}
}}
""",
        encoding="utf-8",
    )


def _load_schema(path: Path):
    capnp.remove_import_hook()
    return capnp.load(str(path)).Event


def _samples(pattern: list[tuple[float, bool]], source: str = SELFDRIVE_SOURCE, dt: float = 1.0) -> list[EnabledSample]:
    out: list[EnabledSample] = []
    t = 0.0
    for duration, enabled in pattern:
        end = t + duration
        while t < end - 1e-9:
            out.append(EnabledSample(int(round(t * NS)), enabled, source))
            t += dt
    out.append(EnabledSample(int(round(t * NS)), False, source))
    return out


def _encode_with_schema(path: Path, file_id: str, samples, init, *, deprecated: bool = False):
    _write_schema(path, file_id=file_id, deprecated_group=deprecated)
    writer = _load_schema(path)
    parts: list[bytes] = []
    for sample in samples:
        msg = writer.new_message()
        msg.logMonoTime = sample.log_mono_ns
        init(msg, sample)
        parts.append(msg.to_bytes())
    return b"".join(parts), writer


def test_integral_counts_enabled_spans_and_skips_gaps() -> None:
    samples = _samples([(10, True), (5, False), (8, True)])
    assert abs(engaged_seconds(samples) - 18.0) < 1e-6
    gap = [
        EnabledSample(0, True, SELFDRIVE_SOURCE),
        EnabledSample(int(20 * NS), True, SELFDRIVE_SOURCE),
    ]
    assert engaged_seconds(gap, max_gap_s=5.0) == 0.0


def _state_trace(pattern: list[tuple[float, int]], dt: float = 1.0) -> list[StateSample]:
    out: list[StateSample] = []
    t = 0.0
    for duration, state in pattern:
        end = t + duration
        while t < end - 1e-9:
            out.append(StateSample(int(round(t * NS)), state))
            t += dt
    out.append(StateSample(int(round(t * NS)), 0))
    return out


def test_override_seconds_counts_overriding_spans_only() -> None:
    assert abs(override_seconds(_state_trace([(8.0, 4)])) - 8.0) < 1e-6
    assert abs(override_seconds(_state_trace([(10.0, 2)])) - 0.0) < 1e-6
    assert abs(override_seconds(_state_trace([(10.0, 1)])) - 0.0) < 1e-6
    mixed = _state_trace([(5.0, 2), (2.0, 4), (3.0, 2), (1.0, 4), (4.0, 2)])
    assert abs(override_seconds(mixed) - 3.0) < 1e-6
    gap = [StateSample(0, 4), StateSample(int(20 * NS), 4)]
    assert override_seconds(gap, max_gap_s=5.0) == 0.0
    tight = [StateSample(0, 4), StateSample(int(2 * NS), 4)]
    assert abs(override_seconds(tight, max_gap_s=5.0) - 2.0) < 1e-6


def test_selfdrive_state_wins_over_controls() -> None:
    mixed = [
        EnabledSample(0, True, CONTROLS_SOURCE),
        EnabledSample(NS, True, SELFDRIVE_SOURCE),
        EnabledSample(2 * NS, False, SELFDRIVE_SOURCE),
    ]
    chosen, source = pick_source(mixed)
    assert source == SELFDRIVE_SOURCE
    assert all(s.source == SELFDRIVE_SOURCE for s in chosen)


def test_roundtrip_synthetic_qlog_bz2() -> None:
    blob = encode_synthetic_qlog(_samples([(2.0, True), (1.0, False), (3.0, True)]), compress="bz2")
    assert blob.startswith(b"BZh")
    result = extract_engaged_time(blob)
    assert result.source == SELFDRIVE_SOURCE
    assert abs(result.engaged_time_s - 5.0) < 1e-6
    assert result.weighted_engaged_time_s is None
    assert result.parser_version == PARSER_VERSION
    assert result.override_time_s is not None
    assert abs(result.override_time_s - 0.0) < 1e-6
    assert result.speed_miles is None


def test_controls_state_fallback_on_synthetic_qlog() -> None:
    result = extract_engaged_time(encode_synthetic_qlog(_samples([(4.0, True), (1.0, True)], source=CONTROLS_SOURCE), compress=None))
    assert result.source == CONTROLS_SOURCE
    assert abs(result.engaged_time_s - 5.0) < 1e-6
    assert result.override_time_s is None
    assert result.speed_miles is None


def test_stub_reads_cereal_like_selfdrive_state(tmp_path: Path) -> None:
    samples = _samples([(3.0, True), (1.0, False)])

    def init(msg, sample) -> None:
        msg.valid = True
        msg.init("selfdriveState").enabled = sample.enabled

    blob, _ = _encode_with_schema(tmp_path / "cereal_like.capnp", _CEREAL_LIKE_SS_ID, samples, init)
    result = extract_engaged_time(blob, event_mod=_load_stub_schema())
    assert result.source == SELFDRIVE_SOURCE
    assert result.sample_count == len(samples)
    assert abs(result.engaged_time_s - 3.0) < 1e-6


def test_stub_reads_cereal_like_controls_state_enabled_19(tmp_path: Path) -> None:
    samples = _samples([(2.0, True)], source=CONTROLS_SOURCE)

    def init(msg, sample) -> None:
        msg.init("controlsState").enabled = sample.enabled

    blob, _ = _encode_with_schema(tmp_path / "cereal_like_cs.capnp", _CEREAL_LIKE_CS_ID, samples, init)
    result = extract_engaged_time(blob, event_mod=_load_stub_schema())
    assert result.source == CONTROLS_SOURCE
    assert abs(result.engaged_time_s - 2.0) < 1e-6


def test_controls_deprecated_enabled_group(tmp_path: Path) -> None:
    samples = _samples([(4.0, True)], source=CONTROLS_SOURCE)

    def init(msg, sample) -> None:
        msg.init("controlsState").deprecated.enabled = sample.enabled

    blob, writer = _encode_with_schema(
        tmp_path / "deprecated_cs.capnp", _DEPRECATED_FILE_ID, samples, init, deprecated=True
    )
    result = extract_engaged_time(blob, event_mod=writer)
    assert result.source == CONTROLS_SOURCE
    assert abs(result.engaged_time_s - 4.0) < 1e-6
    via_stub = extract_engaged_time(blob, event_mod=_load_stub_schema())
    assert via_stub.source == CONTROLS_SOURCE
    assert abs(via_stub.engaged_time_s - 4.0) < 1e-6


def test_load_event_module_falls_back_to_stub() -> None:
    mod = load_event_module(openpilot_path=None, cereal_path=None)
    assert mod is not None
    msg = mod.new_message()
    msg.init("selfdriveState").enabled = True
    assert msg.which() == "selfdriveState"


def test_extract_not_in_park_and_missing_car_state() -> None:
    engaged = _samples([(5.0, True)], source=SELFDRIVE_SOURCE)
    gear = _samples([(3.0, False), (7.0, True)], source=GEAR_SOURCE)
    result = extract_engaged_time(encode_synthetic_qlog(engaged + gear, compress=None))
    assert result.source == SELFDRIVE_SOURCE
    assert abs(result.engaged_time_s - 5.0) < 1e-6
    assert result.gear_source == GEAR_SOURCE
    assert result.not_in_park_time_s is not None
    assert abs(result.not_in_park_time_s - 7.0) < 1e-6
    missing = extract_engaged_time(encode_synthetic_qlog(_samples([(2.0, True)]), compress=None))
    assert missing.not_in_park_time_s is None
    assert missing.gear_sample_count == 0
    assert missing.weighted_engaged_time_s is None


def test_park_integral_zero_or_single_sample_is_missing() -> None:
    engaged = _samples([(2.0, True)], source=SELFDRIVE_SOURCE)
    single = extract_engaged_time(encode_synthetic_qlog(engaged + [EnabledSample(0, True, GEAR_SOURCE)], compress=None))
    assert single.engaged_time_s > 0
    assert single.gear_sample_count == 1
    assert single.not_in_park_time_s is None
    parked = extract_engaged_time(
        encode_synthetic_qlog(engaged + _samples([(2.0, False)], source=GEAR_SOURCE), compress=None)
    )
    assert parked.engaged_time_s > 0
    assert parked.gear_sample_count >= 2
    assert parked.not_in_park_time_s is None


def test_unknown_and_reverse_count_as_not_in_park() -> None:
    event_cls = _load_stub_schema()

    def _gear(mono_ns: int, name: str):
        msg = event_cls.new_message()
        msg.logMonoTime = mono_ns
        msg.init("carState").gearShifter = name
        return msg.to_bytes()

    parts = [
        _gear(0, "unknown"),
        _gear(4 * NS, "reverse"),
        _gear(9 * NS, "park"),
        _gear(12 * NS, "drive"),
        _gear(15 * NS, "drive"),
    ]
    result = extract_engaged_time(b"".join(parts), event_mod=event_cls)
    assert result.gear_source == GEAR_SOURCE
    # unknown 4s + reverse 5s + drive 3s = 12s; park 3s ignored
    assert result.not_in_park_time_s is not None
    assert abs(result.not_in_park_time_s - 12.0) < 1e-6


def test_stub_reads_cereal_like_car_state_gear(tmp_path: Path) -> None:
    union = "\n".join(
        "    carState @22 :CarState;"
        if i == 22
        else "    selfdriveState @130 :SelfdriveState;"
        if i == 130
        else f"    u{i} @{i} :Void;"
        for i in range(1, 131)
        if i != 67
    )
    schema = tmp_path / "cereal_like_gear.capnp"
    schema.write_text(
        f"""
@0xaaaaaaaaaaaaaaa3;
enum GearShifter {{
  unknown @0;
  park @1;
  drive @2;
  neutral @3;
  reverse @4;
}}
struct CarState {{
  errors @0 :AnyPointer;
  vEgo @1 :Float32;
  wheelSpeeds @2 :AnyPointer;
  gas @3 :Float32;
  gasPressed @4 :Bool;
  brake @5 :Float32;
  brakePressed @6 :Bool;
  steeringAngleDeg @7 :Float32;
  steeringTorque @8 :Float32;
  steeringPressed @9 :Bool;
  cruiseState @10 :AnyPointer;
  buttonEvents @11 :AnyPointer;
  canMonoTimes @12 :AnyPointer;
  events @13 :AnyPointer;
  gearShifter @14 :GearShifter;
}}
struct SelfdriveState {{ state @0 :UInt16; enabled @1 :Bool; }}
struct Event {{
  logMonoTime @0 :UInt64;
  valid @67 :Bool = true;
  union {{
{union}
  }}
}}
""",
        encoding="utf-8",
    )
    capnp.remove_import_hook()
    writer = capnp.load(str(schema)).Event
    parts: list[bytes] = []
    for t, gear in [(0.0, "park"), (2.0, "drive"), (5.0, "drive"), (8.0, "drive")]:
        msg = writer.new_message()
        msg.logMonoTime = int(round(t * NS))
        msg.valid = True
        msg.init("carState").gearShifter = gear
        parts.append(msg.to_bytes())
    result = extract_engaged_time(b"".join(parts), event_mod=_load_stub_schema())
    assert result.gear_source == GEAR_SOURCE
    assert result.not_in_park_time_s is not None
    assert abs(result.not_in_park_time_s - 6.0) < 1e-6


def _mph_samples(duration_s: float, mph: float, dt: float = 1.0) -> list[EnabledSample]:
    v_ms = mph / MS_TO_MPH
    out: list[EnabledSample] = []
    t = 0.0
    while t <= duration_s + 1e-9:
        ns = int(round(t * NS))
        out.append(EnabledSample(ns, True, SELFDRIVE_SOURCE))
        out.append(
            EnabledSample(
                ns,
                True,
                GEAR_SOURCE,
                v_ego_ms=v_ms,
                cruise_speed_ms=v_ms,
            )
        )
        t += dt
    return out


def test_weighted_from_vego_and_null_without_speed() -> None:
    result = extract_engaged_time(encode_synthetic_qlog(_mph_samples(10.0, 70.0), compress=None))
    assert result.engaged_time_s > 0
    assert result.weighted_engaged_time_s is not None
    assert abs(result.weighted_engaged_time_s - result.engaged_time_s) < 0.5
    assert result.speed_sample_count > 0
    assert result.parser_version == PARSER_VERSION
    assert result.steady_frac is not None
    assert result.steady_frac < 0.05
    assert result.speed_miles is not None
    assert abs(result.speed_miles - (70.0 * 10.0 / 3600.0)) < 1e-6
    missing = extract_engaged_time(encode_synthetic_qlog(_samples([(8.0, True)]), compress=None))
    assert missing.engaged_time_s > 0
    assert missing.weighted_engaged_time_s is None
    assert missing.steady_frac is None
    assert missing.override_time_s is not None
    assert abs(missing.override_time_s - 0.0) < 1e-6


def _ss_state_samples(pattern: list[tuple[float, int]], dt: float = 1.0) -> list[EnabledSample]:
    out: list[EnabledSample] = []
    t = 0.0
    for duration, state in pattern:
        end = t + duration
        enabled = state in (2, 3, 4)
        while t < end - 1e-9:
            out.append(EnabledSample(int(round(t * NS)), enabled, SELFDRIVE_SOURCE, state=state))
            t += dt
    out.append(EnabledSample(int(round(t * NS)), False, SELFDRIVE_SOURCE, state=0))
    return out


def test_extract_override_from_selfdrive_state() -> None:
    mix = encode_synthetic_qlog(_ss_state_samples([(4.0, 2), (3.0, 4), (2.0, 2)]), compress=None)
    result = extract_engaged_time(mix)
    assert result.source == SELFDRIVE_SOURCE
    assert abs(result.engaged_time_s - 9.0) < 1e-6
    assert result.override_time_s is not None
    assert abs(result.override_time_s - 3.0) < 1e-6
    pre = extract_engaged_time(encode_synthetic_qlog(_ss_state_samples([(6.0, 1)]), compress=None))
    assert pre.override_time_s is not None
    assert abs(pre.override_time_s - 0.0) < 1e-6
    assert abs(pre.engaged_time_s - 0.0) < 1e-6
    single = extract_engaged_time(
        encode_synthetic_qlog([EnabledSample(0, True, SELFDRIVE_SOURCE, state=4)], compress=None)
    )
    assert single.override_time_s is None


def test_speed_miles_uses_vego_and_skips_large_gaps() -> None:
    short = [
        MotionSample(0, 10.0),
        MotionSample(4 * NS, 10.0),
        MotionSample(30 * NS, 10.0),
    ]
    miles = integrate_speed_miles(short)
    assert miles is not None
    assert abs(miles - (40.0 / METERS_PER_MILE)) < 1e-9
    assert integrate_speed_miles([MotionSample(0, 10.0), MotionSample(20 * NS, 10.0)]) is None
    assert integrate_speed_miles([MotionSample(0, 10.0)]) is None
    assert integrate_speed_miles([]) is None
    parked = integrate_speed_miles([MotionSample(0, 0.0), MotionSample(2 * NS, 0.0)])
    assert parked == 0.0
    reverse = [
        MotionSample(0, 10.0),
        MotionSample(2 * NS, -10.0),
        MotionSample(4 * NS, 0.0),
    ]
    assert integrate_speed_miles(reverse) is not None
    assert abs(integrate_speed_miles(reverse) - (20.0 / METERS_PER_MILE)) < 1e-9


def test_carstate_only_speed_matches_full_extract() -> None:
    """The miles reader decodes carState.vEgo only and keeps the same integral."""
    mixed = [
        EnabledSample(0, True, SELFDRIVE_SOURCE),
        EnabledSample(4 * NS, True, SELFDRIVE_SOURCE),
        EnabledSample(0, True, GEAR_SOURCE, v_ego_ms=10.0, cruise_speed_ms=10.0),
        EnabledSample(4 * NS, True, GEAR_SOURCE, v_ego_ms=10.0),
        EnabledSample(6 * NS, True, GEAR_SOURCE, cruise_speed_ms=12.0),
        EnabledSample(30 * NS, True, GEAR_SOURCE, v_ego_ms=-5.0),
        EnabledSample(32 * NS, True, GEAR_SOURCE, v_ego_ms=0.0),
    ]
    tail = [
        EnabledSample(40 * NS, True, SELFDRIVE_SOURCE),
        EnabledSample(40 * NS, True, GEAR_SOURCE, v_ego_ms=2.0),
        EnabledSample(44 * NS, True, GEAR_SOURCE, v_ego_ms=2.0),
    ]
    blobs = (
        encode_synthetic_qlog(mixed, compress=None),
        encode_synthetic_qlog(tail, compress="bz2"),
    )
    full = extract_engaged_time_from_qlogs(blobs)
    fast = extract_speed_miles_from_qlogs(blobs)
    assert fast == full.speed_miles
    assert fast is not None and fast > 0
    plain = encode_synthetic_qlog(_samples([(4.0, True)], source=CONTROLS_SOURCE), compress=None)
    assert extract_speed_miles_from_qlogs((plain,)) is None
    assert extract_engaged_time(plain).speed_miles is None
