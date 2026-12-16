"""Thinned GPS traces from local qlogs.

One drive stores one trace. A trace keeps about one fix per 100 m of
wheel distance. Fixes must pass the same valid-fix rule as ``gps.py``.
A fix with poor horizontal accuracy is dropped. Accuracy 0 or blank is
unknown: the fix stays, and the jump check can still drop it.

A jump is a GPS step that the car's ``carState.vEgo`` cannot explain.
Wheel distance uses the same gap rule as ``qlog_miles``.

Coverage is the share of that wheel distance that sits between clean
fixes no farther apart than the cover gap. Low coverage can still be
stored. The route matcher decides what it may shape.

``TRACE_VERSION`` changes when this extractor changes. ``backfill-traces``
reads qlogs already on disk. It does not download. It does not delete
rows or qlogs. A row at the current key is left as stored. Stop the
command and run it again to continue.

Nightly writes a trace only for a drive it is already parsing.
"""

from __future__ import annotations

import logging
import math
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from op_usage.gps import sample_from_event
from op_usage.places import distance_m
from op_usage.qlog import MAX_GAP_S, NS, _car_state_vego, _iter_events, decompress_qlog, load_event_module
from op_usage.qlog_store import load_route_qlogs
from op_usage.route_config import RouteConfig

log = logging.getLogger(__name__)

# 1 is the first extractor: accuracy filter, vEgo jump filter, 100 m thin.
TRACE_VERSION = 1
_DEV_SLOP_M = 0.5
_M_PER_DEG = 111_320.0
PROGRESS_EVERY = 100
_WORKER_EVENT_MOD = None


@dataclass(frozen=True)
class TraceParams:
    """Numbers the extractor needs. Safe to send to a worker process."""

    accuracy_m: float
    jump_ratio: float
    jump_slack_m: float
    step_m: float
    cover_gap_m: float
    extract_key: str


@dataclass(frozen=True)
class TraceExtract:
    """One drive. ``points`` is lat, lon, wheel meters from the start."""

    coverage: float
    distance_m: float
    points: tuple[tuple[float, float, float], ...]
    extract_key: str
    trace_version: int = TRACE_VERSION


@dataclass(frozen=True)
class TraceMatch:
    """How a drive trace sits on a representative trace.

    ``overlap`` is the share of the drive trace inside the shared span.
    ``max_dev_m`` is the worst point inside that span. A point past either
    end does not count. A point in the middle that leaves the route does.
    """

    max_dev_m: float
    mean_dev_m: float
    overlap: float


@dataclass
class TraceBackfillStats:
    updated: int = 0
    empty: int = 0
    skipped_current: int = 0
    skipped_missing: int = 0
    failed: int = 0


@dataclass(frozen=True)
class _TraceJob:
    qlog_dir: str
    route_name: str
    dongle_id: str
    maxqlog: int | None
    params: TraceParams


@dataclass(frozen=True)
class _TraceOutcome:
    route_name: str
    status: str
    extract: TraceExtract | None = None


def trace_params(cfg: RouteConfig) -> TraceParams:
    """Copy the extractor fields and the key that marks a current row."""
    key = (
        f"v{TRACE_VERSION}|acc={cfg.accuracy_m:.3f}|jump={cfg.jump_ratio:.3f}|"
        f"slack={cfg.jump_slack_m:.1f}|step={cfg.trace_step_m:.1f}|gap={cfg.cover_gap_m:.1f}"
    )
    return TraceParams(
        accuracy_m=cfg.accuracy_m,
        jump_ratio=cfg.jump_ratio,
        jump_slack_m=cfg.jump_slack_m,
        step_m=cfg.trace_step_m,
        cover_gap_m=cfg.cover_gap_m,
        extract_key=key,
    )


def extract_trace_from_qlogs(blobs: list[bytes], event_mod, params: TraceParams) -> TraceExtract:
    """Build one trace from qlog bytes already in memory."""
    fixes: list[tuple[int, float, float, float | None]] = []
    motion: list[tuple[int, float]] = []
    for blob in blobs:
        for event in _iter_events(decompress_qlog(blob), event_mod):
            sample = sample_from_event(event)
            if sample is not None:
                fixes.append((sample.log_mono_ns, sample.lat, sample.lon, sample.accuracy_m))
                continue
            speed = _car_state_vego(event)
            if speed is None or speed.v_ego_ms is None:
                continue
            if not math.isfinite(speed.v_ego_ms):
                continue
            motion.append((speed.log_mono_ns, float(speed.v_ego_ms)))
    total_m, track = _motion_track(motion)
    clean = _clean_fixes(fixes, track, params)
    coverage = _coverage(clean, total_m, params.cover_gap_m)
    thinned = _thin(clean, params.step_m)
    return TraceExtract(
        coverage=coverage,
        distance_m=total_m,
        points=_round_points(thinned),
        extract_key=params.extract_key,
        trace_version=TRACE_VERSION,
    )


