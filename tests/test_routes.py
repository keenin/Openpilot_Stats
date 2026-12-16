"""Route grouping. Coordinates are a synthetic grid near 0,0. Not a real place."""

from __future__ import annotations

import json
import re
import sqlite3
import time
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
from op_usage.privacy import scan_text, scan_tree
from op_usage.publish import (
    _best_branch,
    axis_cap_km,
    build_site_files,
    combine_rows,
    published,
    write_site_files,
)
from op_usage.routes import (
    assign_new_drives,
    display_names,
    home_work_place_ids,
    recluster_routes,
    route_commit_sums,
    route_exclude_reason,
)
from op_usage.site import format_miles, format_pct, render_site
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


def _seed(
    cache,
    name,
    start_ms,
    *,
    qlog_miles=MILES,
    engaged=600.0,
    length=MILES,
    branch="nightly",
    commit="abc1111",
    total_s=600.0,
):
    cache.upsert_route_meta(
        drive_row(
            route_name=name,
            dongle_id="aabbccddeeff0011",
            start_time_utc_ms=start_ms,
            end_time_utc_ms=start_ms + 600_000,
            length_miles=length,
            total_drive_time_s=total_s,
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
    assert SITE_VERSION == "1.6.1"
    assert page.count(SITE_VERSION) == 1
    assert "drive_traces" not in page
    assert "recluster-routes" not in page
    assert "one_offs=" not in page
    source = Path("src/op_usage/site.py").read_text(encoding="utf-8")
    assert "drive_traces" not in source
    assert "route_assignments" not in source
    masked = page.replace(SITE_VERSION, "1.5.0")
    assert "1.6.1" not in masked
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


def _north(meters: float) -> float:
    return meters / 111_320.0


def _road(start_lat: float, work_lat: float = 0.08):
    coords = [(start_lat, 0.0)]
    if abs(start_lat) > 1e-12:
        coords.append((0.0, 0.0))
    for step in range(1, 9):
        coords.append((work_lat * step / 8.0, 0.0))
    return coords


def _zone_places() -> Places:
    return Places(home=Place(0.0, 0.0, 150.0), work=Place(0.08, 0.0, 500.0))


def _commute_ids(cache, places: Places) -> set[int]:
    home_id, work_id = home_work_place_ids(cache.place_map(), places, place_radius_m=250.0)
    names = display_names(list(cache.route_def_map().values()), home_id, work_id, {})
    return {route_id for route_id, name in names.items() if name.startswith("Commute")}


def test_commute_zone_keeps_offset_starts_on_the_commute(tmp_path: Path) -> None:
    places = _zone_places()
    miles = 8.0
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=miles, length=miles)
        _put(cache, _name(1), _road(0.0))
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=miles, length=miles)
        _put(cache, _name(2), _road(0.0))
        _seed(cache, _name(3), _ms(9, day=3), qlog_miles=miles, length=miles)
        _put(cache, _name(3), _road(-_north(390)))
        _seed(cache, _name(4), _ms(9, day=4), qlog_miles=miles, length=miles)
        _put(cache, _name(4), _road(-_north(1500)))
        _seed(cache, _name(5), _ms(9, day=5), qlog_miles=miles, length=miles)
        _put(cache, _name(5), [(_north(3000), 0.0), (0.04, 0.04)])
        recluster_routes(cache, RouteConfig(), places)
        commute = _commute_ids(cache, places)
        assert _ids(cache)[_name(3)][1] in commute
        assert _ids(cache)[_name(4)][1] in commute
        assert _ids(cache)[_name(5)][1] not in commute
        text = render_route_report(
            cache,
            cfg=RouteConfig(),
            places=places,
            route_ids=set(),
            display_tz="America/Los_Angeles",
        )
        assert "commute_zone_m=2000" in text
        assert "commute_zone_joined=2" in text
        assert "latitude" not in text
        assert "longitude" not in text
        assert "0.08" not in text


