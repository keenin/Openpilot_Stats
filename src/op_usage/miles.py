"""Drive miles from cached qlogs.

Comma ``distance`` only covers the GPS stretch. ``carState.vEgo`` still
moves when the fix is missing, so a parsed drive stores that integral
and the page uses it. These helpers recompute rows already in sqlite,
or report the before/after totals, from the local qlog directory.

Neither path downloads qlogs, deletes the sqlite file, or deletes qlogs.
``jobs=1`` stays in-process. ``jobs>1`` uses a spawn process pool: workers
read qlogs, and the parent does every sqlite write.
"""

from __future__ import annotations

import logging
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from op_usage.cache import Cache, DriveRow
from op_usage.qlog import (
    PARSER_VERSION,
    extract_speed_miles_from_qlogs,
    load_event_module,
)
from op_usage.qlog_store import load_route_qlogs

log = logging.getLogger(__name__)

# Report count: drives whose corrected miles differ from comma by more than this.
MILES_CHANGE_MI = 0.5
# Counts-only progress so a long run is visibly alive. No route names.
PROGRESS_EVERY = 100

# Spawn workers load cereal/stub here. Must not hold sqlite or a Comma client.
_WORKER_EVENT_MOD = None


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
class _MilesJob:
    qlog_dir: str
    route_name: str
    dongle_id: str
    maxqlog: int | None


@dataclass(frozen=True)
class _SpeedOutcome:
    route_name: str
    status: str
    miles: float | None = None


def _parser_current(row: DriveRow) -> bool:
    version = row.parser_version
    return version is not None and version >= PARSER_VERSION


def _job_from_row(qlog_dir: Path, row: DriveRow) -> _MilesJob:
    return _MilesJob(
        qlog_dir=str(qlog_dir),
        route_name=row.route_name,
        dongle_id=row.dongle_id,
        maxqlog=row.maxqlog,
    )


def _init_miles_worker(
    openpilot_path: str | None,
    cereal_path: str | None,
    log_level: int,
) -> None:
    """Load cereal/stub once per spawn worker. No sqlite, no Comma client."""
    global _WORKER_EVENT_MOD
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    _WORKER_EVENT_MOD = load_event_module(
        Path(openpilot_path) if openpilot_path else None,
        Path(cereal_path) if cereal_path else None,
        quiet=True,
    )


def _speed_job(job: _MilesJob, event_mod=None) -> _SpeedOutcome:
    """Disk + vEgo integral only. Picklable for spawn; must not open sqlite."""
    mod = event_mod if event_mod is not None else _WORKER_EVENT_MOD
    try:
        blobs = load_route_qlogs(
            Path(job.qlog_dir),
            route_name=job.route_name,
            dongle_id=job.dongle_id,
            maxqlog=job.maxqlog,
        )
    except Exception as exc:
        log.warning("qlog miles read failed: %s", exc)
        return _SpeedOutcome(job.route_name, "failed")
    if blobs is None:
        return _SpeedOutcome(job.route_name, "missing")
    try:
        miles = extract_speed_miles_from_qlogs(blobs, mod)
    except Exception as exc:
        log.warning("qlog miles failed: %s", exc)
        return _SpeedOutcome(job.route_name, "failed")
    if miles is None:
        return _SpeedOutcome(job.route_name, "no_speed")
    return _SpeedOutcome(job.route_name, "speed", miles)


def _outcome_counts(outcomes: dict[str, _SpeedOutcome]) -> str:
    speed = missing = no_speed = failed = 0
    for outcome in outcomes.values():
        if outcome.status == "speed":
            speed += 1
        elif outcome.status == "missing":
            missing += 1
        elif outcome.status == "failed":
            failed += 1
        else:
            no_speed += 1
    return (
        f"with_speed={speed} missing_qlogs={missing} "
        f"no_speed={no_speed} failed={failed}"
    )


def _log_progress(label: str, done: int, total: int, outcomes: dict[str, _SpeedOutcome]) -> None:
    if done != total and (done == 0 or done % PROGRESS_EVERY != 0):
        return
    log.info("%s done=%d/%d %s", label, done, total, _outcome_counts(outcomes))


