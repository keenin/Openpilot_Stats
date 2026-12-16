"""Engagement along the route.

Coordinates in this file are synthetic. Nothing here is a real place.
"""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from helpers import drive_row, seed_local_qlogs, speed_qlog

from op_usage import SITE_VERSION
from op_usage.cache import SCHEMA_VERSION, Cache, EngagementRow, RouteEndpoints
from op_usage.commute import (
    HOME_DINNER,
    HOME_NIGHT,
    TO_HOME,
    TO_WORK,
    commute_direction,
    route_kind,
)
from op_usage.engagement import (
    BIN_M,
    N_BINS,
    PROFILE_VERSION,
    build_branch_chart,
    chart_bin_counts,
    fill_engagement_profiles,
    profile_from_streams,
)
from op_usage.places import EARTH_RADIUS_M, Place, Places
from op_usage.qlog import (
    GEAR_SOURCE,
    NS,
    PARSER_VERSION,
    SELFDRIVE_SOURCE,
    EnabledSample,
    MotionSample,
    encode_synthetic_qlog,
    extract_engaged_time,
    integrate_speed_miles,
)
from op_usage.site import render_drives

LA = "America/Los_Angeles"
WHEN = datetime(2026, 6, 1, 12, 0, tzinfo=ZoneInfo("UTC"))
HOME = (0.0, 0.0)
WORK_M = 6_000.0


def _north(meters: float) -> tuple[float, float]:
    return ((meters / EARTH_RADIUS_M) * (180.0 / math.pi), 0.0)


WORK = _north(WORK_M)


def _places() -> Places:
    return Places(
        home=Place(HOME[0], HOME[1], 150.0),
        work=Place(WORK[0], WORK[1], 500.0),
    )


def _ms(hour: int, minute: int = 0, tz: str = LA) -> int:
    stamp = datetime(2026, 1, 15, hour, minute, tzinfo=ZoneInfo(tz))
    return int(stamp.timestamp() * 1000)


def _drive(name: str, hour: int, minute: int = 0, **kwargs) -> object:
    tz = kwargs.pop("tz", LA)
    start = _ms(hour, minute, tz)
    commit = kwargs.pop("git_commit", "a" * 40)
    branch = kwargs.pop("git_branch", "alpha-branch")
    return drive_row(
        route_name=name,
        start_time_utc_ms=start,
        end_time_utc_ms=start + 3_600_000,
        git_commit=commit,
        git_branch=branch,
        total_drive_time_s=kwargs.pop("total_drive_time_s", 3600.0),
        engaged_time_s=kwargs.pop("engaged_time_s", 1800.0),
        length_miles=kwargs.pop("length_miles", 10.0),
        **kwargs,
    )


def _ends(name: str, start, end) -> RouteEndpoints:
    def _part(point, index):
        if point is None:
            return None
        return point[index]

    return RouteEndpoints(name, _part(start, 0), _part(start, 1), _part(end, 0), _part(end, 1), 1)


def _profile(name: str, samples=None, engaged=None, ticks=()) -> EngagementRow:
    if samples is None:
        samples = (1,) * N_BINS
    if engaged is None:
        engaged = (1,) * N_BINS
    return EngagementRow(
        name,
        PROFILE_VERSION,
        int(BIN_M),
        tuple(samples),
        tuple(engaged),
        tuple(ticks),
    )