def test_same_path_length_miss_merges_into_the_route(tmp_path: Path) -> None:
    places = _zone_places()
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=5.5, length=5.5)
        _put(cache, _name(1), _road(0.0))
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=5.5, length=5.5)
        _put(cache, _name(2), _road(0.0))
        _seed(cache, _name(3), _ms(9, day=3), qlog_miles=12.0, length=12.0)
        _put(cache, _name(3), _road(0.0))
        _seed(cache, _name(4), _ms(9, day=4), qlog_miles=12.0, length=12.0)
        _put(cache, _name(4), _road(0.0))
        recluster_routes(cache, RouteConfig(), places)
        route_id = _ids(cache)[_name(1)][1]
        assert route_id is not None
        assert _ids(cache)[_name(3)][1] == route_id
        assert _ids(cache)[_name(4)][1] == route_id
        assert len(cache.route_def_map()) == 1


def test_return_links_are_mutual_and_pick_the_busiest(tmp_path: Path) -> None:
    straight = _line((0.0, 0.0), (0.02, 0.0))
    offset = [(0.0, 0.0), (0.01, 0.012), (0.02, 0.0)]
    busy = [(0.02, 0.0), (0.01, -0.012), (0.0, 0.0)]
    quiet = [(0.02, 0.0), (0.01, -0.02), (0.0, 0.0)]
    with Cache(tmp_path / "c.sqlite") as cache:
        for number, path in ((1, straight), (2, straight)):
            _seed(cache, _name(number), _ms(9, day=number))
            _put(cache, _name(number), path)
        for number, path in ((3, offset), (4, offset)):
            _seed(cache, _name(number), _ms(10, day=number))
            _put(cache, _name(number), path)
        for number in range(5, 10):
            _seed(cache, _name(number), _ms(11, day=number))
            _put(cache, _name(number), busy)
        for number in (10, 11):
            _seed(cache, _name(number), _ms(12, day=number))
            _put(cache, _name(number), quiet)
        recluster_routes(cache, RouteConfig())
        defs = cache.route_def_map()
        for route in defs.values():
            pair = route.pair_route_id
            if pair is None:
                continue
            assert defs[pair].pair_route_id == route.route_id
        forward = _ids(cache)[_name(1)][1]
        busy_id = _ids(cache)[_name(5)][1]
        assert forward is not None and busy_id is not None
        assert defs[busy_id].pair_route_id == forward
        assert defs[forward].pair_route_id == busy_id