def _map_speeds(
    work: list[_MilesJob],
    *,
    jobs: int,
    event_mod,
    openpilot_path: Path | None,
    cereal_path: Path | None,
    label: str,
    on_outcome=None,
) -> dict[str, _SpeedOutcome]:
    """Read every job. ``jobs==1`` is in-process. The parent receives outcomes.

    ``on_outcome`` runs in this process (sqlite writes). Workers never see it.
    """
    total = len(work)
    outcomes: dict[str, _SpeedOutcome] = {}
    if total == 0:
        return outcomes
    done = 0

    def take(outcome: _SpeedOutcome) -> None:
        nonlocal done
        outcomes[outcome.route_name] = outcome
        if on_outcome is not None:
            on_outcome(outcome)
        done += 1
        _log_progress(label, done, total, outcomes)

    if jobs <= 1:
        for job in work:
            take(_speed_job(job, event_mod))
        return outcomes

    ctx = multiprocessing.get_context("spawn")
    initargs = (
        str(openpilot_path) if openpilot_path else None,
        str(cereal_path) if cereal_path else None,
        log.getEffectiveLevel(),
    )
    future_jobs = {}
    with ProcessPoolExecutor(
        max_workers=jobs,
        mp_context=ctx,
        initializer=_init_miles_worker,
        initargs=initargs,
    ) as pool:
        for job in work:
            future_jobs[pool.submit(_speed_job, job)] = job
        for fut in as_completed(future_jobs):
            job = future_jobs[fut]
            try:
                outcome = fut.result()
            except Exception as exc:
                log.warning("qlog miles worker failed: %s", exc)
                outcome = _SpeedOutcome(job.route_name, "failed")
            take(outcome)
    return outcomes


def _read_for(row: DriveRow, outcomes: dict[str, _SpeedOutcome]) -> _SpeedOutcome:
    found = outcomes.get(row.route_name)
    if found is None:
        return _SpeedOutcome(row.route_name, "failed")
    return found


def build_miles_report(
    cache: Cache,
    qlog_dir: Path,
    event_mod=None,
    *,
    jobs: int = 1,
    openpilot_path: Path | None = None,
    cereal_path: Path | None = None,
) -> MilesReport:
    """Compare comma distance to the vEgo integral. Does not write the cache.

    ``changed`` counts drives where those two differ by more than 0.5 mi.
    A drive with no usable speed counts as unchanged (comma distance on
    both sides). Totals cover every cached drive. Sums follow cache order
    so a worker pool matches the serial run.
    """
    if event_mod is None and jobs <= 1:
        event_mod = load_event_module(openpilot_path, cereal_path)
    rows = list(cache.iter_drives())
    jobs_n = max(1, int(jobs or 1))
    log.info("miles-report drives=%d jobs=%d", len(rows), jobs_n)
    outcomes = _map_speeds(
        [_job_from_row(qlog_dir, row) for row in rows],
        jobs=jobs_n,
        event_mod=event_mod,
        openpilot_path=openpilot_path,
        cereal_path=cereal_path,
        label="miles-report",
    )
    report = MilesReport()
    for row in rows:
        report.drives += 1
        before = float(row.length_miles)
        report.miles_before += before
        read = _read_for(row, outcomes)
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
    *,
    jobs: int = 1,
    openpilot_path: Path | None = None,
    cereal_path: Path | None = None,
) -> RecomputeStats:
    """Fill ``qlog_miles`` for parsed drives still on an older parser version.

    Reads qlogs already on disk. Does not download, and does not delete
    the cache or any qlog. A drive with no usable speed keeps comma
    distance (``qlog_miles`` NULL) and is stamped so the next run skips it.
    Missing qlogs are left untouched so a later sync can still be picked up.
    Safe to run twice. Sqlite writes happen in this process only.
    """
    if event_mod is None and jobs <= 1:
        event_mod = load_event_module(openpilot_path, cereal_path)
    stats = RecomputeStats()
    pending: list[DriveRow] = []
    for row in list(cache.iter_drives()):
        if not row.qlog_parsed:
            stats.skipped_unparsed += 1
            continue
        if _parser_current(row):
            stats.skipped_current += 1
            continue
        pending.append(row)
    jobs_n = max(1, int(jobs or 1))
    log.info(
        "recompute-miles to_read=%d jobs=%d skipped_current=%d skipped_unparsed=%d",
        len(pending),
        jobs_n,
        stats.skipped_current,
        stats.skipped_unparsed,
    )

    def on_outcome(outcome: _SpeedOutcome) -> None:
        if outcome.status == "missing":
            stats.skipped_missing += 1
            return
        if outcome.status != "speed" and outcome.status != "no_speed":
            stats.failed += 1
            return
        miles = outcome.miles if outcome.status == "speed" else None
        cache.save_qlog_miles(outcome.route_name, miles, PARSER_VERSION)
        cache.commit()
        if miles is None:
            stats.no_speed += 1
        else:
            stats.updated += 1

    _map_speeds(
        [_job_from_row(qlog_dir, row) for row in pending],
        jobs=jobs_n,
        event_mod=event_mod,
        openpilot_path=openpilot_path,
        cereal_path=cereal_path,
        label="recompute-miles",
        on_outcome=on_outcome,
    )
    return stats