def match_traces(
    drive: tuple | list,
    rep: tuple | list,
    *,
    match_m: float,
) -> TraceMatch:
    """Walk ``drive`` forward along ``rep``. Both are lat, lon, dist points."""
    drive_pts = [(float(p[0]), float(p[1]), float(p[2])) for p in drive]
    rep_pts = [(float(p[0]), float(p[1])) for p in rep]
    if len(drive_pts) < 1 or len(rep_pts) < 2:
        return TraceMatch(1.0e9, 1.0e9, 0.0)
    origin = rep_pts[0]
    devs: list[float] = []
    arc = 0.0
    for lat, lon, _dist in drive_pts:
        dev, arc = _closest_forward(lat, lon, rep_pts, arc, origin)
        devs.append(dev)
    inside = [index for index, dev in enumerate(devs) if dev <= match_m + _DEV_SLOP_M]
    if not inside:
        nearest = min(devs) if devs else 1.0e9
        return TraceMatch(nearest, nearest, 0.0)
    start, end = inside[0], inside[-1]
    span = devs[start : end + 1]
    max_dev = max(span)
    mean_dev = sum(span) / len(span)
    total = drive_pts[-1][2] - drive_pts[0][2]
    if total <= 1.0:
        overlap = 1.0 if max_dev <= match_m + _DEV_SLOP_M else 0.0
    else:
        overlap = (drive_pts[end][2] - drive_pts[start][2]) / total
        if overlap < 0.0:
            overlap = 0.0
        if overlap > 1.0:
            overlap = 1.0
    return TraceMatch(max_dev, mean_dev, overlap)


def backfill_traces(
    cache,
    qlog_dir: Path,
    cfg: RouteConfig | None = None,
    event_mod=None,
    *,
    jobs: int = 1,
    openpilot_path: Path | None = None,
    cereal_path: Path | None = None,
) -> TraceBackfillStats:
    """Fill traces for cached drives that are not at the current key.

    Local qlogs only. A drive with no qlog is left without a row.
    A current row is not read again. Rows are updated in place.
    Nothing is deleted. Sqlite writes stay in this process.
    """
    params = trace_params(cfg or RouteConfig())
    if event_mod is None and jobs <= 1:
        event_mod = load_event_module(openpilot_path, cereal_path)
    stats = TraceBackfillStats()
    work: list[_TraceJob] = []
    for row in list(cache.iter_drives()):
        existing = cache.get_trace(row.route_name)
        if (
            existing is not None
            and existing.trace_version >= TRACE_VERSION
            and existing.extract_key == params.extract_key
        ):
            stats.skipped_current += 1
            continue
        work.append(
            _TraceJob(
                qlog_dir=str(qlog_dir),
                route_name=row.route_name,
                dongle_id=row.dongle_id,
                maxqlog=row.maxqlog,
                params=params,
            )
        )
    jobs_n = max(1, int(jobs or 1))
    log.info(
        "backfill-traces to_read=%d jobs=%d skipped_current=%d",
        len(work),
        jobs_n,
        stats.skipped_current,
    )

    def on_outcome(outcome: _TraceOutcome) -> None:
        if outcome.status == "missing":
            stats.skipped_missing += 1
            return
        if outcome.status != "ok" or outcome.extract is None:
            stats.failed += 1
            return
        extract = outcome.extract
        cache.save_trace(
            outcome.route_name,
            trace_version=extract.trace_version,
            extract_key=extract.extract_key,
            coverage=extract.coverage,
            distance_m=extract.distance_m,
            points=extract.points,
        )
        cache.commit()
        if extract.points:
            stats.updated += 1
        else:
            stats.empty += 1

    _map_traces(
        work,
        jobs=jobs_n,
        event_mod=event_mod,
        openpilot_path=openpilot_path,
        cereal_path=cereal_path,
        on_outcome=on_outcome,
    )
    return stats


def encode_trace_qlog(events: list[tuple], event_mod=None) -> bytes:
    """Build one bz2 qlog. Tests only. Use a synthetic grid near 0,0.

    A speed event is ``("speed", t_s, v_ego_ms)``.
    A GPS event is ``("gps", t_s, lat, lon, accuracy_m, has_fix)``.
    ``accuracy_m`` None or 0 is unknown.
    """
    import bz2

    from op_usage.qlog import _load_stub_schema

    if event_mod is None:
        event_mod = _load_stub_schema()
    parts: list[bytes] = []
    for event in events:
        msg = event_mod.new_message()
        msg.logMonoTime = int(round(float(event[1]) * NS))
        if event[0] == "speed":
            car = msg.init("carState")
            car.vEgo = float(event[2])
            car.gearShifter = "drive"
        elif event[0] == "gps":
            gps = msg.init("gpsLocationExternal")
            gps.latitude = float(event[2])
            gps.longitude = float(event[3])
            accuracy = event[4]
            has_fix = bool(event[5])
            gps.flags = 1 if has_fix else 0
            gps.hasFix = has_fix
            gps.horizontalAccuracy = 0.0 if accuracy is None else float(accuracy)
        else:
            raise ValueError("event")
        parts.append(msg.to_bytes())
    return bz2.compress(b"".join(parts))