def _counts(*pairs: tuple[int, int, int]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    samples = [0] * N_BINS
    engaged = [0] * N_BINS
    for index, n_samples, n_engaged in pairs:
        samples[index] = n_samples
        engaged[index] = n_engaged
    return tuple(samples), tuple(engaged)


def _motion(seconds: float, speed: float) -> MotionSample:
    return MotionSample(int(round(seconds * NS)), speed)


def _enabled(seconds: float, flag: bool) -> EnabledSample:
    return EnabledSample(int(round(seconds * NS)), flag, SELFDRIVE_SOURCE)


def _chart(drives, ends, profiles, hints=None, tz=LA):
    return build_branch_chart(
        drives,
        profiles=profiles,
        places=_places(),
        endpoints_by_route=ends,
        hints={} if hints is None else hints,
        display_tz=tz,
    )


def test_bins_cover_the_whole_drive() -> None:
    # 200 m/s, one sample per second. Sample i is at i * 200 m.
    motion = [_motion(i, 200.0) for i in range(60)]
    profile = profile_from_streams([], motion)
    assert len(profile.sample_counts) > N_BINS
    assert profile.sample_counts[0] == 1
    assert profile.sample_counts[49] == 1
    assert profile.sample_counts[59] == 1
    assert sum(profile.sample_counts) == 60
    assert max(profile.sample_counts) == 1
    assert N_BINS == 50
    assert BIN_M == 200

    steady = [_motion(i, 10.0) for i in range(11)]
    miles = integrate_speed_miles(steady)
    assert miles == pytest.approx(100.0 / 1609.344)
    binned = profile_from_streams([], steady)
    assert sum(binned.sample_counts) == 11
    assert binned.sample_counts[0] == 11


def test_legacy_lump_is_rebuilt_and_not_mixed_into_a_long_line(tmp_path: Path) -> None:
    legacy = EngagementRow(
        route_name="dongle|old",
        profile_version=1,
        bin_m=200,
        sample_counts=(1,) * 49 + (20,),
        engaged_counts=(1,) * N_BINS,
        disengage_m=(),
    )
    current = EngagementRow(
        route_name="dongle|new",
        profile_version=PROFILE_VERSION,
        bin_m=200,
        sample_counts=(1,) * 70,
        engaged_counts=(1,) * 70,
        disengage_m=(),
    )
    samples, _engaged = chart_bin_counts([legacy, current])
    assert len(samples) == 70
    assert samples[49] == 1
    assert samples[59] == 1
    qdir = tmp_path / "qlogs"
    name = "dongle|old"
    seed_local_qlogs(qdir, name, speed_qlog(2.0, 30), maxqlog=0, dongle_id="dongle")
    with Cache(tmp_path / "c.sqlite") as cache:
        cache.upsert_route_meta(drive_row(route_name=name, dongle_id="dongle", maxqlog=0, qlog_parsed=False, engaged_time_s=None))
        cache.save_engaged(name, 12.0, SELFDRIVE_SOURCE, 20.0, parser_version=4, qlog_miles=1.5)
        cache.save_engagement(
            name,
            profile_version=1,
            bin_m=200,
            sample_counts=(1,) * N_BINS,
            engaged_counts=(1,) * N_BINS,
            disengage_m=(),
        )
        cache.commit()
        stats = fill_engagement_profiles(cache, qdir, jobs=1)
        assert stats.updated == 1
        assert stats.skipped_current == 0
        stored = cache.get_engagement(name)
        assert stored is not None
        assert stored.profile_version == PROFILE_VERSION
        skipped = fill_engagement_profiles(cache, qdir, jobs=1, only_missing=True)
        assert skipped.updated == 0
        assert skipped.skipped_current == 1


def test_parked_prefix_and_large_gap_do_not_add_distance() -> None:
    parked = [_motion(i, 0.0) for i in range(3)]
    moving = parked + [_motion(3, 10.0), _motion(4, 10.0)]
    profile = profile_from_streams([], moving)
    assert sum(profile.sample_counts) == 2
    assert profile.sample_counts[0] == 2

    # 10 s gap is past the 5 s rule, so the second sample stays at 0 m.
    gapped = profile_from_streams([], [_motion(0, 20.0), _motion(10, 20.0)])
    assert gapped.sample_counts[0] == 2
    assert sum(gapped.sample_counts) == 2


def test_disengage_while_moving_is_recorded() -> None:
    motion = [_motion(i * 5, 10.0) for i in range(9)]  # 0, 5, ... 40 s → 0, 50, ... 400 m
    enabled = [_enabled(0, True), _enabled(25, False)]
    profile = profile_from_streams(enabled, motion)
    assert profile.disengage_m == (250.0,)
    # t=0..20 s engaged, t=25 s and later not.
    assert profile.sample_counts[0] == 4
    assert profile.engaged_counts[0] == 4
    assert profile.sample_counts[1] == 4
    assert profile.engaged_counts[1] == 1
    assert profile.sample_counts[2] == 1
    assert profile.engaged_counts[2] == 0
    assert profile.engaged_counts[0] / profile.sample_counts[0] == 1
    assert profile.engaged_counts[1] / profile.sample_counts[1] == 0.25

    again = [_enabled(0, True), _enabled(2, False), _enabled(3, True), _enabled(4, False)]
    every = [_motion(i, 10.0) for i in range(11)]
    two = profile_from_streams(again, every)
    assert two.disengage_m == (20.0, 40.0)


def test_disengage_while_stopped_or_before_movement_is_ignored() -> None:
    stopped = profile_from_streams(
        [_enabled(0, True), _enabled(7, False)],
        [_motion(0, 10.0), _motion(5, 0.0)],
    )
    assert stopped.disengage_m == ()

    before = profile_from_streams(
        [_enabled(0, True), _enabled(1, False)],
        [_motion(5, 10.0)],
    )
    assert before.disengage_m == ()
    assert sum(before.sample_counts) == 1
    assert sum(before.engaged_counts) == 0

    # 4 s into a 10 s hole. The gap is too long, so the distance is unknown.
    hole = profile_from_streams(
        [_enabled(0, True), _enabled(4, False)],
        [_motion(0, 10.0), _motion(10, 10.0)],
    )
    assert hole.disengage_m == ()

    # After the last sample, still moving, within 5 s.
    tail = profile_from_streams(
        [_enabled(0, True), _enabled(2, False)],
        [_motion(0, 10.0)],
    )
    assert tail.disengage_m == (20.0,)


def test_extract_profile_matches_the_streams() -> None:
    enabled = [_enabled(0, True), _enabled(5, False)]
    gear = [EnabledSample(int(i * NS), True, GEAR_SOURCE, v_ego_ms=10.0) for i in range(11)]
    blob = encode_synthetic_qlog(enabled + gear, compress=None)
    result = extract_engaged_time(blob)
    motion = [_motion(i, 10.0) for i in range(11)]
    profile = profile_from_streams(enabled, motion)
    assert result.engagement_samples == profile.sample_counts
    assert result.engagement_engaged == profile.engaged_counts
    assert result.engagement_disengage_m == profile.disengage_m
    assert result.engagement_disengage_m == (50.0,)
    assert result.parser_version == PARSER_VERSION == 4


def test_panel_appears_only_with_two_drives_of_that_type() -> None:
    drives, ends, profiles = _pair(2, 2)
    chart = _chart(drives, ends, profiles)
    assert chart is not None
    assert [panel.kind for panel in chart.panels] == [TO_WORK, HOME_DINNER]
    assert [panel.title for panel in chart.panels] == ["To work", "Home at dinner"]
    assert chart.panels[0].n == 2
    assert chart.panels[1].n == 2

    # One home drive is not enough for Home at dinner. To work still has two.
    work_only, ends_work, profiles_work = _pair(2, 1)
    work_chart = _chart(work_only, ends_work, profiles_work)
    assert work_chart is not None
    assert [panel.kind for panel in work_chart.panels] == [TO_WORK]

    dinner_only, ends_dinner, profiles_dinner = _pair(1, 2)
    dinner_chart = _chart(dinner_only, ends_dinner, profiles_dinner)
    assert dinner_chart is not None
    assert [panel.kind for panel in dinner_chart.panels] == [HOME_DINNER]

    none, ends_none, profiles_none = _pair(1, 1)
    assert _chart(none, ends_none, profiles_none) is None

    both, ends_both, _profiles = _pair(2, 2)
    assert _chart(both, ends_both, {}) is None


def test_include_rule_drops_a_short_drive() -> None:
    drives, ends, profiles = _pair(2, 2)
    short = _drive("dongle|short", 18, total_drive_time_s=60.0, git_commit="a" * 40)
    ends[short.route_name] = _ends(short.route_name, WORK, HOME)
    profiles[short.route_name] = _profile(short.route_name)
    # The short drive fails the 3-minute rule, so the two panels stay.
    kept = _chart(drives + [short], ends, profiles)
    assert kept is not None
    assert [panel.kind for panel in kept.panels] == [TO_WORK, HOME_DINNER]

    home = [drive for drive in drives if drive.route_name.startswith("dongle|home")]
    home[0] = _drive(
        home[0].route_name,
        18,
        total_drive_time_s=60.0,
        git_commit="a" * 40,
    )
    replaced = [drive for drive in drives if drive.route_name != home[0].route_name] + [home[0]]
    # One dinner drive remains. That panel drops. To work still has two.
    dropped = _chart(replaced, ends, profiles)
    assert dropped is not None
    assert [panel.kind for panel in dropped.panels] == [TO_WORK]


def test_fraction_is_the_sum_of_samples_and_empty_bins_are_gaps() -> None:
    left_s, left_e = _counts((0, 2, 1), (2, 2, 0))
    right_s, right_e = _counts((0, 2, 2), (2, 2, 0))
    drives, ends, _profiles = _pair(2, 2)
    profiles = {
        drives[0].route_name: _profile(drives[0].route_name, left_s, left_e, (3000.0,)),
        drives[1].route_name: _profile(drives[1].route_name, right_s, right_e, (1000.0,)),
        drives[2].route_name: _profile(drives[2].route_name),
        drives[3].route_name: _profile(drives[3].route_name),
    }
    chart = _chart(drives, ends, profiles)
    assert chart is not None
    work = chart.panels[0]
    assert work.n == 2
    assert work.fractions[0] == pytest.approx(0.75)
    assert work.fractions[1] is None
    assert work.fractions[2] == 0
    assert work.disengage_m == (1000.0, 3000.0)

    # Home drives with no qlog do not open a panel. To work still does.
    work_only = {drives[0].route_name: profiles[drives[0].route_name], drives[1].route_name: profiles[drives[1].route_name]}
    partial = _chart(drives, ends, work_only)
    assert partial is not None
    assert [panel.kind for panel in partial.panels] == [TO_WORK]


def test_home_split_is_20_00_local() -> None:
    early = _drive("dongle|early", 19, 59)
    late = _drive("dongle|late", 20, 0)
    evening_work = _drive("dongle|late-work", 22, 0)
    assert route_kind(early, TO_HOME, LA) == HOME_DINNER
    assert route_kind(late, TO_HOME, LA) == HOME_NIGHT
    assert route_kind(evening_work, TO_WORK, LA) == TO_WORK

    utc_evening = _drive("dongle|utc", 20, 0, tz="UTC")
    assert route_kind(utc_evening, TO_HOME, "UTC") == HOME_NIGHT
    assert route_kind(utc_evening, TO_HOME, LA) == HOME_DINNER

    # 13:00 and a later return to work share To work. One dinner drive and
    # one night drive are not enough for those panels.
    thin = [
        _drive("dongle|w0", 13, git_commit="b" * 40, git_branch="split-branch"),
        _drive("dongle|w1", 16, git_commit="b" * 40, git_branch="split-branch"),
        _drive("dongle|h6", 18, git_commit="b" * 40, git_branch="split-branch"),
        _drive("dongle|h10", 22, git_commit="b" * 40, git_branch="split-branch"),
    ]
    ends = {drive.route_name: _ends(drive.route_name, HOME, WORK) for drive in thin[:2]}
    ends.update({drive.route_name: _ends(drive.route_name, WORK, HOME) for drive in thin[2:]})
    profiles = {drive.route_name: _profile(drive.route_name) for drive in thin}
    thin_chart = _chart(thin, ends, profiles)
    assert thin_chart is not None
    assert [panel.title for panel in thin_chart.panels] == ["To work"]

    full = thin + [
        _drive("dongle|h6b", 18, 30, git_commit="b" * 40, git_branch="split-branch"),
        _drive("dongle|h10b", 22, 30, git_commit="b" * 40, git_branch="split-branch"),
    ]
    ends["dongle|h6b"] = _ends("dongle|h6b", WORK, HOME)
    ends["dongle|h10b"] = _ends("dongle|h10b", WORK, HOME)
    profiles["dongle|h6b"] = _profile("dongle|h6b")
    profiles["dongle|h10b"] = _profile("dongle|h10b")
    chart = _chart(full, ends, profiles)
    assert chart is not None
    assert [panel.kind for panel in chart.panels] == [TO_WORK, HOME_DINNER, HOME_NIGHT]
    assert [panel.title for panel in chart.panels] == [
        "To work",
        "Home at dinner",
        "Home at night",
    ]
    assert [panel.n for panel in chart.panels] == [2, 2, 2]


def test_direction_uses_zones_and_a_missing_start_hint() -> None:
    places = _places()
    work_trip = _drive("dongle|to-work", 13)
    home_trip = _drive("dongle|to-home", 18)
    assert commute_direction(
        work_trip, places=places, endpoints=_ends(work_trip.route_name, HOME, WORK)
    ) == TO_WORK
    assert commute_direction(
        home_trip, places=places, endpoints=_ends(home_trip.route_name, WORK, HOME)
    ) == TO_HOME
    assert commute_direction(work_trip, places=None, endpoints=_ends(work_trip.route_name, HOME, WORK)) is None
    assert commute_direction(
        work_trip, places=places, endpoints=_ends(work_trip.route_name, None, WORK)
    ) is None

    near_work = _north(WORK_M - 800.0)
    near = _drive("dongle|near", 13)
    assert commute_direction(
        near, places=places, endpoints=_ends(near.route_name, HOME, near_work)
    ) == TO_WORK

    hinted = _drive("dongle|hint", 13)
    assert commute_direction(
        hinted,
        places=places,
        endpoints=_ends(hinted.route_name, None, WORK),
        hint_start=HOME,
    ) == TO_WORK
    # A stored start wins. The hint must not flip work→home into home→home.
    assert commute_direction(
        home_trip,
        places=places,
        endpoints=_ends(home_trip.route_name, WORK, HOME),
        hint_start=HOME,
    ) == TO_HOME


def test_chart_is_inside_the_collapsed_commute_row() -> None:
    alpha = _branch("alpha-branch", "a" * 40, home_hours=(18, 18, 22, 22))
    beta = _branch("beta-branch", "b" * 40, home_hours=(18, 19))
    gamma = [
        _drive("dongle|g-work", 13, git_commit="c" * 40, git_branch="gamma-branch"),
        _drive("dongle|g-home", 18, git_commit="c" * 40, git_branch="gamma-branch"),
    ]
    other = _drive("dongle|other", 15, git_commit="d" * 40, git_branch="other-branch")
    drives = alpha + beta + gamma + [other]
    ends = {}
    profiles = {}
    for drive in alpha + beta + gamma:
        if "home" in drive.route_name:
            ends[drive.route_name] = _ends(drive.route_name, WORK, HOME)
        else:
            ends[drive.route_name] = _ends(drive.route_name, HOME, WORK)
        profiles[drive.route_name] = _profile(drive.route_name, ticks=(1500.0,))
    page = render_drives(
        drives,
        generated_at=WHEN,
        display_tz=LA,
        places=_places(),
        endpoints_by_route=ends,
        profiles_by_route=profiles,
    )
    alpha_slot = _slot(page, "commute", "alpha-branch")
    beta_slot = _slot(page, "commute", "beta-branch")
    gamma_slot = _slot(page, "commute", "gamma-branch")
    other_slot = _slot(page, "other", "other-branch")

    assert "Engagement along the route" in alpha_slot
    assert "Engagement along the route" in beta_slot
    assert "Engagement along the route" not in gamma_slot
    assert "Engagement along the route" not in other_slot
    assert 'class="detail"' in alpha_slot
    title_at = alpha_slot.index("Engagement along the route")
    detail_at = alpha_slot.rindex('<tr class="detail"', 0, title_at)
    detail_tag = alpha_slot[detail_at : alpha_slot.index(">", detail_at) + 1]
    assert "hidden" in detail_tag
    assert "<svg" not in page
    assert "stroke-dasharray" not in page
    assert "Compare" not in page
    assert '"title":"To work","n":2' in alpha_slot
    assert "Home at dinner" in alpha_slot
    assert "Home at night" in alpha_slot
    assert "Home at night" not in beta_slot
    assert "Home at dinner" in beta_slot
    assert "Home, about" not in page
    assert "From work" not in page
    assert "(n=" in page
    assert "renderRouteCharts" in page
    assert "The line shows the share of samples with openpilot engaged." in page
    assert "Each step is 200 m." in page
    assert f"{WORK[0]:.5f}" not in page
    assert "latitude" not in page
    assert "longitude" not in page
    assert "user-scalable" not in page
    assert "maximum-scale" not in page
    assert 'name="text-scale" content="scale"' in page
    assert 'content="width=device-width, initial-scale=1"' in page
    assert ".route-chart svg" in page and "width: 100%" in page
    assert f"Version {SITE_VERSION}" in page
    assert SITE_VERSION == "1.6.1"
    script = alpha_slot[alpha_slot.index("route-chart-data") : alpha_slot.index("</script>", alpha_slot.index("route-chart-data"))]
    assert "dongle|" not in script
    assert "0.2" in script
    assert "10" in script


def test_backfill_is_resumable_and_does_not_delete(tmp_path: Path) -> None:
    qdir = tmp_path / "qlogs"
    ready = "dongle|has-qlog"
    missing = "dongle|missing-qlog"
    kept = "dongle|already"
    empty = "dongle|no-speed"
    seed_local_qlogs(qdir, ready, speed_qlog(600.0, 6.0), maxqlog=0, dongle_id="dongle")
    seed_local_qlogs(
        qdir,
        empty,
        encode_synthetic_qlog(
            [_enabled(0, True), _enabled(1, True)],
            compress=None,
        ),
        maxqlog=0,
        dongle_id="dongle",
    )
    files_before = _files(qdir)
    with Cache(tmp_path / "c.sqlite") as cache:
        for name in (ready, missing, kept, empty):
            cache.upsert_route_meta(
                drive_row(
                    route_name=name,
                    dongle_id="dongle",
                    maxqlog=0,
                    qlog_parsed=False,
                    engaged_time_s=None,
                )
            )
            cache.save_engaged(name, 12.0, SELFDRIVE_SOURCE, 20.0, parser_version=4, qlog_miles=1.5)
        cache.save_engagement(
            kept,
            profile_version=PROFILE_VERSION,
            bin_m=int(BIN_M),
            sample_counts=(0,) * N_BINS,
            engaged_counts=(0,) * N_BINS,
            disengage_m=(),
        )
        cache.commit()
        before_drives = {
            row.route_name: (row.engaged_time_s, row.qlog_miles, row.qlog_parsed)
            for row in cache.iter_drives()
        }
        kept_row = cache.get_engagement(kept)
        stats = fill_engagement_profiles(cache, qdir, jobs=1)
        assert stats.updated == 1
        assert stats.empty == 1
        assert stats.skipped_missing == 1
        assert stats.skipped_current == 1
        assert stats.failed == 0
        filled = cache.get_engagement(ready)
        assert filled is not None
        assert filled.profile_version == PROFILE_VERSION
        assert filled.bin_m == 200
        assert len(filled.sample_counts) == len(filled.engaged_counts)
        assert sum(filled.sample_counts) > 0
        assert sum(filled.sample_counts) > 0
        assert sum(filled.engaged_counts) > 0
        assert cache.get_engagement(missing) is None
        assert cache.get_engagement(kept) == kept_row
        quiet = cache.get_engagement(empty)
        assert quiet is not None and sum(quiet.sample_counts) == 0
        after_drives = {
            row.route_name: (row.engaged_time_s, row.qlog_miles, row.qlog_parsed)
            for row in cache.iter_drives()
        }
        assert after_drives == before_drives
        assert len(after_drives) == 4
        assert _files(qdir) == files_before

        again = fill_engagement_profiles(cache, qdir, jobs=1)
        assert again.updated == 0
        assert again.empty == 0
        assert again.skipped_current == 3
        assert again.skipped_missing == 1
        assert cache.get_engagement(ready) == filled
        assert cache.get_engagement(kept) == kept_row
        assert len(list(cache.iter_drives())) == 4


def test_old_cache_gains_the_profile_table_without_dropping_drives(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    with Cache(path) as cache:
        cache.upsert_route_meta(drive_row(route_name="dongle|keep", engaged_time_s=None, qlog_parsed=False))
        cache.save_engaged("dongle|keep", 9.0, SELFDRIVE_SOURCE, 12.0, parser_version=4, qlog_miles=3.0)
        cache.commit()
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE route_engagement")
    conn.commit()
    conn.close()
    with Cache(path) as cache:
        assert SCHEMA_VERSION == "6"
        assert cache.schema_upgraded_from is None
        assert cache.get_meta("schema_version") == "6"
        row = cache.get_drive("dongle|keep")
        assert row is not None
        assert row.engaged_time_s == 9.0
        assert row.qlog_miles == 3.0
        assert cache.get_engagement("dongle|keep") is None
        cache.save_engagement(
            "dongle|keep",
            profile_version=1,
            bin_m=200,
            sample_counts=(1,) * N_BINS,
            engaged_counts=(1,) * N_BINS,
            disengage_m=(10.0,),
        )
        cache.commit()
        stored = cache.get_engagement("dongle|keep")
        assert stored is not None and stored.disengage_m == (10.0,)
        assert cache.get_drive("dongle|keep").engaged_time_s == 9.0


def _pair(n_work: int, n_home: int):
    drives = []
    ends = {}
    profiles = {}
    for index in range(n_work):
        name = f"dongle|work-{index}"
        drives.append(_drive(name, 13, index))
        ends[name] = _ends(name, HOME, WORK)
        profiles[name] = _profile(name)
    for index in range(n_home):
        name = f"dongle|home-{index}"
        drives.append(_drive(name, 18, index))
        ends[name] = _ends(name, WORK, HOME)
        profiles[name] = _profile(name)
    return drives, ends, profiles


def _branch(branch: str, commit: str, home_hours: tuple[int, ...]):
    drives = [
        _drive(f"dongle|{branch}-w0", 13, git_commit=commit, git_branch=branch),
        _drive(f"dongle|{branch}-w1", 13, 20, git_commit=commit, git_branch=branch),
    ]
    for index, hour in enumerate(home_hours):
        drives.append(
            _drive(
                f"dongle|{branch}-home-{index}",
                hour,
                index,
                git_commit=commit,
                git_branch=branch,
            )
        )
    return drives


def _slot(page: str, side: str, branch: str) -> str:
    import re

    chunks = re.findall(
        rf'<div class="slot {side}(?: empty)?">(.*?)</div>',
        page,
        flags=re.S,
    )
    found = [chunk for chunk in chunks if branch in chunk]
    assert len(found) == 1
    return found[0]


def _files(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}