def test_public_files_are_stable_filtered_and_private(tmp_path: Path) -> None:
    places = _zone_places()
    when = datetime(2026, 9, 11, 10, 0, tzinfo=TZ)
    miles = 8.0
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=miles, length=miles, commit="abc1111aaa")
        _put(cache, _name(1), _road(0.0))
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=miles, length=miles, commit="abc1111aaa")
        _put(cache, _name(2), _road(0.0))
        _seed(
            cache,
            _name(3),
            _ms(18, day=3),
            qlog_miles=miles,
            length=miles,
            branch="release",
            commit="def2222bbb",
        )
        _put(cache, _name(3), _road(0.0)[::-1])
        _seed(
            cache,
            _name(4),
            _ms(18, day=4),
            qlog_miles=miles,
            length=miles,
            branch="release",
            commit="def2222bbb",
        )
        _put(cache, _name(4), _road(0.0)[::-1])
        _seed(cache, _name(5), _ms(9, day=27), qlog_miles=0.4, engaged=600.0, length=0.4)
        _put(cache, _name(5), _road(0.0))
        _seed(cache, _name(6), _ms(9, day=28), qlog_miles=miles, engaged=30.0, length=miles)
        _put(cache, _name(6), _road(0.0))
        _seed(
            cache,
            _name(7),
            _ms(9, day=26),
            qlog_miles=miles,
            engaged=90.0,
            length=miles,
            total_s=100.0,
        )
        _put(cache, _name(7), _road(0.0))
        cache.save_engagement(
            _name(1),
            profile_version=1,
            bin_m=200,
            sample_counts=(4,) * 60,
            engaged_counts=(3,) * 60,
            disengage_m=(12000.0,),
        )
        kept = len(list(cache.iter_drives()))
        recluster_routes(cache, RouteConfig(), places)
        kwargs = _publish_kwargs(cache, places, when)
        first = build_site_files(**kwargs)
        second = build_site_files(**kwargs)
        for name, text in first.items():
            if name.endswith(".json"):
                assert second[name] == text
        stats = json.loads(first["stats.json"])
        ids_before = [item["id"] for item in stats["routes"]]
        assert ids_before
        commute_ids = {item["id"] for item in stats["routes"] if item["commute"]}
        assert commute_ids
        combined = combine_rows(stats["rows"], commute_ids)
        assert sum(row["drives"] for row in combined) == sum(
            row["drives"] for row in stats["rows"] if row["route"] in commute_ids
        )
        assert abs(
            sum(row["miles"] for row in combined)
            - sum(row["miles"] for row in stats["rows"] if row["route"] in commute_ids)
        ) < 1e-6
        forward = _ids(cache)[_name(1)][1]
        assert forward is not None
        nightly = combine_rows(stats["rows"], {forward}, {"nightly"})
        page = first[f"routes/route-{forward}.html"]
        for row in nightly:
            assert format_miles(row["miles"]) in page
            assert format_pct(100.0 * row["engagedS"] / row["totalS"]) in page
        assert "100 * row.engagedS / row.totalS" in first["filter.html"]
        assert "acc.engaged[i] / acc.samples[i]" in first["filter.html"]
        route_json = json.loads(first[f"routes/route-{forward}.json"])
        assert route_json["capKm"] > 10
        assert route_json["capKm"] == axis_cap_km(60, miles)
        assert f'"capKm":{route_json["capKm"]}' in page
        blob = "\n".join(first.values())
        assert "2026-01-27" not in blob
        assert "2026-01-28" not in blob
        assert "2026-01-26" in page
        assert _name(1) not in blob
        site = tmp_path / "site"
        write_site_files(site, first)
        assert scan_tree(site) == []
        generated = [path for path in site.rglob("*") if path.suffix in {".html", ".json"}]
        assert {path.relative_to(site).as_posix() for path in generated} == set(first)
        assert len(list(cache.iter_drives())) == kept
        assert cache.get_drive(_name(5)) is not None
        assert cache.get_drive(_name(6)) is not None
        assert not published(cache.get_drive(_name(5)))
        assert not published(cache.get_drive(_name(6)))
        assert published(cache.get_drive(_name(7)))

        _seed(cache, _name(8), _ms(9, day=8), qlog_miles=miles, length=miles, commit="abc1111aaa")
        _put(cache, _name(8), _road(0.0))
        started = time.perf_counter()
        assign_new_drives(cache, RouteConfig(), places)
        assert time.perf_counter() - started < 2.0
        assert _ids(cache)[_name(1)][1] == forward
        assert _ids(cache)[_name(8)][1] == forward
        later = build_site_files(**_publish_kwargs(cache, places, when))
        later_ids = [item["id"] for item in json.loads(later["stats.json"])["routes"]]
        assert later_ids[: len(ids_before)] == ids_before or set(ids_before) <= set(later_ids)
        assert _ids(cache)[_name(1)][1] == 1 or forward in {item["id"] for item in json.loads(later["stats.json"])["routes"]}


def test_privacy_scan_flags_a_route_id_and_a_clock_time() -> None:
    assert "route-id" in scan_text("aabbccddeeff0011|00000001--synth")
    assert "drive-time" in scan_text("2026-01-15 09:04 start")
    assert scan_text("Updated 2026-09-11 03:00 PDT\n2026-01-15\n") == []
    assert scan_text("Commute (to work)") == []