def _clean_fixes(
    fixes: list[tuple[int, float, float, float | None]],
    track: list[tuple[int, float, float]],
    params: TraceParams,
) -> list[tuple[float, float, float]]:
    """Drop poor accuracy and impossible jumps. Keep drive order."""
    ordered = sorted(fixes, key=lambda item: item[0])
    kept: list[tuple[float, float, float]] = []
    last: tuple[float, float, float] | None = None
    for t_ns, lat, lon, accuracy in ordered:
        if accuracy is not None and accuracy > params.accuracy_m:
            continue
        dist = _dist_at(track, t_ns)
        if last is not None:
            gps_m = distance_m(last[0], last[1], lat, lon)
            wheel_m = max(0.0, dist - last[2])
            if gps_m > wheel_m * params.jump_ratio + params.jump_slack_m:
                continue
        point = (lat, lon, dist)
        kept.append(point)
        last = point
    return kept


def _coverage(clean: list[tuple[float, float, float]], total_m: float, cover_gap_m: float) -> float:
    if total_m <= 1.0 or len(clean) < 2:
        return 0.0
    covered = 0.0
    for left, right in zip(clean, clean[1:]):
        gap = right[2] - left[2]
        if 0.0 <= gap <= cover_gap_m:
            covered += gap
    if covered < 0.0:
        return 0.0
    if covered > total_m:
        return 1.0
    return covered / total_m


def _thin(clean: list[tuple[float, float, float]], step_m: float) -> list[tuple[float, float, float]]:
    """Keep the first fix, about one fix per ``step_m``, and the last fix."""
    if not clean:
        return []
    if step_m <= 0:
        return list(clean)
    out = [clean[0]]
    for point in clean[1:]:
        if point[2] - out[-1][2] >= step_m:
            out.append(point)
    last = clean[-1]
    if out[-1] != last:
        out.append(last)
    return out


def _round_points(points: list[tuple[float, float, float]]) -> tuple[tuple[float, float, float], ...]:
    return tuple((round(lat, 6), round(lon, 6), round(dist, 1)) for lat, lon, dist in points)


def _motion_track(samples: list[tuple[int, float]]) -> tuple[float, list[tuple[int, float, float]]]:
    """Wheel meters. Same intervals as ``integrate_speed_miles``."""
    ordered = sorted(samples, key=lambda item: item[0])
    if not ordered:
        return 0.0, []
    track: list[tuple[int, float, float]] = []
    cum = 0.0
    for index, (t_ns, speed) in enumerate(ordered):
        if index > 0:
            t0, _c0, v0 = track[-1]
            dt = (t_ns - t0) / NS
            if 0 < dt <= MAX_GAP_S:
                cum += v0 * dt
        track.append((t_ns, cum, max(0.0, speed)))
    return cum, track


def _dist_at(track: list[tuple[int, float, float]], t_ns: int) -> float:
    if not track or t_ns <= track[0][0]:
        return 0.0
    if t_ns >= track[-1][0]:
        return track[-1][1]
    lo = 0
    hi = len(track) - 1
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if track[mid][0] <= t_ns:
            lo = mid
        else:
            hi = mid
    t0, cum, speed = track[lo]
    t1 = track[hi][0]
    dt = (t1 - t0) / NS
    partial = (t_ns - t0) / NS
    if 0 < dt <= MAX_GAP_S and partial > 0:
        return cum + speed * partial
    return cum


def _closest_forward(
    lat: float,
    lon: float,
    rep: list[tuple[float, float]],
    min_arc: float,
    origin: tuple[float, float],
) -> tuple[float, float]:
    n = len(rep)
    if n < 2:
        return _meters(lat, lon, rep[0][0], rep[0][1], origin), 0.0
    start = int(math.floor(min_arc))
    if start < 0:
        start = 0
    if start > n - 2:
        start = n - 2
    best_d = 1.0e18
    best_arc = min_arc
    for index in range(start, n - 1):
        dist, frac = _segment_distance(lat, lon, rep[index], rep[index + 1], origin)
        arc = index + frac
        if arc < min_arc:
            clat, clon = _lerp(rep, min_arc)
            dist = _meters(lat, lon, clat, clon, origin)
            arc = min_arc
        if dist < best_d:
            best_d = dist
            best_arc = arc
    return best_d, best_arc


