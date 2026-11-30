"""Cascade commute rules and the previous-end hint.

Coordinates and route ids here are synthetic. Nothing is a real place.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from helpers import drive_row
from op_usage.cache import Cache, RouteEndpoints
from op_usage.commute import (
    COMMUTE_MILES_MAX,
    COMMUTE_MILES_MIN,
    COMMUTE_NEAR_M,
    COMMUTE_WINDOW_MARGIN_MIN,
    COMMUTE_WINDOW_TIMES,
    HINT_COUNTER_STEP,
    HINT_MAX_GAP_S,
    build_commute_report,
    format_commute_report,
    is_commute_drive,
    partition_by_places,
    previous_end_hints,
)
from op_usage.places import (
    EARTH_RADIUS_M,
    HOME_RADIUS_M,
    WORK_RADIUS_M,
    Place,
    Places,
    distance_m,
    within,
)
from op_usage.site import render_drives

HOME = (10.0, 20.0)
LA = "America/Los_Angeles"
ZONE = ZoneInfo(LA)
DONGLE = "aaaaaaaaaaaaaaaa"
OTHER = "bbbbbbbbbbbbbbbb"
WHEN = datetime(2026, 1, 15, 18, 0, tzinfo=timezone.utc)


def _north(lat: float, lon: float, meters: float) -> tuple[float, float]:
    dlat = (meters / EARTH_RADIUS_M) * (180.0 / math.pi)
    return lat + dlat, lon


def _places() -> Places:
    work = _north(*HOME, 6_000)
    return Places(
        home=Place(HOME[0], HOME[1], HOME_RADIUS_M),
        work=Place(work[0], work[1], WORK_RADIUS_M),
    )


def _ms(hour: int, minute: int, second: int = 0, *, day: int = 15) -> int:
    local = datetime(2024, 1, day, hour, minute, second, tzinfo=ZONE)
    return int(local.timestamp() * 1000)


def _name(counter: int, dongle: str = DONGLE, uid: str = "bbbbbbbbbb") -> str:
    return f"{dongle}|{counter:08x}--{uid}"


def _drive(
    name: str,
    start_ms: int,
    *,
    miles: float = 6.2,
    length: float = 0.5,
    end_ms: int | None = None,
    dongle: str = DONGLE,
    engaged: float = 30.0,
    duration: float = 600.0,
    branch: str = "nightly",
    commit: str = "abc",
) -> object:
    return drive_row(
        route_name=name,
        dongle_id=dongle,
        start_time_utc_ms=start_ms,
        end_time_utc_ms=start_ms + 20 * 60 * 1000 if end_ms is None else end_ms,
        length_miles=length,
        qlog_miles=miles,
        total_drive_time_s=duration,
        engaged_time_s=engaged,
        git_commit=commit,
        git_branch=branch,
    )


def _ends(name: str, start, end) -> RouteEndpoints:
    s_lat = s_lon = e_lat = e_lon = None
    if start is not None:
        s_lat, s_lon = start
    if end is not None:
        e_lat, e_lon = end
    return RouteEndpoints(name, s_lat, s_lon, e_lat, e_lon)


def _is(drive, ends, places, ids=(), tz=LA, hint=None) -> bool:
    return is_commute_drive(
        drive,
        places=places,
        endpoints=ends,
        route_ids=set(ids),
        display_tz=tz,
        hint_start=hint,
    )


def _no_secrets(text: str, places: Places, drives) -> None:
    for drive in drives:
        assert drive.route_name not in text
        assert drive.dongle_id not in text
    for place in (places.home, places.work):
        assert f"{place.latitude:.4f}" not in text
        assert f"{place.longitude:.4f}" not in text


def test_constants_match_the_requested_band() -> None:
    assert COMMUTE_MILES_MIN == 5.3
    assert COMMUTE_MILES_MAX == 7.0
    assert COMMUTE_WINDOW_MARGIN_MIN == 45
    assert COMMUTE_WINDOW_TIMES == ((13, 0), (18, 0), (18, 15), (22, 0))
    assert COMMUTE_NEAR_M == 1000.0
    assert HINT_COUNTER_STEP == 1
    assert HINT_MAX_GAP_S == 12 * 60 * 60
    assert HOME_RADIUS_M == 150
    assert WORK_RADIUS_M == 500


def test_zone_rule_is_unchanged_by_miles_and_time() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    name = _name(1)
    early = _drive(name, _ms(3, 0), miles=0.4, length=0.4)
    assert _is(early, _ends(name, HOME, work), places)
    assert _is(early, _ends(name, work, HOME), places)
    assert not _is(early, _ends(name, HOME, HOME), places)
    # Just outside the home radius, and outside the distance/time rule.
    almost = _north(*HOME, 200)
    assert not within(*almost, places.home)
    assert not _is(early, _ends(name, almost, work), places)


def test_no_fix_uses_only_distance_and_time() -> None:
    places = _places()
    name = _name(4)
    night = _drive(name, _ms(22, 5), miles=6.2, length=0.5)
    afternoon = _drive(name, _ms(15, 0), miles=6.2, length=0.5)
    short = _drive(name, _ms(22, 5), miles=3.0, length=3.0)
    assert _is(night, None, places)
    assert not _is(afternoon, None, places)
    assert not _is(short, None, places)
    assert not _is(night, None, None)
    assert _is(night, None, None, ids={name.split("|", 1)[1]})
    # qlog miles win over a short comma distance, and the other way too.
    assert _is(_drive(name, _ms(22, 5), miles=6.2, length=0.5), None, places)
    assert not _is(_drive(name, _ms(22, 5), miles=0.5, length=6.2), None, places)


@pytest.mark.parametrize("miles", [COMMUTE_MILES_MIN, COMMUTE_MILES_MAX, 5.3, 7.0])
def test_miles_band_includes_the_edges(miles: float) -> None:
    places = _places()
    drive = _drive(_name(1), _ms(22, 0), miles=miles, length=0.4)
    assert _is(drive, None, places)


@pytest.mark.parametrize("miles", [5.29, 7.01])
def test_miles_band_excludes_just_outside(miles: float) -> None:
    places = _places()
    drive = _drive(_name(1), _ms(22, 0), miles=miles, length=miles)
    assert not _is(drive, None, places)


@pytest.mark.parametrize(
    ("hour", "minute", "second", "ok"),
    [
        (12, 15, 0, True),
        (12, 14, 0, False),
        (13, 45, 0, True),
        (13, 46, 0, False),
        (21, 15, 0, True),
        (21, 14, 0, False),
        (22, 45, 0, True),
        (22, 46, 0, False),
        (22, 45, 1, False),
        (19, 0, 0, True),
        (19, 1, 0, False),
        (18, 10, 0, True),
        (15, 0, 0, False),
    ],
)
def test_time_window_edges(hour: int, minute: int, second: int, ok: bool) -> None:
    places = _places()
    drive = _drive(_name(1), _ms(hour, minute, second), miles=6.0)
    assert _is(drive, None, places) is ok


def test_window_wraps_across_midnight(monkeypatch) -> None:
    monkeypatch.setattr("op_usage.commute.COMMUTE_WINDOW_TIMES", ((23, 50),))
    places = _places()
    inside = _drive(_name(1), _ms(0, 20), miles=6.0)
    outside = _drive(_name(1), _ms(0, 40), miles=6.0)
    assert _is(inside, None, places)
    assert not _is(outside, None, places)


def test_display_timezone_is_the_one_passed_in() -> None:
    places = _places()
    drive = _drive(_name(1), _ms(22, 5), miles=6.2)
    assert _is(drive, None, places, tz=LA)
    assert not _is(drive, None, places, tz="UTC")


def test_one_end_in_a_zone_other_missing() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    name = _name(2)
    night = _drive(name, _ms(22, 5), miles=6.2, length=0.5)
    afternoon = _drive(name, _ms(15, 0), miles=6.2, length=0.5)
    assert _is(night, _ends(name, None, HOME), places)
    assert _is(night, _ends(name, work, None), places)
    assert not _is(afternoon, _ends(name, None, HOME), places)
    # 600 m is outside the home radius, so a lone fix there contradicts.
    away = _north(*HOME, 600)
    assert not within(*away, places.home)
    assert distance_m(*HOME, *away) < COMMUTE_NEAR_M
    assert not _is(night, _ends(name, None, away), places)


def test_near_miss_includes_1000_m_and_excludes_just_outside() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    name = _name(3)
    night = _drive(name, _ms(22, 5), miles=6.2, length=0.5)
    on_edge = _north(*work, 1000)
    just_out = _north(*work, 1000.05)
    assert distance_m(*work, *on_edge) == pytest.approx(1000, abs=1e-3)
    assert distance_m(*work, *just_out) > 1000
    assert not within(*on_edge, places.work)
    assert _is(night, _ends(name, HOME, on_edge), places)
    assert not _is(night, _ends(name, HOME, just_out), places)

    cold = _north(*HOME, 600)
    assert _is(night, _ends(name, cold, work), places)
    assert not _is(_drive(name, _ms(22, 5), miles=2.0, length=2.0), _ends(name, HOME, on_edge), places)

    far = _north(*work, 1500)
    assert not _is(night, _ends(name, HOME, far), places)
    assert not _is(night, _ends(name, cold, far), places)


def test_route_list_fallback_stays_for_no_usable_fix() -> None:
    places = _places()
    name = _name(8)
    quiet = _drive(name, _ms(3, 0), miles=2.0, length=2.0)
    listed = {_name(8).split("|", 1)[1]}
    assert _is(quiet, None, places, ids=listed)
    assert _is(quiet, _ends(name, None, None), places, ids=listed)
    assert not _is(quiet, None, places)
    far = _ends(name, (0.0, 0.0), (1.0, 1.0))
    assert not _is(quiet, far, places, ids=listed)
    away = _north(*HOME, 600)
    lone = _ends(name, None, away)
    assert _is(quiet, lone, places, ids=listed)
    night = _drive(name, _ms(22, 5), miles=6.2, length=0.5)
    assert not _is(night, lone, places)


def test_previous_end_hint_guardrails() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    gap = HINT_MAX_GAP_S * 1000
    base = _ms(10, 0)
    prev_end = base + 2 * 60 * 60 * 1000

    def pair(counter_prev, counter_cur, start_off, *, dongle=DONGLE, end=HOME, with_end=True):
        prev_name = _name(counter_prev, dongle)
        cur_name = _name(counter_cur, dongle, uid="cccccccccc")
        prev = _drive(prev_name, base, end_ms=prev_end, dongle=dongle, miles=2.0, length=2.0)
        cur = _drive(
            cur_name,
            prev_end + start_off,
            end_ms=prev_end + start_off + 20 * 60 * 1000,
            dongle=dongle,
            miles=2.0,
            length=2.0,
        )
        ends = {
            prev_name: _ends(prev_name, work, end) if with_end else _ends(prev_name, work, None),
        }
        return prev, cur, ends

    def hinted(counter_prev, counter_cur, start_off, **kwargs):
        prev, cur, ends = pair(counter_prev, counter_cur, start_off, **kwargs)
        found = previous_end_hints([prev, cur], ends)
        return cur.route_name in found, found

    ok, found = hinted(0, 1, 60 * 60 * 1000)
    assert ok
    assert within(*found[_name(1, uid="cccccccccc")], places.home)

    ok, _found = hinted(0x0A, 0x0B, 60 * 60 * 1000)
    assert ok
    ok, _found = hinted(1, 3, 60 * 60 * 1000)
    assert not ok
    ok, _found = hinted(0x0A, 0x00, 60 * 60 * 1000)
    assert not ok
    ok, _found = hinted(5, 1, 60 * 60 * 1000)
    assert not ok
    ok, _found = hinted(1, 2, 60 * 60 * 1000, with_end=False)
    assert not ok
    ok, _found = hinted(1, 2, gap)
    assert ok
    ok, _found = hinted(1, 2, gap + 1)
    assert not ok
    ok, _found = hinted(1, 2, -60 * 60 * 1000)
    assert not ok

    # Other dongle, even with the next counter, is not the previous drive.
    cur = _drive(_name(2, OTHER, uid="cccccccccc"), prev_end + 60 * 60 * 1000, dongle=OTHER, miles=2.0)
    stranger = _drive(_name(1), base, end_ms=prev_end, dongle=DONGLE, miles=2.0)
    found = previous_end_hints(
        [stranger, cur],
        {stranger.route_name: _ends(stranger.route_name, work, HOME)},
    )
    assert cur.route_name not in found

    # Date-style ids have no hex counter.
    old = _drive("aaaaaaaaaaaaaaaa|2024-01-15--08-30-00", base, end_ms=prev_end, miles=2.0)
    nxt = _drive("aaaaaaaaaaaaaaaa|2024-01-15--10-30-00", prev_end + 1000, miles=2.0)
    found = previous_end_hints(
        [old, nxt],
        {old.route_name: _ends(old.route_name, work, HOME)},
    )
    assert nxt.route_name not in found


def test_hint_does_not_chain_or_skip() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    a = _drive(_name(1), _ms(10, 0), end_ms=_ms(10, 30), miles=2.0, length=2.0)
    b = _drive(_name(2), _ms(11, 0), end_ms=_ms(11, 30), miles=2.0, length=2.0)
    c = _drive(_name(3), _ms(12, 0), end_ms=_ms(12, 20), miles=2.0, length=2.0)
    ends = {a.route_name: _ends(a.route_name, work, HOME)}
    found = previous_end_hints([a, b, c], ends)
    assert c.route_name not in found
    assert not _is(c, _ends(c.route_name, None, work), places, hint=found.get(c.route_name))

    # Skipping the middle drive would see counters 1 then 2 and accept the hint.
    middle = _drive(_name(9), _ms(11, 0), end_ms=_ms(11, 30), miles=2.0, length=2.0)
    later = _drive(_name(2, uid="cccccccccc"), _ms(12, 0), end_ms=_ms(12, 20), miles=2.0, length=2.0)
    found = previous_end_hints([a, middle, later], ends)
    assert later.route_name not in found
    report = build_commute_report(
        [a, middle, later],
        places=places,
        endpoints_by_route={
            **ends,
            later.route_name: _ends(later.route_name, None, work),
        },
        route_ids=set(),
        display_tz=LA,
    )
    assert report.hint_only == 0
    assert report.hint_zone == 0
    text = format_commute_report(report)
    assert " hint_zone\n" not in text
    _no_secrets(text, places, [a, middle, later])


def test_hint_zone_does_not_need_distance_or_time() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    prev = _drive(_name(1), _ms(1, 0), end_ms=_ms(1, 30), miles=20.0, length=20.0, branch="prev")
    cur = _drive(
        _name(2),
        _ms(3, 0),
        end_ms=_ms(3, 20),
        miles=2.0,
        length=0.5,
        branch="hint-branch",
        commit="def",
    )
    ends = {
        prev.route_name: _ends(prev.route_name, (0.0, 0.0), HOME),
        cur.route_name: _ends(cur.route_name, None, work),
    }
    assert not _is(cur, ends[cur.route_name], places)
    hints = previous_end_hints([prev, cur], ends)
    assert cur.route_name in hints
    assert _is(cur, ends[cur.route_name], places, hint=hints[cur.route_name])
    # A real start is not replaced, even when the stand-in would have matched.
    real = _ends(cur.route_name, _north(*HOME, 2_000), work)
    assert not _is(cur, real, places, hint=hints[cur.route_name])

    report = build_commute_report(
        [prev, cur],
        places=places,
        endpoints_by_route=ends,
        route_ids=set(),
        display_tz=LA,
    )
    text = format_commute_report(report)
    assert report.hint_only == 1
    assert report.hint_zone == 1
    assert report.commute_new == 1
    assert "2024-01-15 03:00 2.0 hint_zone\n" in text
    _no_secrets(text, places, [prev, cur])

    commute, other = partition_by_places([prev, cur], places, ends, set(), display_tz=LA)
    assert [d.route_name for d in commute] == [cur.route_name]
    assert [d.route_name for d in other] == [prev.route_name]


def test_hint_near_miss_still_needs_distance_and_time() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    near = _north(*work, 800)
    assert not within(*near, places.work)
    assert distance_m(*work, *near) < COMMUTE_NEAR_M
    prev = _drive(_name(1), _ms(16, 0), end_ms=_ms(16, 20), miles=2.0, length=2.0)
    cur = _drive(_name(2), _ms(22, 5), miles=6.2, length=0.5)
    ends = {
        prev.route_name: _ends(prev.route_name, (0.0, 0.0), HOME),
        cur.route_name: _ends(cur.route_name, None, near),
    }
    assert not _is(cur, ends[cur.route_name], places)
    hints = previous_end_hints([prev, cur], ends)
    assert _is(cur, ends[cur.route_name], places, hint=hints[cur.route_name])
    quiet = _drive(_name(2), _ms(22, 5), miles=2.0, length=2.0)
    assert not _is(quiet, ends[cur.route_name], places, hint=hints[cur.route_name])

    report = build_commute_report(
        [prev, cur],
        places=places,
        endpoints_by_route=ends,
        route_ids=set(),
        display_tz=LA,
    )
    text = format_commute_report(report)
    assert report.hint_only == 1
    assert report.hint_zone == 0
    assert "2024-01-15 22:05 6.2 hint_near_miss\n" in text
    _no_secrets(text, places, [prev, cur])


def test_hint_does_not_remove_a_distance_time_commute() -> None:
    places = _places()
    far = _north(*HOME, 2_000)
    prev = _drive(_name(1), _ms(16, 0), end_ms=_ms(16, 30), miles=2.0, length=2.0)
    cur = _drive(_name(2), _ms(22, 5), miles=6.2, length=0.5)
    ends = {prev.route_name: _ends(prev.route_name, (0.0, 0.0), far)}
    assert _is(cur, None, places)
    hints = previous_end_hints([prev, cur], ends)
    assert cur.route_name in hints
    assert not _in_zone(hints[cur.route_name], places)
    assert _is(cur, None, places, hint=hints[cur.route_name])
    report = build_commute_report(
        [prev, cur],
        places=places,
        endpoints_by_route=ends,
        route_ids=set(),
        display_tz=LA,
    )
    assert report.cascade_new_no_fix == 1
    assert report.hint_only == 0
    assert report.commute_new == 1


def _in_zone(point, places) -> bool:
    return within(point[0], point[1], places.home) or within(point[0], point[1], places.work)


def test_hint_section_counts_gaps_for_qualifying_drives() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    far = _north(*HOME, 2_000)

    def prev_cur(dongle, counter, gap_ms, end, *, miles=2.0, hour=3, minute=0, duration=600.0, start=None):
        prev_end = _ms(hour, minute) - gap_ms
        prev = _drive(
            _name(counter, dongle),
            prev_end - 30 * 60 * 1000,
            end_ms=prev_end,
            dongle=dongle,
            miles=20.0,
            length=20.0,
            commit="p" + dongle[-1],
        )
        cur = _drive(
            _name(counter + 1, dongle, uid="cccccccccc"),
            _ms(hour, minute),
            dongle=dongle,
            miles=miles,
            length=0.5,
            duration=duration,
            commit="c" + dongle[-1],
        )
        ends = {
            prev.route_name: _ends(prev.route_name, (0.0, 0.0), end),
            cur.route_name: _ends(cur.route_name, start, work if end is HOME else None),
        }
        return [prev, cur], ends

    # 20 min, hint in home, end at work, outside the distance/time rule.
    a_drives, a_ends = prev_cur(DONGLE, 1, 20 * 60 * 1000, HOME)
    # 3 h, hint not in a zone. Miles and time make it a no-fix commute on its own.
    b_drives, b_ends = prev_cur(OTHER, 1, 3 * 60 * 60 * 1000, far, miles=6.2, hour=22, minute=5)
    # 13 h, hint would be in home but the gap is past the default.
    c_dongle = "cccccccccccccccc"
    c_drives, c_ends = prev_cur(c_dongle, 4, 13 * 60 * 60 * 1000, HOME)
    # Not consecutive.
    d_dongle = "dddddddddddddddd"
    d_prev = _drive(_name(1, d_dongle), _ms(8, 0), end_ms=_ms(8, 30), dongle=d_dongle, miles=20, length=20)
    d_cur = _drive(_name(3, d_dongle), _ms(9, 0), dongle=d_dongle, miles=2.0, length=2.0)
    d_ends = {d_prev.route_name: _ends(d_prev.route_name, (0.0, 0.0), HOME)}
    # Too short to qualify.
    e_dongle = "eeeeeeeeeeeeeeee"
    e_drives, e_ends = prev_cur(e_dongle, 1, 10 * 60 * 1000, HOME, duration=100.0)
    # Has its own start, so it is not a missing-start drive.
    f_dongle = "ffffffffffffffff"
    f_drives, f_ends = prev_cur(f_dongle, 1, 10 * 60 * 1000, HOME, start=HOME)

    drives = a_drives + b_drives + c_drives + [d_prev, d_cur] + e_drives + f_drives
    ends = {}
    ends.update(a_ends)
    ends.update(b_ends)
    ends.update(c_ends)
    ends.update(d_ends)
    ends.update(e_ends)
    ends.update(f_ends)
    # The 13 h pair's current drive needs an end at work for the geometry, already set.
    report = build_commute_report(
        drives,
        places=places,
        endpoints_by_route=ends,
        route_ids=set(),
        display_tz=LA,
    )
    assert report.hint_no_start == 4
    assert report.hint_eligible == 3
    assert report.hint_gap["30m"] == 1
    assert report.hint_gap["2h"] == 1
    assert report.hint_gap["6h"] == 2
    assert report.hint_gap["12h"] == 2
    assert report.hint_gap_any == 3
    assert report.hint_in_zone == 1
    assert report.hint_only == 1
    assert report.hint_zone == 1
    text = format_commute_report(report)
    assert "hint_gap_30m=1\n" in text
    assert "hint_gap_12h=2\n" in text
    assert "hint_gap_any=3\n" in text
    popped = (
        report.cascade_unchanged
        + report.cascade_new_no_fix
        + report.cascade_new_one_end_missing
        + report.cascade_new_near_miss
        + report.cascade_rejected
    )
    assert popped == report.drives
    _no_secrets(text, places, drives)


def test_cascade_line_includes_a_drive_the_page_drops() -> None:
    places = _places()
    drive = _drive(_name(1), _ms(22, 5), miles=6.2, length=0.5, engaged=0.0)
    report = build_commute_report(
        [drive],
        places=places,
        endpoints_by_route={},
        route_ids=set(),
        display_tz=LA,
    )
    assert report.cascade_new_no_fix == 1
    assert report.commute_new == 0
    assert report.hint_no_start == 0
    text = format_commute_report(report)
    assert "2024-01-15 22:05 6.2 no_fix\n" in text
    _no_secrets(text, places, [drive])


def test_report_does_not_change_cached_endpoints(tmp_path: Path) -> None:
    places = _places()
    name = _name(1)
    db = tmp_path / "c.sqlite"
    with Cache(db) as cache:
        drive = _drive(name, _ms(22, 5), miles=6.2)
        cache.upsert_route_meta(drive)
        cache.save_route_endpoints(
            name,
            start_lat=None,
            start_lon=None,
            end_lat=places.home.latitude,
            end_lon=places.home.longitude,
        )
        cache.commit()
        before = cache.get_route_endpoints(name)
        assert before is not None
        build_commute_report(
            list(cache.iter_drives()),
            places=places,
            endpoints_by_route=cache.endpoint_map(),
            route_ids=set(),
            display_tz=LA,
        )
        after = cache.get_route_endpoints(name)
    assert after is not None
    assert after.start_lat is None and after.start_lon is None
    assert after.end_lat == before.end_lat
    assert after.end_lon == before.end_lon
    assert after.reader_version == before.reader_version


def test_page_uses_the_display_zone_and_does_not_print_coordinates() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    timed = _drive(
        _name(7),
        _ms(22, 5),
        miles=6.2,
        length=0.5,
        branch="time-branch",
        commit="time",
    )
    la = render_drives(
        [timed],
        generated_at=WHEN,
        display_tz=LA,
        commute_route_ids=set(),
        places=places,
        endpoints_by_route={},
    )
    utc = render_drives(
        [timed],
        generated_at=WHEN,
        display_tz="UTC",
        commute_route_ids=set(),
        places=places,
        endpoints_by_route={},
    )
    assert "time-branch" in _slots(la, "commute")
    assert "time-branch" not in _slots(la, "other")
    assert "time-branch" in _slots(utc, "other")
    assert "time-branch" not in _slots(utc, "commute")

    prev = _drive(
        _name(1),
        _ms(1, 0),
        end_ms=_ms(1, 20),
        miles=20.0,
        length=20.0,
        branch="prev-branch",
        commit="prev",
    )
    hinted = _drive(
        _name(2),
        _ms(3, 0),
        miles=2.0,
        length=0.5,
        branch="hint-branch",
        commit="hint",
    )
    other = _drive(
        _name(4),
        _ms(15, 0),
        miles=4.0,
        length=4.0,
        branch="other-branch",
        commit="othr",
    )
    ends = {
        prev.route_name: _ends(prev.route_name, (0.0, 0.0), HOME),
        hinted.route_name: _ends(hinted.route_name, None, work),
    }
    page = render_drives(
        [prev, hinted, other],
        generated_at=WHEN,
        display_tz=LA,
        commute_route_ids=set(),
        places=places,
        endpoints_by_route=ends,
    )
    assert "hint-branch" in _slots(page, "commute")
    assert "other-branch" in _slots(page, "other")
    assert "hint-branch" not in _slots(page, "other")
    _no_secrets(page, places, [prev, hinted, other])
    assert "Version 1.4.0" in page


def _slots(page: str, side: str) -> str:
    import re

    chunks = re.findall(
        rf'<div class="slot {side}(?: empty)?">(.*?)</div>',
        page,
        flags=re.S,
    )
    return "\n".join(chunks)