def _bulge(mid_lat: float, end_lat: float = 0.03):
    return [(0.0, 0.0), (end_lat / 2, mid_lat), (end_lat, 0.0)]


def test_closer_path_wins_and_a_tie_stays_fallback(tmp_path: Path) -> None:
    places = _zone_places()
    miles = 8.0
    north = _bulge(_north(250))
    south = _bulge(-_north(250))
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=miles, length=miles)
        _put(cache, _name(1), north)
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=miles, length=miles)
        _put(cache, _name(2), north)
        _seed(cache, _name(3), _ms(10, day=3), qlog_miles=miles, length=miles)
        _put(cache, _name(3), south)
        _seed(cache, _name(4), _ms(10, day=4), qlog_miles=miles, length=miles)
        _put(cache, _name(4), south)
        _seed(cache, _name(5), _ms(11, day=5), qlog_miles=miles, length=miles)
        _put(cache, _name(5), _bulge(_north(40)))
        _seed(cache, _name(6), _ms(11, day=6), qlog_miles=miles, length=miles)
        _put(cache, _name(6), _bulge(0.0))
        recluster_routes(cache, RouteConfig(), places)
        north_id = _ids(cache)[_name(1)][1]
        south_id = _ids(cache)[_name(3)][1]
        assert north_id is not None and south_id is not None
        assert north_id != south_id
        assert _ids(cache)[_name(5)] == ("member", north_id)
        assert cache.assignment_map()[_name(5)].reason == "tiebreak"
        assert _ids(cache)[_name(6)][0] == "fallback"
        text = render_route_report(
            cache,
            cfg=RouteConfig(),
            places=places,
            route_ids=set(),
            display_tz="America/Los_Angeles",
        )
        assert "tiebreak=1" in text
        assert "fallback_detail " in text
        assert "dev_m=" in text
        assert "length=pass" in text
        assert "cover=" in text


def test_length_check_breaks_a_path_tie(tmp_path: Path) -> None:
    short = 5.5
    long = 12.0
    with Cache(tmp_path / "c.sqlite") as cache:
        _seed(cache, _name(1), _ms(9, day=1), qlog_miles=short, length=short)
        _put(cache, _name(1), _bulge(_north(250)))
        _seed(cache, _name(2), _ms(9, day=2), qlog_miles=short, length=short)
        _put(cache, _name(2), _bulge(_north(250)))
        _seed(cache, _name(3), _ms(10, day=3), qlog_miles=long, length=long)
        _put(cache, _name(3), _bulge(-_north(250)))
        _seed(cache, _name(4), _ms(10, day=4), qlog_miles=long, length=long)
        _put(cache, _name(4), _bulge(-_north(250)))
        _seed(cache, _name(5), _ms(11, day=5), qlog_miles=short, length=short)
        _put(cache, _name(5), _bulge(_north(40)))
        recluster_routes(cache, RouteConfig())
        short_id = _ids(cache)[_name(1)][1]
        assert short_id is not None
        assert _ids(cache)[_name(5)][1] == short_id
        assert cache.assignment_map()[_name(5)].reason == "length"