def _segment_distance(
    lat: float,
    lon: float,
    start: tuple[float, float],
    end: tuple[float, float],
    origin: tuple[float, float],
) -> tuple[float, float]:
    px, py = _xy(lat, lon, origin)
    ax, ay = _xy(start[0], start[1], origin)
    bx, by = _xy(end[0], end[1], origin)
    dx = bx - ax
    dy = by - ay
    length2 = dx * dx + dy * dy
    if length2 <= 1.0e-6:
        return math.hypot(px - ax, py - ay), 0.0
    frac = ((px - ax) * dx + (py - ay) * dy) / length2
    if frac < 0.0:
        frac = 0.0
    elif frac > 1.0:
        frac = 1.0
    qx = ax + frac * dx
    qy = ay + frac * dy
    return math.hypot(px - qx, py - qy), frac


def _lerp(rep: list[tuple[float, float]], arc: float) -> tuple[float, float]:
    if arc <= 0:
        return rep[0]
    if arc >= len(rep) - 1:
        return rep[-1]
    index = int(math.floor(arc))
    frac = arc - index
    lat = rep[index][0] + frac * (rep[index + 1][0] - rep[index][0])
    lon = rep[index][1] + frac * (rep[index + 1][1] - rep[index][1])
    return lat, lon


def _meters(lat: float, lon: float, other_lat: float, other_lon: float, origin: tuple[float, float]) -> float:
    ax, ay = _xy(lat, lon, origin)
    bx, by = _xy(other_lat, other_lon, origin)
    return math.hypot(ax - bx, ay - by)


def _xy(lat: float, lon: float, origin: tuple[float, float]) -> tuple[float, float]:
    north = (lat - origin[0]) * _M_PER_DEG
    east = (lon - origin[1]) * _M_PER_DEG * math.cos(math.radians(origin[0]))
    return east, north


def _init_trace_worker(
    openpilot_path: str | None,
    cereal_path: str | None,
    log_level: int,
) -> None:
    """Load cereal or the stub once per worker. No sqlite."""
    global _WORKER_EVENT_MOD
    logging.basicConfig(level=log_level, format="%(asctime)s %(levelname)s %(message)s")
    _WORKER_EVENT_MOD = load_event_module(
        Path(openpilot_path) if openpilot_path else None,
        Path(cereal_path) if cereal_path else None,
        quiet=True,
    )


def _trace_job(job: _TraceJob, event_mod=None) -> _TraceOutcome:
    mod = event_mod if event_mod is not None else _WORKER_EVENT_MOD
    try:
        blobs = load_route_qlogs(
            Path(job.qlog_dir),
            route_name=job.route_name,
            dongle_id=job.dongle_id,
            maxqlog=job.maxqlog,
        )
    except Exception as exc:
        log.warning("trace read failed: %s", type(exc).__name__)
        return _TraceOutcome(job.route_name, "failed")
    if blobs is None:
        return _TraceOutcome(job.route_name, "missing")
    try:
        extract = extract_trace_from_qlogs(blobs, mod, job.params)
    except Exception as exc:
        log.warning("trace extract failed: %s", type(exc).__name__)
        return _TraceOutcome(job.route_name, "failed")
    return _TraceOutcome(job.route_name, "ok", extract)


def _map_traces(
    work: list[_TraceJob],
    *,
    jobs: int,
    event_mod,
    openpilot_path: Path | None,
    cereal_path: Path | None,
    on_outcome,
) -> None:
    total = len(work)
    if total == 0:
        return
    done = 0
    counts = {"ok": 0, "missing": 0, "failed": 0}

    def take(outcome: _TraceOutcome) -> None:
        nonlocal done
        counts[outcome.status if outcome.status in counts else "failed"] += 1
        on_outcome(outcome)
        done += 1
        if done == total or (done > 0 and done % PROGRESS_EVERY == 0):
            log.info(
                "backfill-traces done=%d/%d updated_or_empty=%d missing=%d failed=%d",
                done,
                total,
                counts["ok"],
                counts["missing"],
                counts["failed"],
            )

    if jobs <= 1:
        for job in work:
            take(_trace_job(job, event_mod))
        return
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
        initializer=_init_trace_worker,
        initargs=initargs,
    ) as pool:
        for job in work:
            future_jobs[pool.submit(_trace_job, job)] = job
        for fut in as_completed(future_jobs):
            job = future_jobs[fut]
            try:
                outcome = fut.result()
            except Exception as exc:
                log.warning("trace worker failed: %s", type(exc).__name__)
                outcome = _TraceOutcome(job.route_name, "failed")
            take(outcome)
