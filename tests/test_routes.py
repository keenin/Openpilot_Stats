"""Route grouping. Coordinates are a synthetic grid near 0,0. Not a real place."""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from helpers import drive_row, seed_local_qlogs

from op_usage import SITE_VERSION
from op_usage.cache import SCHEMA_VERSION, Cache
from op_usage.cli import main
from op_usage.places import distance_m, write_places_file, Place, Places
from op_usage.qlog import load_event_module
from op_usage.route_config import RouteConfig, load_route_config
from op_usage.route_report import render_route_report
from op_usage.routes import recluster_routes, assign_new_drives, route_commit_sums, route_exclude_reason
from op_usage.site import render_site
from op_usage.traces import encode_trace_qlog, extract_trace_from_qlogs, backfill_traces, trace_params

HOME = (0.0, 0.0)
WORK = (0.03, 0.0)
MILES = 2.08
TZ = ZoneInfo("America/Los_Angeles")


def _ms(hour: int, day: int = 15, minute: int = 0) -> int:
    local = datetime(2026, 1, day, hour, minute, tzinfo=TZ)
    return int(local.timestamp() * 1000)


def _name(number: int) -> str:
    return f"aabbccddeeff0011|0000000{number}--synth00000{number}"


def _line(start, end, n: int = 8):
    coords = []
    for index in range(n):
        frac = index / (n - 1)
        coords.append(
            (
                start[0] + (end[0] - start[0]) * frac,
                start[1] + (end[1] - start[1]) * frac,
            )
        )
    return coords


def _path(coords) -> tuple:
    points = []
    dist = 0.0
    prev = None
    for lat, lon in coords:
        if prev is not None:
            dist += distance_m(prev[0], prev[1], lat, lon)
        points.append((round(lat, 6), round(lon, 6), round(dist, 1)))
        prev = (lat, lon)
    return tuple(points)


def _seed(cache, name, start_ms, *, qlog_miles=MILES, engaged=600.0, length=MILES, branch="nightly", commit="abc1111"):
    cache.upsert_route_meta(
        drive_row(
            route_name=name,
            dongle_id="aabbccddeeff0011",
            start_time_utc_ms=start_ms,
            end_time_utc_ms=start_ms + 600_000,
            length_miles=length,
            total_drive_time_s=600.0,
            git_commit=commit,
            git_branch=branch,
            engaged_time_s=None,
            qlog_parsed=False,
            maxqlog=0,
        )
    )
    cache.save_engaged(
        name,
        engaged,
        "selfdriveState.enabled",
        600.0,
        parser_version=4,
        qlog_miles=qlog_miles,
    )


def _put(cache, name, coords, coverage=0.95):
    points = _path(coords)
    distance = points[-1][2] if points else 0.0
    cache.save_trace(
        name,
        trace_version=1,
        extract_key="test",
        coverage=coverage,
        distance_m=distance,
        points=points,
    )
    return points


def _ids(cache) -> dict[str, tuple[str, int | None]]:
    return {
        row.route_name: (row.status, row.route_id)
        for row in cache.assignment_map().values()
    }


def _member_routes(cache) -> dict[int, set[str]]:
    found: dict[int, set[str]] = {}
    for row in cache.assignment_map().values():
        if row.status == "member" and row.route_id is not None:
            found.setdefault(row.route_id, set()).add(row.route_name)
    return found


def test_jump_filter_drops_a_wild_point() -> None:
    events = []
    speed = 10.0
    for index in range(21):
        t = float(index)
        events.append(("speed", t, speed))
        lat = (speed * t) / 111_320.0
        if index == 10:
            events.append(("gps", t + 0.2, 0.05, 0.05, 5.0, True))
            events.append(("gps", t + 0.4, lat, 0.0, 200.0, True))
        events.append(("gps", t + 0.6, lat, 0.0, 0.0, True))
    params = trace_params(RouteConfig(trace_step_m=1.0, cover_gap_m=30.0))
    extract = extract_trace_from_qlogs(
        [encode_trace_qlog(events)],
        load_event_module(None, None),
        params,
    )
    assert extract.points
    assert extract.coverage > 0.5
    for lat, lon, _dist in extract.points:
        assert abs(lat) < 0.01
        assert abs(lon) < 0.01
    assert any(point[2] > 50 for point in extract.points)