def test_empty_route_stays_numbered_and_leaves_the_site(tmp_path: Path) -> None:
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(18, day=3))
        _put(cache, _name(3), _line(WORK, HOME))
        _seed(cache, _name(4), _ms(18, day=4))
        _put(cache, _name(4), _line(WORK, HOME))
        recluster_routes(cache, RouteConfig())
        assert len(cache.route_def_map()) == 2
        _put(cache, _name(3), _line(HOME, WORK))
        _put(cache, _name(4), _line(HOME, WORK))
        recluster_routes(cache, RouteConfig())
        forward = _ids(cache)[_name(1)][1]
        assert _ids(cache)[_name(3)][1] == forward
        stored = cache.route_def_map()
        assert len(stored) == 2
        retired = [route for route in stored.values() if route.route_id != forward]
        assert len(retired) == 1
        assert retired[0].pair_route_id is None
        assert stored[forward].pair_route_id is None
        when = datetime(2026, 9, 11, 10, 0, tzinfo=TZ)
        files = build_site_files(**_publish_kwargs(cache, None, when))
        stats = json.loads(files["stats.json"])
        assert retired[0].route_id not in {item["id"] for item in stats["routes"]}
        assert f"routes/route-{retired[0].route_id}.html" not in files
        assert "Return route" not in files[f"routes/route-{forward}.html"]
        site = tmp_path / "site"
        stale = site / "routes" / f"route-{retired[0].route_id}.html"
        stale.parent.mkdir(parents=True)
        stale.write_text("<html>old</html>", encoding="utf-8")
        write_site_files(site, files)
        assert not stale.exists()
        _seed(cache, _name(5), _ms(12, day=5))
        _put(cache, _name(5), [(0.0, 0.02), (0.0, 0.04)])
        _seed(cache, _name(6), _ms(12, day=6))
        _put(cache, _name(6), [(0.0, 0.02), (0.0, 0.04)])
        recluster_routes(cache, RouteConfig())
        fresh = _ids(cache)[_name(5)][1]
        assert fresh is not None
        assert fresh != retired[0].route_id
        assert fresh != forward


def test_best_branch_needs_three_drives() -> None:
    one = type("Row", (), {"git_branch": "nightly", "drives": 1, "engaged_s": 10.0, "total_s": 20.0})()
    three = type("Row", (), {"git_branch": "release", "drives": 3, "engaged_s": 9.0, "total_s": 30.0})()
    assert _best_branch([one]) == "—"
    assert _best_branch([one, three]) == "release (n=3)"
    assert _best_branch([one, three], RouteConfig(best_min_drives=5)) == "—"


def test_phone_route_list_and_favicon_are_in_the_page(tmp_path: Path) -> None:
    when = datetime(2026, 9, 11, 10, 0, tzinfo=TZ)
    with Cache(tmp_path / "c.sqlite") as cache:
        _ab_pair(cache, 1, 2)
        _seed(cache, _name(3), _ms(9, day=3))
        _put(cache, _name(3), _line(HOME, WORK))
        recluster_routes(cache, RouteConfig())
        files = build_site_files(**_publish_kwargs(cache, None, when))
    page = files["index.html"]
    assert 'data-label="Diseng./10 mi"' in page
    assert 'href="data:,"' in page
    assert "@media (max-width: 42rem)" in page
    assert 'class="branch-picker"' in files["filter.html"]
    assert "branches selected" in files["filter.html"]


def test_routes_file_sets_the_commute_zone(tmp_path: Path) -> None:
    path = tmp_path / "routes.json"
    path.write_text('{"commute_zone_m": 1500}\n', encoding="utf-8")
    assert load_route_config(path).commute_zone_m == 1500.0


def _home_work(cache, places: Places):
    return home_work_place_ids(cache.place_map(), places, place_radius_m=250.0)


def _publish_kwargs(cache, places: Places, when: datetime) -> dict:
    return {
        "drives": list(cache.iter_drives()),
        "generated_at": when,
        "display_tz": "America/Los_Angeles",
        "commute_route_ids": None,
        "weights_lookup": None,
        "places": places,
        "endpoints_by_route": {},
        "profiles_by_route": cache.engagement_map(),
        "assignments": cache.assignment_map(),
        "route_defs": list(cache.route_def_map().values()),
        "stored_places": cache.place_map(),
        "labels": {1: "Store"},
        "cfg": RouteConfig(),
    }


def _ab_pair(cache, left: int, right: int, commit: str = "abc1111") -> None:
    _seed(cache, _name(left), _ms(9, day=left), commit=commit)
    _put(cache, _name(left), _line(HOME, WORK))
    _seed(cache, _name(right), _ms(9, day=right), commit=commit)
    _put(cache, _name(right), _line(HOME, WORK))
