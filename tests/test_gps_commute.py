"""GPS commute detection, junk-drive drops, and the private places file.

Coordinates in this file are synthetic. Nothing here is a real place.
"""

from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from helpers import drive_row
from op_usage import SITE_VERSION
from op_usage.aggregate import aggregate_commits, qualifies
from op_usage.cache import SCHEMA_VERSION, Cache, RouteEndpoints
from op_usage.cli import main
from op_usage.commute import (
    build_commute_report,
    format_commute_report,
    is_commute_drive,
)
from op_usage.config import Settings, default_places_path, load_settings
from op_usage.gps import (
    ENDPOINT_READER_VERSION,
    encode_gps_segment,
    fill_gps_cache,
    fixes_in_segment,
    read_route_endpoints,
)
from op_usage.pipeline import generate_from_cache
from op_usage.places import (
    EARTH_RADIUS_M,
    HOME_RADIUS_M,
    WORK_RADIUS_M,
    Place,
    Places,
    distance_m,
    is_commute_endpoints,
    load_places,
    within,
    write_places_file,
)
from op_usage.qlog import EnabledSample, SELFDRIVE_SOURCE, encode_synthetic_qlog, load_event_module
from op_usage.qlog_store import segment_path, split_route_name, write_qlog_atomic

HOME = (10.0, 20.0)
LAT = 12.345678
LON = -98.765432
COUNT_LINE = re.compile(
    r"(?:since|until)=\d{4}-\d{2}-\d{2}"
    r"|(?:drives|commute_old|commute_new|dropped_under_3_min|dropped_under_1_mile"
    r"|dropped_never_engaged|dropped|no_gps"
    r"|cascade_unchanged|cascade_new_no_fix|cascade_new_one_end_missing"
    r"|cascade_new_near_miss|cascade_rejected"
    r"|hint_no_start|hint_eligible|hint_gap_30m|hint_gap_2h|hint_gap_6h|hint_gap_12h"
    r"|hint_gap_any|hint_in_zone|hint_only|hint_zone)=\d+"
    r"|\d{4}-\d{2}-\d{2} \d{2}:\d{2} \d+\.\d (?:no_fix|one_end_missing|near_miss|hint_[a-z_]+)"
)


def _north(lat: float, lon: float, meters: float) -> tuple[float, float]:
    dlat = (meters / EARTH_RADIUS_M) * (180.0 / math.pi)
    return lat + dlat, lon


def _places(home_radius: float = HOME_RADIUS_M, work_radius: float = WORK_RADIUS_M) -> Places:
    work = _north(*HOME, 6_000)
    return Places(
        home=Place(HOME[0], HOME[1], home_radius),
        work=Place(work[0], work[1], work_radius),
    )


def _settings(tmp_path: Path, *, places: Path | None, routes: Path | None) -> Settings:
    return Settings(
        comma_jwt=None,
        dongle_id=None,
        api_base="https://example.invalid",
        cache_path=tmp_path / "c.sqlite",
        qlog_dir=tmp_path / "qlogs",
        site_dir=tmp_path / "site",
        display_tz="UTC",
        backfill_start="2026-09-01",
        openpilot_path=None,
        cereal_path=None,
        chunk_days=30,
        recheck_hours=24,
        files_min_interval_s=13,
        request_timeout_s=60,
        commute_routes_path=routes,
        places_path=places,
    )


def _write_seg(qlog_dir: Path, route_name: str, segment: int, blob: bytes) -> None:
    dongle, route_id = split_route_name(route_name, "")
    write_qlog_atomic(segment_path(qlog_dir, dongle, route_id, segment), blob)


def _slots(page: str, side: str) -> str:
    chunks = re.findall(
        rf'<div class="slot {side}(?: empty)?">(.*?)</div>',
        page,
        flags=re.S,
    )
    return "\n".join(chunks)


def _ms(year: int, month: int, day: int) -> int:
    return int(datetime(year, month, day, 12, tzinfo=timezone.utc).timestamp() * 1000)


def test_zone_matches_both_directions_and_radius_edges() -> None:
    places = _places()
    work = (places.work.latitude, places.work.longitude)
    on_home = _north(*HOME, 150)
    on_work = _north(*work, 500)
    assert distance_m(*HOME, *on_home) == pytest_approx(150)
    assert distance_m(*work, *on_work) == pytest_approx(500)
    assert within(*on_home, places.home)
    assert within(*on_work, places.work)
    assert is_commute_endpoints(*on_home, *on_work, places)
    assert is_commute_endpoints(*on_work, *on_home, places)
    assert is_commute_endpoints(*HOME, *work, places)
    assert is_commute_endpoints(*work, *HOME, places)

    outside_home = _north(*HOME, 150.05)
    outside_work = _north(*work, 500.05)
    assert not within(*outside_home, places.home)
    assert not within(*outside_work, places.work)
    assert not is_commute_endpoints(*outside_home, *work, places)
    assert not is_commute_endpoints(*HOME, *outside_work, places)

    # 400 m is inside a 500 m radius and outside the 150 m home radius.
    too_far_for_home = _north(*HOME, 400)
    assert not within(*too_far_for_home, places.home)
    assert distance_m(*HOME, *too_far_for_home) < 500
    assert not is_commute_endpoints(*too_far_for_home, *work, places)
    assert not is_commute_endpoints(*work, *too_far_for_home, places)

    assert not is_commute_endpoints(*HOME, *HOME, places)
    assert not is_commute_endpoints(*work, *work, places)