def test_backfill_traces_is_resumable_and_keeps_qlogs(tmp_path: Path) -> None:
    qdir = tmp_path / "qlogs"
    name = _name(1)
    events = []
    for index in range(30):
        t = float(index)
        events.append(("speed", t, 10.0))
        events.append(("gps", t + 0.1, (10.0 * t) / 111_320.0, 0.0, 5.0, True))
    blob = encode_trace_qlog(events)
    seed_local_qlogs(qdir, name, blob, maxqlog=0, dongle_id="aabbccddeeff0011")
    sentinel = qdir / "keep.qlog"
    sentinel.write_bytes(b"permanent-qlog")
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, name, _ms(9))
        cache.commit()
        first = backfill_traces(cache, qdir, RouteConfig(), jobs=1)
        assert first.updated == 1
        assert first.failed == 0
        stored = cache.get_trace(name)
        assert stored is not None and stored.points
        assert stored.trace_version == 1
        again = backfill_traces(cache, qdir, RouteConfig(), jobs=1)
        assert again.updated == 0
        assert again.empty == 0
        assert again.skipped_current == 1
        assert cache.get_drive(name) is not None
    assert sentinel.read_bytes() == b"permanent-qlog"


def test_same_input_twice_keeps_route_numbers(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        recluster_routes(cache, RouteConfig())
        first = _ids(cache)
        numbers = {row.route_id for row in cache.route_def_map().values()}
        recluster_routes(cache, RouteConfig())
        assert _ids(cache) == first
        assert {row.route_id for row in cache.route_def_map().values()} == numbers
        assert len(list(cache.iter_drives())) == 2


def test_second_match_numbers_a_route_and_a_new_drive_does_not_renumber(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1))
        _put(cache, _name(1), _line(HOME, WORK))
        recluster_routes(cache, RouteConfig())
        assert _ids(cache)[_name(1)] == ("one_off", None)
        assert cache.route_def_map() == {}

        _seed(cache, _name(2), _ms(9, day=2))
        _put(cache, _name(2), _line(HOME, WORK))
        assign_new_drives(cache, RouteConfig())
        assert _ids(cache)[_name(1)][0] == "member"
        assert _ids(cache)[_name(1)][1] == 1
        assert _ids(cache)[_name(2)] == ("member", 1)

        _seed(cache, _name(3), _ms(18, day=3))
        _put(cache, _name(3), _line(WORK, HOME))
        _seed(cache, _name(4), _ms(18, day=4))
        _put(cache, _name(4), _line(WORK, HOME))
        assign_new_drives(cache, RouteConfig())
        assert _ids(cache)[_name(1)] == ("member", 1)
        assert _ids(cache)[_name(2)] == ("member", 1)
        assert _ids(cache)[_name(3)][1] == 2
        assert _ids(cache)[_name(4)] == ("member", 2)

        _seed(cache, _name(5), _ms(9, day=5))
        _put(cache, _name(5), _line(HOME, WORK))
        before = {1, 2}
        assign_new_drives(cache, RouteConfig())
        assert _ids(cache)[_name(5)] == ("member", 1)
        assert {row.route_id for row in cache.route_def_map().values()} >= before
        recluster_routes(cache, RouteConfig())
        assert _ids(cache)[_name(1)][1] == 1
        assert _ids(cache)[_name(3)][1] == 2
        assert _ids(cache)[_name(5)][1] == 1


def test_reverse_routes_are_separate_and_linked(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(18, day=3))
        _put(cache, _name(3), _line(WORK, HOME))
        _seed(cache, _name(4), _ms(18, day=4))
        _put(cache, _name(4), _line(WORK, HOME))
        recluster_routes(cache, RouteConfig())
        members = _member_routes(cache)
        assert len(members) == 2
        forward = _ids(cache)[_name(1)][1]
        backward = _ids(cache)[_name(3)][1]
        assert forward != backward
        defs = cache.route_def_map()
        assert defs[forward].pair_route_id == backward
        assert defs[backward].pair_route_id == forward
        assert defs[forward].start_place != defs[forward].end_place


