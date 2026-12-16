"""Engagement along a commute, in distance bins.

Each drive stores how many speed samples fell in each 200 m bin, how many
of those were engaged, and the distance of each disengagement. The page
sums those counts per branch and route type. The published chart has
distance, speed, and engagement only. No coordinates.

Speed is ``carState.vEgo``, integrated the same way as ``qlog_miles``
(speed at the start of the interval, gaps larger than 5 s skipped).
Distance 0 is the first sample with speed above 0.

Profile version 2 stores one 200 m bin for each step of the drive.
A safety cap keeps a bad distance from growing without limit. The last
bin of that cap holds the rest. Version 1 stored 50 bins and lumped
everything past 9.8 km into the last one. The commute chart still draws
the first 10 km. Route charts draw the whole stored length.

``PROFILE_VERSION`` is independent of the engaged-time parser version.
``backfill-engagement`` rebuilds a row whose version is older, from
qlogs already on disk. Nightly writes the current version for a drive
it parses, and fills a drive that has no row yet. It does not rebuild
every older row. Nothing in this module deletes a sqlite row or a qlog.
"""

from __future__ import annotations

import logging
import math
import multiprocessing
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

from op_usage import MIN_DURATION_S
from op_usage.aggregate import qualifies
from op_usage.cache import Cache, DriveRow, EngagementRow, RouteEndpoints
from op_usage.commute import (
    HOME_DINNER,
    HOME_NIGHT,
    TO_WORK,
    commute_direction,
    route_kind,
)
from op_usage.places import Places
from op_usage.qlog import (
    MAX_GAP_S,
    NS,
    EnabledSample,
    MotionSample,
    extract_engaged_time_from_qlogs,
    load_event_module,
)
from op_usage.qlog_store import load_route_qlogs

log = logging.getLogger(__name__)