def test_file_radius_replaces_the_default(tmp_path: Path) -> None:
    path = tmp_path / "places.json"
    path.write_text(
        '{"home":{"latitude":10.0,"longitude":20.0,"radius_m":10},'
        '"work":{"lat":10.05,"lon":20.0,"radius_m":10}}\n',
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    loaded = load_places(path)
    assert loaded.reason == "ok"
    assert loaded.places is not None
    places = loaded.places
    assert is_commute_endpoints(10.0, 20.0, 10.05, 20.0, places)
    assert is_commute_endpoints(*_north(10.0, 20.0, 10), 10.05, 20.0, places)
    assert not is_commute_endpoints(*_north(10.0, 20.0, 10.05), 10.05, 20.0, places)


def test_omitted_radius_uses_150_and_500(tmp_path: Path) -> None:
    path = tmp_path / "places.json"
    path.write_text(
        '{"home":{"latitude":0.0,"longitude":0.0},'
        '"work":{"latitude":0.0,"longitude":0.0}}\n',
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    loaded = load_places(path)
    assert loaded.places is not None
    assert loaded.places.home.radius_m == 150
    assert loaded.places.work.radius_m == 500
    assert loaded.places.home.latitude == 0.0
    assert loaded.places.work.longitude == 0.0


def test_toml_places_file(tmp_path: Path) -> None:
    path = tmp_path / "places.toml"
    path.write_text(
        "[home]\nlatitude = 0.0\nlongitude = 0.0\n\n"
        "[work]\nlatitude = 0.0\nlongitude = 0.0\nradius_m = 500\n",
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    loaded = load_places(path)
    assert loaded.reason == "ok"
    assert loaded.places is not None
    assert loaded.places.home.radius_m == HOME_RADIUS_M
    assert loaded.places.work.radius_m == WORK_RADIUS_M


def test_write_places_file_is_owner_only(tmp_path: Path) -> None:
    path = tmp_path / "places.json"
    places = Places(
        home=Place(0.0, 0.0, 150),
        work=Place(0.0, 0.0, 500),
    )
    old = os.umask(0o022)
    try:
        write_places_file(path, places)
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = load_places(path)
    assert loaded.reason == "ok"
    assert loaded.places == places


def test_missing_and_insecure_and_invalid_places(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    missing = load_places(tmp_path / "absent.json")
    assert missing.reason == "missing"
    assert missing.places is None
    assert "places file missing" in caplog.text

    caplog.clear()
    insecure = tmp_path / "places.json"
    insecure.write_text(
        '{"home":{"latitude":12.345678,"longitude":-98.765432},'
        '"work":{"latitude":12.4,"longitude":-98.7}}\n',
        encoding="utf-8",
    )
    os.chmod(insecure, 0o640)
    refused = load_places(insecure)
    assert refused.reason == "insecure"
    assert refused.places is None
    assert "refusing" in caplog.text
    assert "12.345678" not in caplog.text
    assert "-98.765432" not in caplog.text

    caplog.clear()
    bad = tmp_path / "bad.json"
    bad.write_text('{"home":{"latitude":12.345678,"longitude":1,"radius_m":-5}}\n', encoding="utf-8")
    os.chmod(bad, 0o600)
    invalid = load_places(bad)
    assert invalid.reason == "invalid"
    assert invalid.places is None
    assert "could not be read" in caplog.text
    logged = caplog.text.replace(str(tmp_path), "")
    assert "12.345678" not in logged
    assert "-5" not in logged


def test_drop_rules_remove_drives_from_totals() -> None:
    assert qualifies(drive_row(total_drive_time_s=180, length_miles=1.0, engaged_time_s=0.1))
    assert not qualifies(drive_row(total_drive_time_s=179.999, length_miles=10, engaged_time_s=10))
    assert not qualifies(drive_row(total_drive_time_s=180, length_miles=0.999, engaged_time_s=10))
    assert not qualifies(drive_row(total_drive_time_s=600, length_miles=5, engaged_time_s=0))
    assert not qualifies(drive_row(total_drive_time_s=600, length_miles=5, engaged_time_s=None))

    short = drive_row(route_name="short", total_drive_time_s=100, length_miles=10, engaged_time_s=50)
    tiny = drive_row(route_name="tiny", total_drive_time_s=600, length_miles=0.2, engaged_time_s=50)
    idle = drive_row(route_name="idle", total_drive_time_s=600, length_miles=10, engaged_time_s=0)
    kept = [
        drive_row(route_name=f"ok{i}", git_commit="okcommit", total_drive_time_s=600)
        for i in range(3)
    ]
    rows = aggregate_commits([short, tiny, idle, *kept])
    assert len(rows) == 1
    assert rows[0].drive_count == 3
    assert rows[0].total_miles == 30
    assert "short" not in {d.route_name for d in rows[0].drives}


def test_no_gps_falls_back_to_the_route_list() -> None:
    places = _places()
    ids = {"listed-id"}
    listed = drive_row(route_name="dongle|listed-id")
    other = drive_row(route_name="dongle|other-id")
    assert is_commute_drive(listed, places=places, endpoints=None, route_ids=ids)
    assert not is_commute_drive(other, places=places, endpoints=None, route_ids=ids)
    empty = RouteEndpoints("dongle|listed-id", None, None, None, None)
    assert not empty.usable
    assert is_commute_drive(listed, places=places, endpoints=empty, route_ids=ids)

    far = RouteEndpoints("dongle|listed-id", 0.0, 0.0, 1.0, 1.0)
    assert far.usable
    assert not is_commute_drive(listed, places=places, endpoints=far, route_ids=ids)

    work = _places().work
    gps = RouteEndpoints("dongle|other-id", HOME[0], HOME[1], work.latitude, work.longitude)
    assert is_commute_drive(other, places=places, endpoints=gps, route_ids=ids)
    reverse = RouteEndpoints("dongle|other-id", work.latitude, work.longitude, HOME[0], HOME[1])
    assert is_commute_drive(other, places=places, endpoints=reverse, route_ids=set())

    # No places file: the list wins even when a fix is cached.
    assert is_commute_drive(listed, places=None, endpoints=far, route_ids=ids)
    assert not is_commute_drive(other, places=None, endpoints=gps, route_ids=ids)


def test_segment_uses_first_fix_and_last_fix_only(tmp_path: Path) -> None:
    qdir = tmp_path / "qlogs"
    route = "dongle|route-a"
    _write_seg(
        qdir,
        route,
        0,
        encode_gps_segment(
            [
                (0.0, 0.0, 0, False),
                (4.0, 5.0, 1, True),
                (4.2, 5.2, 1, True),
            ]
        ),
    )
    _write_seg(qdir, route, 1, encode_gps_segment([(7.5, 8.5, 1, True)]))
    _write_seg(
        qdir,
        route,
        2,
        encode_gps_segment(
            [
                (1.0, 1.0, 1, True),
                (2.0, 3.0, 1, False),
            ]
        ),
    )
    drive = drive_row(route_name=route, dongle_id="dongle", maxqlog=2)
    read = read_route_endpoints(qdir, drive, load_event_module())
    assert read is not None and read.usable
    assert read.start_lat == pytest_approx(4.0)
    assert read.start_lon == pytest_approx(5.0)
    assert read.end_lat == pytest_approx(2.0)
    assert read.end_lon == pytest_approx(3.0)

    only = tmp_path / "one"
    one = "dongle|only"
    _write_seg(
        only,
        one,
        0,
        encode_gps_segment([(1.5, 2.5, 0, True), (3.5, 4.5, 1, True)]),
    )
    single = read_route_endpoints(
        only,
        drive_row(route_name=one, dongle_id="dongle", maxqlog=0),
        load_event_module(),
    )
    assert single is not None
    assert single.start_lat == pytest_approx(1.5)
    assert single.end_lon == pytest_approx(4.5)

    junk = encode_gps_segment([(91.0, 0.0, 1, True), (1.0, 1.0, 0, False)])
    assert fixes_in_segment(junk, load_event_module()) == (None, None)


def _nofix() -> bytes:
    return encode_gps_segment([(0.0, 0.0, 0, False)])


def _fix_at(lat: float, lon: float, *, has_fix: bool = True, flags: int = 1) -> bytes:
    return encode_gps_segment([(lat, lon, flags, has_fix)])


def test_cold_start_uses_segment_1_or_2_and_stops(tmp_path: Path) -> None:
    event_mod = load_event_module()
    qdir = tmp_path / "seg1"
    route = "dongle|cold1"
    _write_seg(qdir, route, 0, _nofix())
    _write_seg(qdir, route, 1, _fix_at(4.1, 5.1))
    _write_seg(qdir, route, 2, b"not-a-qlog")
    _write_seg(qdir, route, 3, encode_gps_segment([(8.0, 8.0, 1, True), (8.5, 8.5, 1, True)]))
    read = read_route_endpoints(
        qdir, drive_row(route_name=route, dongle_id="dongle", maxqlog=3), event_mod
    )
    assert read is not None and read.usable
    assert read.start_lat == pytest_approx(4.1)
    assert read.start_lon == pytest_approx(5.1)
    assert read.end_lat == pytest_approx(8.5)
    assert read.end_lon == pytest_approx(8.5)

    qdir = tmp_path / "seg2"
    route = "dongle|cold2"
    _write_seg(qdir, route, 0, _nofix())
    _write_seg(qdir, route, 1, _nofix())
    _write_seg(qdir, route, 2, _fix_at(4.2, 5.2, flags=0, has_fix=True))
    _write_seg(qdir, route, 3, b"not-a-qlog")
    _write_seg(qdir, route, 4, _fix_at(6.2, 7.2))
    read = read_route_endpoints(
        qdir, drive_row(route_name=route, dongle_id="dongle", maxqlog=4), event_mod
    )
    assert read is not None and read.usable
    assert read.start_lat == pytest_approx(4.2)
    assert read.end_lon == pytest_approx(7.2)


def test_no_fix_in_the_first_three_segments(tmp_path: Path) -> None:
    qdir = tmp_path / "qlogs"
    route = "dongle|late"
    for segment in range(7):
        _write_seg(qdir, route, segment, _nofix())
    # Segment 3 is outside the start window and outside the end window.
    _write_seg(qdir, route, 3, _fix_at(4.3, 5.3))
    _write_seg(qdir, route, 6, _fix_at(6.3, 7.3))
    read = read_route_endpoints(
        qdir, drive_row(route_name=route, dongle_id="dongle", maxqlog=6), load_event_module()
    )
    assert read is not None
    assert read.start_lat is None
    assert read.start_lon is None
    assert read.end_lat == pytest_approx(6.3)
    assert not read.usable


def test_end_fix_comes_from_the_last_three_segments(tmp_path: Path) -> None:
    event_mod = load_event_module()

    def route_with(last_fixes: dict[int, bytes], name: str) -> object:
        qdir = tmp_path / name
        route = f"dongle|{name}"
        for segment in range(7):
            blob = last_fixes.get(segment, _nofix())
            _write_seg(qdir, route, segment, blob)
        _write_seg(qdir, route, 0, _fix_at(1.0, 1.0))
        return read_route_endpoints(
            qdir, drive_row(route_name=route, dongle_id="dongle", maxqlog=6), event_mod
        )

    from_last = route_with({6: encode_gps_segment([(2.0, 2.0, 1, True), (2.6, 2.6, 1, True)])}, "from-last")
    assert from_last is not None
    assert from_last.end_lat == pytest_approx(2.6)

    from_prev = route_with({5: _fix_at(3.5, 3.5), 6: _nofix()}, "from-prev")
    assert from_prev is not None
    assert from_prev.end_lat == pytest_approx(3.5)

    from_two_back = route_with({4: _fix_at(4.4, 4.4), 3: _fix_at(9.9, 9.9)}, "from-two-back")
    assert from_two_back is not None
    assert from_two_back.end_lat == pytest_approx(4.4)
    assert from_two_back.end_lat != pytest_approx(9.9)

    outside = route_with({3: _fix_at(9.9, 9.9)}, "outside")
    assert outside is not None
    assert outside.start_lat == pytest_approx(1.0)
    assert outside.end_lat is None
    assert not outside.usable


def test_routes_that_already_have_both_ends_stay_put(tmp_path: Path, monkeypatch) -> None:
    qdir = tmp_path / "qlogs"
    kept = "dongle|kept"
    fresh = "dongle|fresh"
    _write_seg(qdir, kept, 0, _fix_at(8.0, 8.0))
    _write_seg(qdir, kept, 1, _fix_at(8.5, 8.5))
    _write_seg(qdir, fresh, 0, _nofix())
    _write_seg(qdir, fresh, 1, _fix_at(4.0, 5.0))
    calls: list[str] = []
    real = read_route_endpoints

    def wrapped(qlog_dir, drive, event_mod):
        calls.append(drive.route_name)
        return real(qlog_dir, drive, event_mod)

    monkeypatch.setattr("op_usage.gps.read_route_endpoints", wrapped)
    with Cache(tmp_path / "c.sqlite") as cache:
        cache.upsert_route_meta(drive_row(route_name=kept, dongle_id="dongle", maxqlog=1, length_miles=3))
        cache.upsert_route_meta(drive_row(route_name=fresh, dongle_id="dongle", maxqlog=1, length_miles=4))
        cache.save_route_endpoints(kept, start_lat=1.5, start_lon=2.5, end_lat=3.5, end_lon=4.5)
        cache.save_route_endpoints(fresh, start_lat=None, start_lon=None, end_lat=None, end_lon=None)
        cache.commit()
        nightly = fill_gps_cache(cache, qdir)
        assert nightly.skipped_cached == 2
        assert calls == []
        assert cache.get_drive(kept) is not None
        assert cache.get_drive(kept).length_miles == 3
        kept_row = cache.get_route_endpoints(kept)
        assert kept_row is not None
        assert kept_row.start_lat == pytest_approx(1.5)
        assert kept_row.end_lon == pytest_approx(4.5)
        assert kept_row.reader_version is None

        refreshed = fill_gps_cache(cache, qdir, refresh_stale=True)
        assert refreshed.with_gps == 1
        assert refreshed.skipped_cached == 1
        assert calls == [fresh]
        updated = cache.get_route_endpoints(fresh)
        assert updated is not None and updated.usable
        assert updated.start_lat == pytest_approx(4.0)
        assert updated.end_lon == pytest_approx(5.0)
        assert updated.reader_version == ENDPOINT_READER_VERSION
        kept_row = cache.get_route_endpoints(kept)
        assert kept_row is not None
        assert kept_row.start_lat == pytest_approx(1.5)
        assert kept_row.end_lon == pytest_approx(4.5)
        assert cache.get_drive(fresh).length_miles == 4
        names = {row.route_name for row in cache.iter_drives()}
        assert names == {kept, fresh}

        calls.clear()
        again = fill_gps_cache(cache, qdir, refresh_stale=True)
        assert again.skipped_cached == 2
        assert again.with_gps == 0
        assert calls == []
        assert cache.get_route_endpoints(fresh).start_lat == pytest_approx(4.0)


def test_old_endpoint_row_survives_the_reader_column(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE route_endpoints (
          route_name TEXT PRIMARY KEY,
          has_gps INTEGER NOT NULL,
          start_lat REAL,
          start_lon REAL,
          end_lat REAL,
          end_lon REAL,
          updated_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "INSERT INTO route_endpoints VALUES ('dongle|keep', 1, 1.25, 2.25, 3.25, 4.25, 't')"
    )
    conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (SCHEMA_VERSION,))
    conn.commit()
    conn.close()
    with Cache(path) as cache:
        assert cache.schema_upgraded_from is None
        row = cache.get_route_endpoints("dongle|keep")
        assert row is not None and row.usable
        assert row.start_lat == pytest_approx(1.25)
        assert row.end_lon == pytest_approx(4.25)
        assert row.reader_version is None


def test_cache_reuse_does_not_reread_qlogs(tmp_path: Path, monkeypatch) -> None:
    qdir = tmp_path / "qlogs"
    gps_route = "dongle|has-gps"
    none_route = "dongle|no-gps"
    _write_seg(qdir, gps_route, 0, encode_gps_segment([(4.0, 5.0, 1, True), (6.0, 7.0, 1, True)]))
    _write_seg(
        qdir,
        none_route,
        0,
        encode_synthetic_qlog([EnabledSample(0, True, SELFDRIVE_SOURCE)], compress="bz2"),
    )
    calls: list[str] = []
    real = read_route_endpoints

    def wrapped(qlog_dir, drive, event_mod):
        calls.append(drive.route_name)
        return real(qlog_dir, drive, event_mod)

    monkeypatch.setattr("op_usage.gps.read_route_endpoints", wrapped)
    with Cache(tmp_path / "c.sqlite") as cache:
        cache.upsert_route_meta(drive_row(route_name=gps_route, dongle_id="dongle", maxqlog=0))
        cache.upsert_route_meta(drive_row(route_name=none_route, dongle_id="dongle", maxqlog=0))
        cache.commit()
        first = fill_gps_cache(cache, qdir)
        assert first.with_gps == 1
        assert first.no_gps == 1
        assert set(calls) == {gps_route, none_route}
        assert len(calls) == 2
        saved = cache.get_route_endpoints(gps_route)
        assert saved is not None and saved.usable
        assert saved.start_lat == pytest_approx(4.0)
        assert saved.end_lon == pytest_approx(7.0)
        assert cache.get_route_endpoints(none_route) is not None
        assert not cache.get_route_endpoints(none_route).usable  # type: ignore[union-attr]
        second = fill_gps_cache(cache, qdir)
        assert second.skipped_cached == 2
        assert second.with_gps == 0
        assert len(calls) == 2


def test_fill_only_parses_named_routes(tmp_path: Path, monkeypatch) -> None:
    qdir = tmp_path / "qlogs"
    keep = "dongle|keep"
    skip = "dongle|skip"
    blob = encode_gps_segment([(4.0, 5.0, 1, True)])
    _write_seg(qdir, keep, 0, blob)
    _write_seg(qdir, skip, 0, blob)
    calls: list[str] = []
    real = read_route_endpoints

    def wrapped(qlog_dir, drive, event_mod):
        calls.append(drive.route_name)
        return real(qlog_dir, drive, event_mod)

    monkeypatch.setattr("op_usage.gps.read_route_endpoints", wrapped)
    with Cache(tmp_path / "c.sqlite") as cache:
        for name in (keep, skip):
            cache.upsert_route_meta(drive_row(route_name=name, dongle_id="dongle", maxqlog=0))
        cache.commit()
        stats = fill_gps_cache(cache, qdir, route_names={keep})
        assert stats.with_gps == 1
        assert calls == [keep]
        assert cache.get_route_endpoints(skip) is None


def test_incomplete_qlogs_are_not_cached(tmp_path: Path) -> None:
    qdir = tmp_path / "qlogs"
    route = "dongle|partial"
    _write_seg(qdir, route, 0, encode_gps_segment([(4.0, 5.0, 1, True)]))
    with Cache(tmp_path / "c.sqlite") as cache:
        cache.upsert_route_meta(drive_row(route_name=route, dongle_id="dongle", maxqlog=2))
        cache.commit()
        stats = fill_gps_cache(cache, qdir)
        assert stats.skipped_incomplete == 1
        assert stats.with_gps == 0
        assert cache.get_route_endpoints(route) is None


def test_missing_places_file_keeps_the_route_list(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    routes = tmp_path / "routes.txt"
    routes.write_text("listed-1\nlisted-2\nlisted-3\n", encoding="utf-8")
    drives = [
        drive_row(
            route_name=f"dongle|listed-{i}",
            git_commit="abc",
            git_branch="listed-branch",
            start_time_utc_ms=1_000 + i,
        )
        for i in range(1, 4)
    ]
    settings = _settings(tmp_path, places=tmp_path / "missing.json", routes=routes)
    with Cache(settings.cache_path) as cache:
        for drive in drives:
            cache.upsert_route_meta(drive)
            cache.save_route_endpoints(
                drive.route_name,
                start_lat=0.0,
                start_lon=0.0,
                end_lat=1.0,
                end_lon=1.0,
            )
        cache.commit()
        path = generate_from_cache(settings, cache)
    html = path.read_text(encoding="utf-8")
    assert "places file missing" in caplog.text
    assert "listed-branch" in _slots(html, "commute")
    assert "listed-branch" not in _slots(html, "other")


def test_insecure_places_file_is_not_used_for_the_page(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    places = Places(home=Place(LAT, LON, 150), work=Place(*_north(LAT, LON, 6_000), 500))
    path = tmp_path / "places.json"
    write_places_file(path, places)
    os.chmod(path, 0o644)
    routes = tmp_path / "routes.txt"
    routes.write_text("\n", encoding="utf-8")
    drives = _gps_group(places)
    settings = _settings(tmp_path, places=path, routes=routes)
    with Cache(settings.cache_path) as cache:
        _store_gps_group(cache, drives, places)
        html_path = generate_from_cache(settings, cache)
    html = html_path.read_text(encoding="utf-8")
    assert "refusing" in caplog.text
    assert "gps-branch" not in _slots(html, "commute")
    assert "gps-branch" in _slots(html, "other")
    _assert_no_coordinates(html, caplog.text, path)


def test_secure_places_split_the_page_without_coordinates(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    places = Places(home=Place(LAT, LON, 150), work=Place(*_north(LAT, LON, 6_000), 500))
    path = tmp_path / "places.json"
    write_places_file(path, places)
    routes = tmp_path / "routes.txt"
    routes.write_text("\n", encoding="utf-8")
    drives = _gps_group(places)
    settings = _settings(tmp_path, places=path, routes=routes)
    with Cache(settings.cache_path) as cache:
        _store_gps_group(cache, drives, places)
        html_path = generate_from_cache(settings, cache)
    html = html_path.read_text(encoding="utf-8")
    assert "gps-branch" in _slots(html, "commute")
    assert "gps-branch" not in _slots(html, "other")
    assert f"Version {SITE_VERSION}" in html
    _assert_no_coordinates(html, caplog.text, path)


def test_commute_report_prints_counts_only(tmp_path: Path, caplog, capsys, monkeypatch) -> None:
    caplog.set_level(logging.DEBUG)
    places = Places(home=Place(LAT, LON, 150), work=Place(*_north(LAT, LON, 6_000), 500))
    places_path = tmp_path / "places.json"
    write_places_file(places_path, places)
    routes = tmp_path / "routes.txt"
    routes.write_text("old-and-new\nlist-only\nshort-list\n", encoding="utf-8")
    db = tmp_path / "c.sqlite"
    _seed_report_cache(db, places)
    monkeypatch.setattr("op_usage.config.load_credential_files", lambda: [])
    monkeypatch.setenv("DISPLAY_TZ", "UTC")
    monkeypatch.setenv("OP_USAGE_PLACES", str(places_path))
    monkeypatch.setenv("OP_USAGE_COMMUTE_ROUTES", str(routes))
    before = _table_snapshot(db)
    rc = main(
        [
            "commute-report",
            "--cache",
            str(db),
            "--since",
            "2024-01-01",
            "--until",
            "2024-01-31",
        ]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert out == (
        "since=2024-01-01\n"
        "until=2024-01-31\n"
        "drives=7\n"
        "commute_old=3\n"
        "commute_new=3\n"
        "dropped_under_3_min=2\n"
        "dropped_under_1_mile=2\n"
        "dropped_never_engaged=2\n"
        "dropped=4\n"
        "no_gps=5\n"
        "cascade_unchanged=7\n"
        "cascade_new_no_fix=0\n"
        "cascade_new_one_end_missing=0\n"
        "cascade_new_near_miss=0\n"
        "cascade_rejected=0\n"
        "hint_no_start=1\n"
        "hint_eligible=0\n"
        "hint_gap_30m=0\n"
        "hint_gap_2h=0\n"
        "hint_gap_6h=0\n"
        "hint_gap_12h=0\n"
        "hint_gap_any=0\n"
        "hint_in_zone=0\n"
        "hint_only=0\n"
        "hint_zone=0\n"
    )
    for line in out.splitlines():
        assert COUNT_LINE.fullmatch(line)
    _assert_no_coordinates(out, caplog.text, places_path)

    caplog.clear()
    os.chmod(places_path, 0o644)
    rc = main(["commute-report", "--cache", str(db), "--since", "2024-01-01", "--until", "2024-01-31"])
    assert rc == 0
    refused = capsys.readouterr().out
    assert "commute_new=2\n" in refused
    assert "hint_no_start=1\n" in refused
    assert "refusing" in caplog.text
    _assert_no_coordinates(refused, caplog.text, places_path)
    assert _table_snapshot(db) == before


def test_backfill_gps_command_caches_once(tmp_path: Path, caplog, capsys, monkeypatch) -> None:
    caplog.set_level(logging.DEBUG)
    qdir = tmp_path / "qlogs"
    route = "dongle|once"
    _write_seg(qdir, route, 0, encode_gps_segment([(LAT, LON, 1, True), (LAT + 0.01, LON, 1, True)]))
    db = tmp_path / "c.sqlite"
    with Cache(db) as cache:
        cache.upsert_route_meta(drive_row(route_name=route, dongle_id="dongle", maxqlog=0))
        cache.commit()
    monkeypatch.setattr("op_usage.config.load_credential_files", lambda: [])
    assert main(["backfill-gps", "--cache", str(db), "--qlog-dir", str(qdir)]) == 0
    first = capsys.readouterr().out
    assert "with_gps=1" in first
    assert "12.345678" not in first
    assert "12.345678" not in caplog.text

    def boom(*_args, **_kwargs):
        raise AssertionError("qlog reread")

    monkeypatch.setattr("op_usage.gps.read_route_endpoints", boom)
    assert main(["backfill-gps", "--cache", str(db), "--qlog-dir", str(qdir)]) == 0
    second = capsys.readouterr().out
    assert "skipped_cached=1" in second
    assert "with_gps=0" in second
    with Cache(db) as cache:
        saved = cache.get_route_endpoints(route)
    assert saved is not None and saved.start_lat == pytest_approx(LAT)


def test_backfill_gps_command_refreshes_an_old_incomplete_row(tmp_path: Path, capsys, monkeypatch) -> None:
    qdir = tmp_path / "qlogs"
    route = "dongle|old-gap"
    _write_seg(qdir, route, 0, _nofix())
    _write_seg(qdir, route, 1, _fix_at(LAT, LON))
    _write_seg(qdir, route, 2, _fix_at(LAT + 0.02, LON))
    db = tmp_path / "c.sqlite"
    with Cache(db) as cache:
        cache.upsert_route_meta(
            drive_row(route_name=route, dongle_id="dongle", maxqlog=2, length_miles=5)
        )
        cache.save_route_endpoints(route, start_lat=None, start_lon=None, end_lat=None, end_lon=None)
        cache.commit()
    monkeypatch.setattr("op_usage.config.load_credential_files", lambda: [])
    assert main(["backfill-gps", "--cache", str(db), "--qlog-dir", str(qdir)]) == 0
    first = capsys.readouterr().out
    assert "with_gps=1" in first
    assert "12.345678" not in first
    with Cache(db) as cache:
        saved = cache.get_route_endpoints(route)
        assert saved is not None and saved.usable
        assert saved.start_lat == pytest_approx(LAT)
        assert saved.end_lat == pytest_approx(LAT + 0.02)
        assert saved.reader_version == ENDPOINT_READER_VERSION
        assert cache.get_drive(route) is not None
        assert cache.get_drive(route).length_miles == 5
    assert main(["backfill-gps", "--cache", str(db), "--qlog-dir", str(qdir)]) == 0
    second = capsys.readouterr().out
    assert "skipped_cached=1" in second
    assert "with_gps=0" in second


def test_places_path_from_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("op_usage.config.load_credential_files", lambda: [])
    monkeypatch.delenv("OP_USAGE_PLACES", raising=False)
    assert load_settings().places_path == default_places_path()
    custom = tmp_path / "mine.json"
    monkeypatch.setenv("OP_USAGE_PLACES", str(custom))
    assert load_settings().places_path == custom.resolve()
    monkeypatch.setenv("OP_USAGE_PLACES", "   ")
    assert load_settings().places_path == default_places_path()


def test_report_object_matches_the_printed_counts() -> None:
    places = _places()
    listed = drive_row(route_name="dongle|listed-id", start_time_utc_ms=_ms(2024, 1, 2))
    report = build_commute_report(
        [listed],
        places=places,
        endpoints_by_route={},
        route_ids={"listed-id"},
        since=datetime(2024, 1, 1).date(),
        until=datetime(2024, 1, 31).date(),
        display_tz="UTC",
    )
    text = format_commute_report(
        report,
        since=datetime(2024, 1, 1).date(),
        until=datetime(2024, 1, 31).date(),
    )
    assert "commute_old=1\n" in text
    assert "commute_new=1\n" in text
    assert "no_gps=1\n" in text
    assert "10.0" not in text


def _gps_group(places: Places) -> list:
    rows = []
    for i in range(3):
        rows.append(
            drive_row(
                route_name=f"dongle|gps-{i}",
                git_commit="abcabc",
                git_branch="gps-branch",
                start_time_utc_ms=5_000 + i,
            )
        )
    return rows


def _store_gps_group(cache: Cache, drives: list, places: Places) -> None:
    for drive in drives:
        cache.upsert_route_meta(drive)
        cache.save_route_endpoints(
            drive.route_name,
            start_lat=places.home.latitude,
            start_lon=places.home.longitude,
            end_lat=places.work.latitude,
            end_lon=places.work.longitude,
        )
    cache.commit()


def _seed_report_cache(db: Path, places: Places) -> None:
    work = places.work
    rows = [
        ("dongle|old-and-new", _ms(2024, 1, 15), dict(length_miles=10, total_drive_time_s=3600, engaged_time_s=100), True),
        ("dongle|list-only", _ms(2024, 1, 16), dict(length_miles=10, total_drive_time_s=3600, engaged_time_s=100), False),
        ("dongle|gps-only", _ms(2024, 1, 17), dict(length_miles=10, total_drive_time_s=3600, engaged_time_s=100), True),
        ("dongle|short-list", _ms(2024, 1, 18), dict(length_miles=5, total_drive_time_s=100, engaged_time_s=10), False),
        ("dongle|short-miles", _ms(2024, 1, 19), dict(length_miles=0.5, total_drive_time_s=600, engaged_time_s=10), False),
        ("dongle|never", _ms(2024, 1, 20), dict(length_miles=5, total_drive_time_s=600, engaged_time_s=0), False),
        ("dongle|all-bad", _ms(2024, 1, 21), dict(length_miles=0.2, total_drive_time_s=10, engaged_time_s=0), False),
        ("dongle|february", _ms(2024, 2, 1), dict(length_miles=10, total_drive_time_s=3600, engaged_time_s=100), True),
    ]
    with Cache(db) as cache:
        for name, start, extra, with_gps in rows:
            cache.upsert_route_meta(
                drive_row(route_name=name, dongle_id="dongle", start_time_utc_ms=start, **extra)
            )
            if not with_gps:
                continue
            if name == "dongle|gps-only" or name == "dongle|february":
                cache.save_route_endpoints(
                    name,
                    start_lat=work.latitude,
                    start_lon=work.longitude,
                    end_lat=places.home.latitude,
                    end_lon=places.home.longitude,
                )
            else:
                cache.save_route_endpoints(
                    name,
                    start_lat=places.home.latitude,
                    start_lon=places.home.longitude,
                    end_lat=work.latitude,
                    end_lon=work.longitude,
                )
        cache.save_route_endpoints("dongle|list-only", start_lat=None, start_lon=None, end_lat=None, end_lon=None)
        cache.commit()


def _table_snapshot(db: Path) -> tuple[list, list]:
    conn = sqlite3.connect(db)
    try:
        endpoints = conn.execute(
            "SELECT route_name, has_gps, start_lat, start_lon, end_lat, end_lon, reader_version "
            "FROM route_endpoints ORDER BY route_name"
        ).fetchall()
        drives = conn.execute(
            "SELECT route_name, start_time_utc_ms, end_time_utc_ms, length_miles, qlog_miles "
            "FROM drives ORDER BY route_name"
        ).fetchall()
    finally:
        conn.close()
    return endpoints, drives


def _assert_no_coordinates(html: str, logs: str, places_path: Path) -> None:
    nums = re.findall(r"-?\d+\.\d+", places_path.read_text(encoding="utf-8"))
    assert nums
    for num in nums:
        assert num not in html
        assert num not in logs


def pytest_approx(value: float):
    import pytest

    return pytest.approx(value, abs=1e-4)