def test_loops_group_by_path_and_direction(tmp_path: Path) -> None:
    clockwise = [
        (0.0, 0.0),
        (0.0, 0.01),
        (0.0, 0.02),
        (0.01, 0.02),
        (0.01, 0.0),
        (0.0, 0.0),
    ]
    counter = list(reversed(clockwise))
    out_back = [(0.0, 0.0), (0.015, 0.0), (0.03, 0.0), (0.015, 0.0), (0.0, 0.0)]
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1))
        _put(cache, _name(1), clockwise)
        _seed(cache, _name(2), _ms(9, day=2))
        _put(cache, _name(2), clockwise)
        _seed(cache, _name(3), _ms(11, day=3))
        _put(cache, _name(3), counter)
        _seed(cache, _name(4), _ms(11, day=4))
        _put(cache, _name(4), counter)
        _seed(cache, _name(5), _ms(15, day=5))
        _put(cache, _name(5), out_back)
        recluster_routes(cache, RouteConfig())
        clock_id = _ids(cache)[_name(1)][1]
        counter_id = _ids(cache)[_name(3)][1]
        assert clock_id is not None and counter_id is not None
        assert clock_id != counter_id
        assert _ids(cache)[_name(2)] == ("member", clock_id)
        assert _ids(cache)[_name(4)] == ("member", counter_id)
        assert _ids(cache)[_name(5)][0] == "one_off"
        defs = cache.route_def_map()
        assert defs[clock_id].start_place == defs[clock_id].end_place
        assert defs[clock_id].pair_route_id == counter_id
        assert defs[counter_id].pair_route_id == clock_id


def test_one_end_is_fallback_and_low_confidence_is_unknown(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(12, day=3))
        _put(cache, _name(3), [HOME])
        _seed(cache, _name(4), _ms(12, day=4))
        cache.save_engagement(
            _name(1),
            profile_version=1,
            bin_m=200,
            sample_counts=(10,) * 8,
            engaged_counts=(10,) * 8,
            disengage_m=(100.0,),
        )
        cache.save_engagement(
            _name(4),
            profile_version=1,
            bin_m=200,
            sample_counts=(10,) * 8,
            engaged_counts=(0,) * 8,
            disengage_m=(),
        )
        recluster_routes(cache, RouteConfig())
        route_id = _ids(cache)[_name(1)][1]
        assert _ids(cache)[_name(3)] == ("fallback", route_id)
        row = cache.assignment_map()[_name(3)]
        assert row.reason == "one_end"
        assert _ids(cache)[_name(4)][0] == "unknown"
        assert cache.assignment_map()[_name(4)].route_id is None
        assert cache.route_def_map()[route_id].representative != _name(3)


def test_comma_miles_skip_the_length_check(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(9, day=3), qlog_miles=None, length=20.0)
        _put(cache, _name(3), _line(HOME, WORK))
        _seed(cache, _name(4), _ms(9, day=4), qlog_miles=20.0, length=20.0)
        _put(cache, _name(4), _line(HOME, WORK))
        recluster_routes(cache, RouteConfig())
        route_id = _ids(cache)[_name(1)][1]
        assert _ids(cache)[_name(3)] == ("member", route_id)
        assert _ids(cache)[_name(4)][1] != route_id
        assert cache.get_drive(_name(3)).qlog_miles is None
        assert cache.get_drive(_name(4)) is not None


def test_short_drives_stay_in_the_cache(tmp_path: Path) -> None:
    qlog = tmp_path / "segment.qlog"
    qlog.write_bytes(b"do-not-delete")
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=0.4, engaged=600.0, length=0.4)
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=MILES, engaged=30.0)
        _seed(cache, _name(3), _ms(9, day=3), qlog_miles=0.2, engaged=10.0, length=0.2)
        _put(cache, _name(1), _line(HOME, WORK))
        before = len(list(cache.iter_drives()))
        recluster_routes(cache, RouteConfig())
        assert len(list(cache.iter_drives())) == before
        assert cache.assignment_map()[_name(1)].status == "excluded"
        assert cache.assignment_map()[_name(1)].reason == "miles"
        assert cache.assignment_map()[_name(2)].reason == "engaged"
        assert cache.assignment_map()[_name(3)].reason == "miles"
        for name in (_name(1), _name(2), _name(3)):
            assert cache.assignment_map()[name].route_id is None
            assert cache.assignment_map()[name].status == "excluded"
            assert cache.get_drive(name) is not None
        recluster_routes(cache, RouteConfig())
        assert len(list(cache.iter_drives())) == before
    assert qlog.read_bytes() == b"do-not-delete"


