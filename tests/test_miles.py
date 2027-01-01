"""vEgo miles replace a short comma distance, including on already-cached drives."""

from __future__ import annotations

import logging
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from helpers import drive_row, seed_local_qlogs, speed_qlog
from op_usage import SITE_VERSION
from op_usage.aggregate import aggregate_commits, qualifies
from op_usage.cache import Cache
from op_usage.cli import main
from op_usage.miles import build_miles_report, recompute_miles
from op_usage.qlog import (
    PARSER_VERSION,
    SELFDRIVE_SOURCE,
    EnabledSample,
    encode_synthetic_qlog,
    extract_engaged_time,
)
from op_usage.site import render_drives

_DURATION_S = 600.0
_ROUTE = "dongle|secret-route-not-in-output"


def _files(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _stale_drive(cache: Cache, route_name: str, *, miles: float, parser_version: int | None, **kwargs) -> None:
    cache.upsert_route_meta(
        drive_row(
            route_name=route_name,
            length_miles=miles,
            total_drive_time_s=_DURATION_S,
            maxqlog=0,
            qlog_parsed=False,
            engaged_time_s=None,
            **kwargs,
        )
    )
    cache.save_engaged(
        route_name,
        500.0,
        "selfdriveState.enabled",
        _DURATION_S,
        parser_version=parser_version,
    )


def test_half_mile_comma_distance_counts_about_six_miles() -> None:
    blob = speed_qlog(_DURATION_S, 6.0)
    result = extract_engaged_time(blob)
    assert result.speed_miles is not None
    assert abs(result.speed_miles - 6.0) < 0.02
    assert result.engaged_time_s > 0

    hidden = drive_row(
        route_name=_ROUTE,
        length_miles=0.5,
        total_drive_time_s=_DURATION_S,
        engaged_time_s=result.engaged_time_s,
        qlog_miles=None,
        git_commit="abc123",
        git_branch="master",
    )
    assert not qualifies(hidden)

    kept = drive_row(
        route_name=_ROUTE,
        length_miles=0.5,
        total_drive_time_s=_DURATION_S,
        engaged_time_s=result.engaged_time_s,
        qlog_miles=result.speed_miles,
        git_commit="abc123",
        git_branch="master",
    )
    assert qualifies(kept)
    assert abs(kept.miles() - 6.0) < 0.02

    drives = [
        drive_row(
            route_name=f"dongle|commute-{index}",
            start_time_utc_ms=1_700_000_000_000 + index * 86_400_000,
            length_miles=0.5,
            total_drive_time_s=_DURATION_S,
            engaged_time_s=result.engaged_time_s,
            qlog_miles=result.speed_miles,
            git_commit="abc123",
            git_branch="master",
        )
        for index in range(3)
    ]
    commits = aggregate_commits(drives)
    assert len(commits) == 1
    assert commits[0].drive_count == 3
    assert abs(commits[0].total_miles - 18.0) < 0.06
    assert all(abs(view.length_miles - 6.0) < 0.02 for view in commits[0].drives)

    html = render_drives(
        drives,
        generated_at=datetime(2026, 11, 29, tzinfo=timezone.utc),
        display_tz="UTC",
    )
    assert "18.0" in html
    assert "6.0" in html
    assert f"Version {SITE_VERSION}" in html
    assert SITE_VERSION == "1.5.2"
    assert "touch-action" not in html
    assert "user-scalable" not in html
    assert "maximum-scale" not in html


def test_recompute_and_report_do_not_delete_or_download(tmp_path: Path, capsys) -> None:
    cache_path = tmp_path / "op-usage.sqlite"
    qlog_dir = tmp_path / "qlogs"
    blob = speed_qlog(_DURATION_S, 6.0)
    speed = extract_engaged_time(blob).speed_miles
    assert speed is not None and abs(speed - 6.0) < 0.02
    close_name = "dongle|close-call"
    missing_name = "dongle|no-qlog"
    plain_name = "dongle|no-speed"
    unparsed_name = "dongle|not-parsed"
    with Cache(cache_path) as cache:
        _stale_drive(cache, _ROUTE, miles=0.5, parser_version=3, git_commit="abc123", git_branch="master")
        _stale_drive(cache, close_name, miles=speed - 0.2, parser_version=3)
        _stale_drive(cache, missing_name, miles=4.0, parser_version=3)
        _stale_drive(cache, plain_name, miles=3.0, parser_version=3)
        cache.upsert_route_meta(
            drive_row(
                route_name=unparsed_name,
                length_miles=8.0,
                total_drive_time_s=_DURATION_S,
                maxqlog=0,
                qlog_parsed=False,
                engaged_time_s=None,
            )
        )
        cache.commit()
        stamped = cache.get_drive(_ROUTE)
        assert stamped is not None
        updated_at = stamped.updated_at

    seed_local_qlogs(qlog_dir, _ROUTE, blob, maxqlog=0, dongle_id="dongle")
    seed_local_qlogs(qlog_dir, close_name, blob, maxqlog=0, dongle_id="dongle")
    plain = encode_synthetic_qlog(
        [
            EnabledSample(0, True, SELFDRIVE_SOURCE),
            EnabledSample(5 * 1_000_000_000, True, SELFDRIVE_SOURCE),
        ],
        compress=None,
    )
    seed_local_qlogs(qlog_dir, plain_name, plain, maxqlog=0, dongle_id="dongle")
    before_files = _files(qlog_dir)

    assert main(["miles-report", "--jobs", "1", "--cache", str(cache_path), "--qlog-dir", str(qlog_dir)]) == 0
    out = capsys.readouterr().out
    assert "secret-route" not in out
    assert "|" not in out
    assert "changed=1\n" in out
    values = dict(line.split("=", 1) for line in out.splitlines())
    assert values["drives"] == "5"
    assert values["changed"] == "1"
    assert values["with_speed"] == "2"
    assert values["missing_qlogs"] == "2"
    assert values["no_speed"] == "1"
    assert abs(float(values["miles_before"]) - (0.5 + (speed - 0.2) + 4.0 + 3.0 + 8.0)) < 0.02
    assert abs(float(values["miles_after"]) - (speed + speed + 4.0 + 3.0 + 8.0)) < 0.02
    assert _files(qlog_dir) == before_files
    with Cache(cache_path) as cache:
        row = cache.get_drive(_ROUTE)
        assert row is not None
        assert row.qlog_miles is None
        assert row.updated_at == updated_at
        assert row.length_miles == 0.5
        assert cache_path.is_file()

    assert main(["recompute-miles", "--jobs", "1", "--cache", str(cache_path), "--qlog-dir", str(qlog_dir)]) == 0
    done = capsys.readouterr().out
    assert "secret-route" not in done
    assert "|" not in done
    assert "updated=2" in done
    assert "no_speed=1" in done
    assert "skipped_missing=1" in done
    assert "skipped_unparsed=1" in done
    assert "failed=0" in done
    assert _files(qlog_dir) == before_files
    assert cache_path.is_file()
    with Cache(cache_path) as cache:
        fixed = cache.get_drive(_ROUTE)
        assert fixed is not None
        assert fixed.length_miles == 0.5
        assert fixed.qlog_miles is not None and abs(fixed.qlog_miles - 6.0) < 0.02
        assert abs(fixed.miles() - 6.0) < 0.02
        assert qualifies(fixed)
        assert fixed.engaged_time_s == 500.0
        assert fixed.parser_version == PARSER_VERSION
        assert fixed.qlog_parsed is True
        untouched = cache.get_drive(missing_name)
        assert untouched is not None
        assert untouched.qlog_miles is None
        assert untouched.parser_version == 3
        assert untouched.engaged_time_s == 500.0
        plain_row = cache.get_drive(plain_name)
        assert plain_row is not None and plain_row.qlog_miles is None
        assert plain_row.miles() == 3.0
        still = cache.get_drive(unparsed_name)
        assert still is not None and still.qlog_parsed is False and still.engaged_time_s is None

    assert main(["recompute-miles", "--jobs", "1", "--cache", str(cache_path), "--qlog-dir", str(qlog_dir)]) == 0
    again = capsys.readouterr().out
    assert "updated=0" in again
    assert "no_speed=0" in again
    assert "skipped_current=3" in again
    assert "skipped_missing=1" in again
    assert _files(qlog_dir) == before_files
    with Cache(cache_path) as cache:
        fixed = cache.get_drive(_ROUTE)
        assert fixed is not None and fixed.qlog_miles is not None
        assert abs(fixed.qlog_miles - 6.0) < 0.02
        report = build_miles_report(cache, qlog_dir)
        assert report.changed == 1
        assert cache.get_drive(_ROUTE).updated_at == fixed.updated_at


def _snapshot(cache_path: Path) -> list[tuple]:
    with Cache(cache_path) as cache:
        rows = []
        for row in cache.iter_drives():
            rows.append(
                (
                    row.route_name,
                    row.length_miles,
                    row.qlog_miles,
                    row.engaged_time_s,
                    row.parser_version,
                    row.qlog_parsed,
                    row.total_drive_time_s,
                )
            )
        return rows


def test_parallel_miles_match_serial_and_log_counts_only(tmp_path: Path, monkeypatch, caplog) -> None:
    qlog_dir = tmp_path / "qlogs"
    blob = speed_qlog(_DURATION_S, 6.0)
    other = speed_qlog(200.0, 2.0)
    plain = encode_synthetic_qlog(
        [
            EnabledSample(0, True, SELFDRIVE_SOURCE),
            EnabledSample(5 * 1_000_000_000, True, SELFDRIVE_SOURCE),
        ],
        compress=None,
    )
    names = {
        "speed": "dongle|pool-speed-secret",
        "other": "dongle|pool-other-secret",
        "plain": "dongle|pool-plain-secret",
        "missing": "dongle|pool-missing-secret",
    }
    seed_local_qlogs(qlog_dir, names["speed"], blob, maxqlog=0, dongle_id="dongle")
    seed_local_qlogs(qlog_dir, names["other"], other, maxqlog=0, dongle_id="dongle")
    seed_local_qlogs(qlog_dir, names["plain"], plain, maxqlog=0, dongle_id="dongle")
    before_files = _files(qlog_dir)

    def fill(path: Path) -> None:
        with Cache(path) as cache:
            _stale_drive(cache, names["speed"], miles=0.5, parser_version=3, git_commit="abc", git_branch="master")
            _stale_drive(cache, names["other"], miles=0.4, parser_version=3, git_commit="abc", git_branch="master")
            _stale_drive(cache, names["plain"], miles=3.0, parser_version=3, git_commit="abc", git_branch="master")
            _stale_drive(cache, names["missing"], miles=4.0, parser_version=3, git_commit="abc", git_branch="master")
            cache.commit()

    serial_path = tmp_path / "serial.sqlite"
    pool_path = tmp_path / "pool.sqlite"
    fill(serial_path)
    fill(pool_path)

    def _no_pool(*args, **kwargs):
        raise AssertionError("jobs=1 must not use a process pool")

    monkeypatch.setattr("op_usage.miles.ProcessPoolExecutor", _no_pool)
    monkeypatch.setattr("op_usage.miles.PROGRESS_EVERY", 1)
    caplog.set_level(logging.INFO, logger="op_usage.miles")
    with Cache(serial_path) as cache:
        serial_report = build_miles_report(cache, qlog_dir, jobs=1)
        recompute_miles(cache, qlog_dir, jobs=1)
    monkeypatch.setattr("op_usage.miles.ProcessPoolExecutor", ProcessPoolExecutor)
    with Cache(pool_path) as cache:
        pool_report = build_miles_report(cache, qlog_dir, jobs=2)
        recompute_miles(cache, qlog_dir, jobs=2)

    assert serial_report == pool_report
    assert serial_report.drives == 4
    assert serial_report.changed == 2
    assert serial_report.with_speed == 2
    assert serial_report.missing_qlogs == 1
    assert serial_report.no_speed == 1
    assert _snapshot(serial_path) == _snapshot(pool_path)
    assert _files(qlog_dir) == before_files
    text = caplog.text
    assert "done=" in text
    assert "jobs=" in text
    for name in names.values():
        assert name not in text
        assert name.split("|", 1)[1] not in text
    assert "latitude" not in text
    assert "|" not in text
