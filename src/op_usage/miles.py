"""Drive miles from cached qlogs.

Comma ``distance`` only covers the GPS stretch. ``carState.vEgo`` still
moves when the fix is missing, so a parsed drive stores that integral
and the page uses it. These helpers recompute rows already in sqlite,
or report the before/after totals, from the local qlog directory.

Neither path downloads qlogs, deletes the sqlite file, or deletes qlogs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from op_usage.cache import Cache, DriveRow
from op_usage.qlog import PARSER_VERSION, extract_engaged_time_from_qlogs, load_event_module
from op_usage.qlog_store import load_drive_qlogs

log = logging.getLogger(__name__)

# Report count: drives whose corrected miles differ from comma by more than this.
MILES_CHANGE_MI = 0.5


@dataclass
class MilesReport:
    """Counts only. ``miles_before`` is comma distance. ``miles_after`` is the page value."""

    drives: int = 0
    changed: int = 0
    miles_before: float = 0.0
    miles_after: float = 0.0
    with_speed: int = 0
    missing_qlogs: int = 0
    no_speed: int = 0
    failed: int = 0


@dataclass
class RecomputeStats:
    updated: int = 0
    no_speed: int = 0
    skipped_current: int = 0
    skipped_missing: int = 0
    skipped_unparsed: int = 0
    failed: int = 0


@dataclass(frozen=True)
class _SpeedRead:
    status: str
    miles: float | None = None


def _parser_current(row: DriveRow) -> bool:
    version = row.parser_version
    return version is not None and version >= PARSER_VERSION


def _read_speed(qlog_dir: Path, row: DriveRow, event_mod) -> _SpeedRead:
    """Local qlog only. status is speed, missing, no_speed, or failed."""
    try:
        blobs = load_drive_qlogs(qlog_dir, row)
    except Exception as exc:
        log.warning("qlog read failed for %s: %s", row.route_name, exc)
        return _SpeedRead("failed")
    if blobs is None:
        return _SpeedRead("missing")
    try:
        result = extract_engaged_time_from_qlogs(blobs, event_mod)
    except Exception as exc:
        log.warning("qlog miles failed for %s: %s", row.route_name, exc)
        return _SpeedRead("failed")
    if result.speed_miles is None:
        return _SpeedRead("no_speed")
    return _SpeedRead("speed", result.speed_miles)


def build_miles_report(
    cache: Cache,
    qlog_dir: Path,
    event_mod=None,
) -> MilesReport:
    """Compare comma distance to the vEgo integral. Does not write the cache.

    ``changed`` counts drives where those two differ by more than 0.5 mi.
    A drive with no usable speed counts as unchanged (comma distance on
    both sides). Totals cover every cached drive.
    """
    if event_mod is None:
        event_mod = load_event_module()
    report = MilesReport()
    for row in cache.iter_drives():
        report.drives += 1
        before = float(row.length_miles)
        report.miles_before += before
        read = _read_speed(qlog_dir, row, event_mod)
        after = before
        if read.status == "speed" and read.miles is not None:
            report.with_speed += 1
            after = float(read.miles)
            if abs(after - before) > MILES_CHANGE_MI:
                report.changed += 1
        elif read.status == "missing":
            report.missing_qlogs += 1
        elif read.status == "failed":
            report.failed += 1
        else:
            report.no_speed += 1
        report.miles_after += after
    return report


def format_miles_report(report: MilesReport) -> str:
    """One count per line. No route names, coordinates, or addresses."""
    lines = (
        f"drives={report.drives}",
        f"changed={report.changed}",
        f"miles_before={report.miles_before:.2f}",
        f"miles_after={report.miles_after:.2f}",
        f"with_speed={report.with_speed}",
        f"missing_qlogs={report.missing_qlogs}",
        f"no_speed={report.no_speed}",
        f"failed={report.failed}",
    )
    return "\n".join(lines) + "\n"


def recompute_miles(
    cache: Cache,
    qlog_dir: Path,
    event_mod=None,
) -> RecomputeStats:
    """Fill ``qlog_miles`` for parsed drives still on an older parser version.

    Reads qlogs already on disk. Does not download, and does not delete
    the cache or any qlog. A drive with no usable speed keeps comma
    distance (``qlog_miles`` NULL) and is stamped so the next run skips it.
    Missing qlogs are left untouched so a later sync can still be picked up.
    Safe to run twice.
    """
    if event_mod is None:
        event_mod = load_event_module()
    stats = RecomputeStats()
    for row in list(cache.iter_drives()):
        if not row.qlog_parsed:
            stats.skipped_unparsed += 1
            continue
        if _parser_current(row):
            stats.skipped_current += 1
            continue
        read = _read_speed(qlog_dir, row, event_mod)
        if read.status == "missing":
            stats.skipped_missing += 1
            continue
        if read.status == "failed":
            stats.failed += 1
            continue
        miles = read.miles if read.status == "speed" else None
        cache.save_qlog_miles(row.route_name, miles, PARSER_VERSION)
        cache.commit()
        if miles is None:
            stats.no_speed += 1
        else:
            stats.updated += 1
    return stats