def test_low_coverage_joins_and_does_not_shape(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(9, day=3))
        _put(cache, _name(3), _line(HOME, WORK), coverage=0.2)
        recluster_routes(cache, RouteConfig())
        route_id = _ids(cache)[_name(1)][1]
        assert _ids(cache)[_name(3)] == ("member", route_id)
        assert cache.route_def_map()[route_id].representative != _name(3)


def test_close_to_two_routes_is_fallback(tmp_path: Path) -> None:
    straight = _line(HOME, WORK, n=5)
    bulge = [(0.0, 0.0), (0.0075, 0.0025), (0.015, 0.005), (0.0225, 0.0025), (0.03, 0.0)]
    middle = [(0.0, 0.0), (0.0075, 0.00125), (0.015, 0.0025), (0.0225, 0.00125), (0.03, 0.0)]
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1))
        _put(cache, _name(1), straight)
        _seed(cache, _name(2), _ms(9, day=2))
        _put(cache, _name(2), straight)
        _seed(cache, _name(3), _ms(10, day=3))
        _put(cache, _name(3), bulge)
        _seed(cache, _name(4), _ms(10, day=4))
        _put(cache, _name(4), bulge)
        _seed(cache, _name(5), _ms(11, day=5))
        _put(cache, _name(5), middle)
        recluster_routes(cache, RouteConfig())
        assert _ids(cache)[_name(1)][1] != _ids(cache)[_name(3)][1]
        row = cache.assignment_map()[_name(5)]
        assert row.status == "fallback"
        assert row.route_id is None
        assert row.reason == "ambiguous"


def test_route_report_is_private_and_suggests_places(tmp_path: Path) -> None:
    places_path = tmp_path / "places.json"
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2, commit="ccc1111")
        _seed(cache, _name(3), _ms(18, day=3), branch="nightly", commit="ccc1111")
        _put(cache, _name(3), _line(WORK, HOME))
        _seed(cache, _name(4), _ms(18, day=4), branch="nightly", commit="ccc1111")
        _put(cache, _name(4), _line(WORK, HOME))
        cache.save_engagement(
            _name(1),
            profile_version=1,
            bin_m=200,
            sample_counts=(4,),
            engaged_counts=(4,),
            disengage_m=(50.0, 80.0),
        )
        recluster_routes(cache, RouteConfig())
        text = render_route_report(
            cache,
            cfg=RouteConfig(),
            places=None,
            route_ids=set(),
            display_tz="America/Los_Angeles",
            labels={},
        )
        assert "places_file=missing" in text
        assert "suggest_home place=" in text
        assert "suggest_saved=yes" in text
        assert "0.03" not in text
        assert "latitude" not in text
        assert "longitude" not in text
        assert "routes=2" in text
        assert "runtime_s=" in text
        assert "coverage_hist " in text
        assert "learned_commute n=0" in text
        write_places_file(
            places_path,
            Places(
                home=Place(0.0, 0.0, 150.0),
                work=Place(0.03, 0.0, 500.0),
            ),
        )
        from op_usage.places import load_places

        loaded = load_places(places_path).places
        labeled = render_route_report(
            cache,
            cfg=RouteConfig(),
            places=loaded,
            route_ids=set(),
            display_tz="America/Los_Angeles",
            labels={1: "Store"},
        )
        assert "label=Store" in labeled or "label=Commute (to work)" in labeled
        assert "Commute (home)" in labeled or "Commute (to work)" in labeled
        assert "learned_commute n=" in labeled
        assert "learned_window " in labeled
        assert "0.03" not in labeled
        assert "totals current " in labeled
        assert "totals filtered " in labeled
        assert "sums route=" in labeled
        sums = route_commit_sums(
            list(cache.iter_drives()),
            cache.assignment_map(),
            cache.engagement_map(),
        )
        assert sums
        assert sums[0].disengagements >= 1
    assert places_path.is_file()
    # The report must not replace the places file.
    assert "0.03" in places_path.read_text(encoding="utf-8")