# 200 m steps. The commute chart still shows the first 10 km.
BIN_M = 200.0
CAP_M = 10_000.0
N_BINS = int(CAP_M // BIN_M)
# 250 km. The last bin holds anything past this so a bad distance
# cannot store thousands of empty steps.
MAX_BINS = 1_250
PROFILE_VERSION = 2
LEGACY_VERSION = 1

# A panel is drawn only when that route type has this many included drives.
MIN_PER_PANEL = 2

PANEL_ORDER = (TO_WORK, HOME_DINNER, HOME_NIGHT)
PANEL_TITLE = {
    TO_WORK: "To work",
    HOME_DINNER: "Home at dinner",
    HOME_NIGHT: "Home at night",
}

PROGRESS_EVERY = 100
_WORKER_EVENT_MOD = None


@dataclass(frozen=True)
class DriveProfile:
    """One drive. Counts are per bin. Distances are meters from first movement."""

    sample_counts: tuple[int, ...]
    engaged_counts: tuple[int, ...]
    disengage_m: tuple[float, ...]

    @property
    def has_samples(self) -> bool:
        return sum(self.sample_counts) > 0


@dataclass(frozen=True)
class RoutePanel:
    kind: str
    title: str
    n: int
    fractions: tuple[float | None, ...]
    disengage_m: tuple[float, ...]


@dataclass(frozen=True)
class BranchChart:
    """One commute branch. Panels with no contributing drives are omitted."""

    panels: tuple[RoutePanel, ...]


@dataclass
class EngagementFillStats:
    updated: int = 0
    empty: int = 0
    skipped_current: int = 0
    skipped_missing: int = 0
    failed: int = 0


@dataclass(frozen=True)
class _EngagementJob:
    qlog_dir: str
    route_name: str
    dongle_id: str
    maxqlog: int | None


@dataclass(frozen=True)
class _EngagementOutcome:
    route_name: str
    status: str
    sample_counts: tuple[int, ...] = ()
    engaged_counts: tuple[int, ...] = ()
    disengage_m: tuple[float, ...] = ()


def bin_index(distance_m: float) -> int:
    """Bin for a distance in meters. The last bin holds the safety cap."""
    if distance_m <= 0 or not math.isfinite(distance_m):
        return 0
    index = int(distance_m // BIN_M)
    if index >= MAX_BINS:
        return MAX_BINS - 1
    return index


def is_legacy_lump(row: EngagementRow) -> bool:
    """Version 1 stored 50 bins and put every sample past 9.8 km in the last."""
    return row.profile_version <= LEGACY_VERSION and len(row.sample_counts) == N_BINS


def profile_from_streams(
    enabled: Sequence[EnabledSample],
    motion: Sequence[MotionSample],
) -> DriveProfile:
    """Bin speed samples and record engaged→off transitions while moving.

    ``enabled`` must already be the chosen source (selfdriveState, else
    controlsState). ``motion`` is ``carState.vEgo``. Samples before the
    first positive speed are ignored. A stopped sample after that still
    counts in its bin. A disengagement counts only while speed is positive
    and the 5 s gap rule still holds. Bins cover the drive. The array
    stops at the last sample, unless the distance hits the safety cap.
    """
    track = _motion_track(motion)
    flags = _flags_at(enabled, [point[0] for point in track])
    placed: list[tuple[int, bool]] = []
    last = 0
    for (_t_ns, _speed, distance), flag in zip(track, flags):
        index = bin_index(distance)
        placed.append((index, flag))
        if index > last:
            last = index
    width = 0 if not placed else last + 1
    samples = [0] * width
    engaged_n = [0] * width
    for index, flag in placed:
        samples[index] += 1
        if flag:
            engaged_n[index] += 1
    disengages = _disengage_distances(enabled, track)
    return DriveProfile(tuple(samples), tuple(engaged_n), tuple(disengages))


def chart_bin_counts(rows: Sequence[EngagementRow]) -> tuple[list[int], list[int]]:
    """Sum bins for a chart. A version-1 lump is not mixed into a longer line.

    When every profile is the old 50-bin shape, the last bin stays.
    When a longer profile is present, that lump is left out so it does
    not spike the 9.8 km step.
    """
    usable = [row for row in rows if row.sample_counts and sum(row.sample_counts) > 0]
    longer = any(not is_legacy_lump(row) and len(row.sample_counts) > N_BINS for row in usable)
    samples: list[int] = []
    engaged: list[int] = []
    for row in usable:
        counts = row.sample_counts
        flags = row.engaged_counts
        if longer and is_legacy_lump(row):
            counts = counts[: N_BINS - 1]
            flags = flags[: N_BINS - 1]
        _add_bin_counts(samples, counts)
        _add_bin_counts(engaged, flags)
    return samples, engaged


def _add_bin_counts(into: list[int], values: Sequence[int]) -> None:
    for index, value in enumerate(values):
        if len(into) <= index:
            into.extend([0] * (index + 1 - len(into)))
        into[index] += int(value)


def build_branch_chart(
    drives: Sequence[DriveRow],
    *,
    profiles: Mapping[str, EngagementRow],
    places: Places | None,
    endpoints_by_route: Mapping[str, RouteEndpoints],
    hints: Mapping[str, tuple[float, float]],
    display_tz: str,
    min_duration_s: float = MIN_DURATION_S,
    min_engaged_s: float = 0.0,
) -> BranchChart | None:
    """Chart for one commute group, or None when no panel has enough drives.

    ``drives`` are that group's commute drives. The include rule is applied
    here, so a short or never-engaged drive does not count. Direction uses
    the same home/work check as the commute cascade, including a previous-end
    hint. The page does not receive the coordinates.

    Each panel stands alone. It is kept when that route type has at least
    two included drives and at least one qlog profile. To work is every
    work-bound drive. Home before 20:00 local is dinner. At 20:00 or later
    is night.
    """
    if places is None:
        return None
    included = [
        drive
        for drive in drives
        if qualifies(drive, min_duration_s=min_duration_s, min_engaged_s=min_engaged_s)
    ]
    by_kind: dict[str, list[DriveRow]] = {kind: [] for kind in PANEL_ORDER}
    for drive in included:
        direction = commute_direction(
            drive,
            places=places,
            endpoints=endpoints_by_route.get(drive.route_name),
            hint_start=hints.get(drive.route_name),
        )
        kind = route_kind(drive, direction, display_tz)
        if kind is not None:
            by_kind[kind].append(drive)
    panels: list[RoutePanel] = []
    for kind in PANEL_ORDER:
        members = by_kind[kind]
        if len(members) < MIN_PER_PANEL:
            continue
        panel = _panel(kind, members, profiles)
        if panel is not None:
            panels.append(panel)
    if not panels:
        return None
    return BranchChart(tuple(panels))


def chart_payload(chart: BranchChart) -> dict:
    """JSON-ready numbers. Distances are kilometers. No coordinates."""
    return {
        "binKm": BIN_M / 1000.0,
        "capKm": CAP_M / 1000.0,
        "panels": [
            {
                "title": panel.title,
                "n": panel.n,
                "y": [None if value is None else round(value, 4) for value in panel.fractions],
                "ticks": [round(meters / 1000.0, 3) for meters in panel.disengage_m],
            }
            for panel in chart.panels
        ],
    }


def fill_engagement_profiles(
    cache: Cache,
    qlog_dir: Path,
    event_mod=None,
    *,
    jobs: int = 1,
    openpilot_path: Path | None = None,
    cereal_path: Path | None = None,
    only_missing: bool = False,
) -> EngagementFillStats:
    """Fill ``route_engagement`` from qlogs already on disk.

    Skips a route that already has this profile version and bin size.
    ``only_missing`` also skips an older version. Nightly uses that so
    it does not re-read every qlog. ``backfill-engagement`` leaves it
    false and rebuilds every older row. A missing qlog is left with no
    row, so a later sync can still be read. Writes update one route in
    place. Does not download, and does not delete the cache, a drive
    row, or a qlog. Safe to stop and run again. Sqlite writes stay in
    this process.
    """
    if event_mod is None and jobs <= 1:
        event_mod = load_event_module(openpilot_path, cereal_path, quiet=True)
    stats = EngagementFillStats()
    pending: list[DriveRow] = []
    for row in list(cache.iter_drives()):
        stored = cache.get_engagement(row.route_name)
        if only_missing and stored is not None:
            stats.skipped_current += 1
            continue
        if _stored_current(stored):
            stats.skipped_current += 1
            continue
        pending.append(row)
    jobs_n = max(1, int(jobs or 1))
    log.info(
        "backfill-engagement to_read=%d jobs=%d skipped_current=%d",
        len(pending),
        jobs_n,
        stats.skipped_current,
    )

    def on_outcome(outcome: _EngagementOutcome) -> None:
        if outcome.status == "missing":
            stats.skipped_missing += 1
            return
        if outcome.status not in ("ok", "empty"):
            stats.failed += 1
            return
        cache.save_engagement(
            outcome.route_name,
            profile_version=PROFILE_VERSION,
            bin_m=int(BIN_M),
            sample_counts=outcome.sample_counts,
            engaged_counts=outcome.engaged_counts,
            disengage_m=outcome.disengage_m,
        )
        cache.commit()
        if outcome.status == "empty":
            stats.empty += 1
        else:
            stats.updated += 1

    _map_profiles(
        [
            _EngagementJob(
                qlog_dir=str(qlog_dir),
                route_name=row.route_name,
                dongle_id=row.dongle_id,
                maxqlog=row.maxqlog,
            )
            for row in pending
        ],
        jobs=jobs_n,
        event_mod=event_mod,
        openpilot_path=openpilot_path,
        cereal_path=cereal_path,
        on_outcome=on_outcome,
    )
    log.info(
        "backfill-engagement updated=%d empty=%d skipped_current=%d "
        "skipped_missing=%d failed=%d",
        stats.updated,
        stats.empty,
        stats.skipped_current,
        stats.skipped_missing,
        stats.failed,
    )
    return stats


def _stored_current(row: EngagementRow | None) -> bool:
    if row is None:
        return False
    return (
        row.profile_version >= PROFILE_VERSION
        and row.bin_m == int(BIN_M)
        and len(row.sample_counts) == len(row.engaged_counts)
    )


def _panel(
    kind: str,
    drives: Sequence[DriveRow],
    profiles: Mapping[str, EngagementRow],
) -> RoutePanel | None:
    samples = [0] * N_BINS
    engaged = [0] * N_BINS
    ticks: list[float] = []
    n = 0
    for drive in drives:
        row = profiles.get(drive.route_name)
        if row is None or not row.sample_counts:
            continue
        if sum(row.sample_counts) <= 0:
            continue
        n += 1
        # The commute chart stays on the first 10 km. A longer profile
        # contributes its first bins. A version-1 lump stays in bin 49.
        limit = min(len(row.sample_counts), N_BINS)
        for index in range(limit):
            samples[index] += int(row.sample_counts[index])
            if index < len(row.engaged_counts):
                engaged[index] += int(row.engaged_counts[index])
        ticks.extend(float(item) for item in row.disengage_m)
    if n == 0:
        return None
    fractions: list[float | None] = []
    for index in range(N_BINS):
        if samples[index] <= 0:
            fractions.append(None)
        else:
            fractions.append(engaged[index] / samples[index])
    ticks.sort()
    return RoutePanel(
        kind=kind,
        title=PANEL_TITLE[kind],
        n=n,
        fractions=tuple(fractions),
        disengage_m=tuple(ticks),
    )


def _motion_track(motion: Sequence[MotionSample]) -> list[tuple[int, float, float]]:
    """``(time_ns, v_ego_m_s, distance_m)`` from the first positive speed.

    Distance advances only on the same intervals ``integrate_speed_miles``
    accepts: ``0 < dt <= MAX_GAP_S`` and speed at the start of the interval
    above 0. Parked samples before the first movement are dropped. Parked
    samples after it stay, at the distance already covered.
    """
    ordered = sorted(
        (
            (int(sample.log_mono_ns), float(sample.v_ego_ms))
            for sample in motion
            if sample.v_ego_ms is not None and math.isfinite(sample.v_ego_ms)
        ),
        key=lambda item: item[0],
    )
    track: list[tuple[int, float, float]] = []
    started = False
    distance = 0.0
    prev_t = 0
    prev_v = 0.0
    for t_ns, speed in ordered:
        if not started:
            if speed <= 0:
                continue
            started = True
            distance = 0.0
            prev_t = t_ns
            prev_v = speed
            track.append((t_ns, speed, 0.0))
            continue
        dt = (t_ns - prev_t) / NS
        if 0 < dt <= MAX_GAP_S and prev_v > 0:
            distance += prev_v * dt
        prev_t = t_ns
        prev_v = speed
        track.append((t_ns, speed, distance))
    return track


def _flags_at(enabled: Sequence[EnabledSample], times_ns: Sequence[int]) -> list[bool]:
    """Engaged flag in effect at each time. A sample at that time counts."""
    ordered = sorted(enabled, key=lambda sample: sample.log_mono_ns)
    flags: list[bool] = []
    index = 0
    flag = False
    for t_ns in times_ns:
        while index < len(ordered) and ordered[index].log_mono_ns <= t_ns:
            flag = bool(ordered[index].enabled)
            index += 1
        flags.append(flag)
    return flags


def _disengage_distances(
    enabled: Sequence[EnabledSample],
    track: Sequence[tuple[int, float, float]],
) -> tuple[float, ...]:
    ordered = sorted(enabled, key=lambda sample: sample.log_mono_ns)
    prev = False
    found: list[float] = []
    for sample in ordered:
        flag = bool(sample.enabled)
        if prev and not flag:
            distance = _distance_at(track, int(sample.log_mono_ns))
            if distance is not None:
                found.append(distance)
        prev = flag
    return tuple(found)


def _distance_at(track: Sequence[tuple[int, float, float]], t_ns: int) -> float | None:
    """Meters at ``t_ns`` if the car is moving and the gap rule holds.

    None before first movement, while stopped, or inside a gap longer
    than 5 s. After the last sample, extrapolate at most 5 s.
    """
    if not track or t_ns < track[0][0]:
        return None
    lo = 0
    hi = len(track) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if track[mid][0] <= t_ns:
            lo = mid
        else:
            hi = mid - 1
    t_i, v_i, d_i = track[lo]
    if t_ns == t_i:
        return d_i if v_i > 0 else None
    if v_i <= 0:
        return None
    dt_s = (t_ns - t_i) / NS
    if dt_s <= 0 or dt_s > MAX_GAP_S:
        return None
    if lo + 1 < len(track):
        gap = (track[lo + 1][0] - t_i) / NS
        if not (0 < gap <= MAX_GAP_S):
            return None
    return d_i + v_i * dt_s


def _profile_job(job: _EngagementJob, event_mod=None) -> _EngagementOutcome:
    """Disk plus the profile. Picklable. Does not open sqlite."""
    mod = event_mod if event_mod is not None else _WORKER_EVENT_MOD
    try:
        blobs = load_route_qlogs(
            Path(job.qlog_dir),
            route_name=job.route_name,
            dongle_id=job.dongle_id,
            maxqlog=job.maxqlog,
        )
    except Exception as exc:
        log.warning("engagement read failed: %s", exc)
        return _EngagementOutcome(job.route_name, "failed")
    if blobs is None:
        return _EngagementOutcome(job.route_name, "missing")
    try:
        result = extract_engaged_time_from_qlogs(blobs, mod)
    except Exception as exc:
        log.warning("engagement profile failed: %s", exc)
        return _EngagementOutcome(job.route_name, "failed")
    samples = tuple(result.engagement_samples)
    engaged = tuple(result.engagement_engaged)
    status = "ok" if sum(samples) > 0 else "empty"
    return _EngagementOutcome(
        job.route_name,
        status,
        samples,
        engaged,
        tuple(result.engagement_disengage_m),
    )


def _init_engagement_worker(
    openpilot_path: str | None,
    cereal_path: str | None,
    log_level: int,
) -> None:
    global _WORKER_EVENT_MOD
    logging.basicConfig(level=log_level, format="%(asctime)s %(levelname)s %(message)s")
    _WORKER_EVENT_MOD = load_event_module(
        Path(openpilot_path) if openpilot_path else None,
        Path(cereal_path) if cereal_path else None,
        quiet=True,
    )


def _map_profiles(
    work: list[_EngagementJob],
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

    def take(outcome: _EngagementOutcome) -> None:
        nonlocal done
        on_outcome(outcome)
        done += 1
        if done == total or done % PROGRESS_EVERY == 0:
            log.info("backfill-engagement done=%d/%d", done, total)

    if jobs <= 1:
        for job in work:
            take(_profile_job(job, event_mod))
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
        initializer=_init_engagement_worker,
        initargs=initargs,
    ) as pool:
        for job in work:
            future_jobs[pool.submit(_profile_job, job)] = job
        for fut in as_completed(future_jobs):
            job = future_jobs[fut]
            try:
                outcome = fut.result()
            except Exception as exc:
                log.warning("engagement worker failed: %s", exc)
                outcome = _EngagementOutcome(job.route_name, "failed")
            take(outcome)