def test_route_report_cli_does_not_write_places(tmp_path: Path, monkeypatch) -> None:
    missing = tmp_path / "no-places.json"
    monkeypatch.setenv("OP_USAGE_PLACES", str(missing))
    monkeypatch.setenv("OP_USAGE_ROUTES", str(tmp_path / "no-routes.json"))
    monkeypatch.setenv("OP_USAGE_ROUTE_LABELS", str(tmp_path / "no-labels.json"))
    code = main(
        [
            "route-report",
            "--cache",
            str(tmp_path / "c.sqlite"),
            "--qlog-dir",
            str(tmp_path / "qlogs"),
        ]
    )
    assert code == 0
    assert not missing.exists()
    assert not (tmp_path / "no-routes.json").exists()
    report = (tmp_path / "route-report.txt").read_text(encoding="utf-8")
    assert "places_file=missing" in report
    assert "suggest_home" in report
    assert load_route_config(tmp_path / "no-routes.json").match_m == 300.0


def test_generated_page_changes_only_the_version() -> None:
    page = render_site(
        [],
        generated_at=datetime(2026, 9, 11, 10, 0, tzinfo=TZ),
        display_tz="America/Los_Angeles",
    )
    assert SITE_VERSION == "1.5.1"
    assert page.count(SITE_VERSION) == 1
    assert "drive_traces" not in page
    assert "recluster-routes" not in page
    assert "one_offs=" not in page
    source = Path("src/op_usage/site.py").read_text(encoding="utf-8")
    assert "drive_traces" not in source
    assert "route_assignments" not in source
    masked = page.replace(SITE_VERSION, "1.5.0")
    assert "1.5.1" not in masked
    assert "Version 1.5.0" in masked


def test_repo_has_no_real_looking_coordinates() -> None:
    """Code, docs, and scripts have no real-looking coordinates.

    ``tests/`` and ``fixtures/`` are the synthetic grid. They are the
    only place a made-up coordinate may be written down.
    """
    root = Path(__file__).resolve().parents[1]
    number = re.compile(r"(?<![\w.])(-?\d{1,3}\.\d{3,})(?![\w])")
    named = re.compile(r"(?i)(latitude|longitude)\s*[:=]\s*(-?\d+(?:\.\d+)?)")
    skip = {".git", ".venv", "venv", "site", "__pycache__", ".pytest_cache", ".mypy_cache"}
    allow = {"tests", "fixtures"}
    bad: list[str] = []
    for path in root.rglob("*"):
        if any(part in skip or part in allow for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".py", ".md", ".json", ".html", ".txt", ".toml", ".sh", ".example"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for match in number.finditer(text):
            value = abs(float(match.group(1)))
            if 24.0 <= value <= 180.0:
                bad.append(f"{path.relative_to(root)}:{match.group(1)}")
        for match in named.finditer(text):
            value = abs(float(match.group(2)))
            if value != 0.0:
                bad.append(f"{path.relative_to(root)}:{match.group(0)}")
    assert bad == []


def test_old_schema_keeps_drive_rows(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    with Cache(path) as cache:
        _seed(cache, "dongle|keep", _ms(9))
        cache.commit()
    conn = sqlite3.connect(path)
    conn.execute("UPDATE meta SET value = '5' WHERE key = 'schema_version'")
    conn.commit()
    conn.close()
    with Cache(path) as cache:
        assert cache.schema_upgraded_from == "5"
        assert cache.get_meta("schema_version") == SCHEMA_VERSION
        assert cache.get_drive("dongle|keep") is not None
        assert cache.get_drive("dongle|keep").qlog_miles == MILES
        assert cache.get_trace("dongle|keep") is None


def test_exclude_reason_checks_distance_first() -> None:
    short = drive_row(route_name="d|short", qlog_miles=0.4, engaged_time_s=10.0, length_miles=0.4)
    brief = drive_row(route_name="d|brief", qlog_miles=2.0, engaged_time_s=30.0, length_miles=2.0)
    ok = drive_row(route_name="d|ok", qlog_miles=2.0, engaged_time_s=60.0, length_miles=2.0)
    assert route_exclude_reason(short) == "miles"
    assert route_exclude_reason(brief) == "engaged"
    assert route_exclude_reason(ok) is None


def _ab_pair(cache, left: int, right: int, commit: str = "abc1111") -> None:
    _seed(cache, _name(left), _ms(9, day=left), commit=commit)
    _put(cache, _name(left), _line(HOME, WORK))
    _seed(cache, _name(right), _ms(9, day=right), commit=commit)
    _put(cache, _name(right), _line(HOME, WORK))
