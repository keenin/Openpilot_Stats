"""Start and end GPS fixes from local qlogs.

One drive is one route. Nothing stitches routes together.

The start fix is the first valid ``gpsLocationExternal`` in the first
three segments. The end fix is the last valid fix in the last three.
Scanning stops at the first segment that has a fix. It does not read
every segment.

A fix is valid when ``flags`` bit 0 is set or ``hasFix`` is true, and the
coordinates are finite and in range.

Results are cached on the route, including a no-GPS result. Nightly does
not read a route that already has a row. ``backfill-gps`` re-reads an
older row that still has no usable fix, then writes the new reader
version on that row. It does not delete rows. Incomplete qlogs are
skipped so a later sync can fill them.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from op_usage.cache import Cache, DriveRow, RouteEndpoints
from op_usage.qlog import _iter_events, decompress_qlog, load_event_module
from op_usage.qlog_store import list_local_segments, local_complete, segment_path, split_route_name

log = logging.getLogger(__name__)

# 1 was segment 0 and the last segment only. 2 looks at the first three
# and the last three, so a cold start longer than one segment can still
# classify the commute. Nightly does not re-read old rows for this bump.
ENDPOINT_READER_VERSION = 2
_ENDPOINT_WINDOW = 3
_INCOMPLETE = object()


@dataclass(frozen=True)
class Fix:
    lat: float
    lon: float


@dataclass(frozen=True)
class EndpointRead:
    """A finished read. ``None`` from the reader means the qlogs are not ready."""

    start_lat: float | None
    start_lon: float | None
    end_lat: float | None
    end_lon: float | None

    @property
    def usable(self) -> bool:
        return None not in (self.start_lat, self.start_lon, self.end_lat, self.end_lon)


@dataclass
class GpsFillStats:
    with_gps: int = 0
    no_gps: int = 0
    skipped_cached: int = 0
    skipped_incomplete: int = 0
    failed: int = 0


def fill_gps_cache(
    cache: Cache,
    qlog_dir: Path,
    *,
    route_names: Collection[str] | None = None,
    event_mod=None,
    openpilot_path: Path | None = None,
    cereal_path: Path | None = None,
    refresh_stale: bool = False,
) -> GpsFillStats:
    """Cache endpoints for routes that do not have a row yet.

    ``route_names`` limits the work. Nightly passes the routes it is already
    parsing and leaves ``refresh_stale`` false, so a cached row is not read
    again. ``backfill-gps`` sets ``refresh_stale`` and re-reads an older
    incomplete row (no usable fix, reader version below
    ``ENDPOINT_READER_VERSION``). A row that already has both ends is left
    as stored. Rows are updated in place. Nothing is deleted.
    """
    stats = GpsFillStats()
    pending: list[DriveRow] = []
    for drive in cache.iter_drives():
        if route_names is not None and drive.route_name not in route_names:
            continue
        existing = cache.get_route_endpoints(drive.route_name)
        if existing is not None and not _reread_incomplete(existing, refresh_stale=refresh_stale):
            stats.skipped_cached += 1
            continue
        pending.append(drive)
    if not pending:
        _log_stats(stats)
        return stats
    if event_mod is None:
        event_mod = load_event_module(openpilot_path, cereal_path)
    for drive in pending:
        try:
            read = read_route_endpoints(qlog_dir, drive, event_mod)
        except Exception as exc:
            stats.failed += 1
            log.warning(
                "gps endpoint parse failed for %s (%s)",
                drive.route_name,
                type(exc).__name__,
            )
            continue
        if read is None:
            stats.skipped_incomplete += 1
            continue
        cache.save_route_endpoints(
            drive.route_name,
            start_lat=read.start_lat,
            start_lon=read.start_lon,
            end_lat=read.end_lat,
            end_lon=read.end_lon,
            reader_version=ENDPOINT_READER_VERSION,
        )
        cache.commit()
        if read.usable:
            stats.with_gps += 1
        else:
            stats.no_gps += 1
    _log_stats(stats)
    return stats


def _reread_incomplete(existing: RouteEndpoints, *, refresh_stale: bool) -> bool:
    """True when an explicit backfill should read this row again.

    Usable rows stay stored. Incomplete rows already written by this
    reader stay stored. Older incomplete rows (no version, or a lower
    one) are the only refresh.
    """
    if not refresh_stale or existing.usable:
        return False
    return (existing.reader_version or 0) < ENDPOINT_READER_VERSION


def read_route_endpoints(qlog_dir: Path, drive: DriveRow, event_mod) -> EndpointRead | None:
    """Read the start and end windows. ``None`` when the route is not complete on disk.

    Start is the first valid fix in segments 0..2. End is the last valid
    fix in the last three segments. Each scan stops at the first segment
    that contains a fix.
    """
    dongle, route_id = split_route_name(drive.route_name, drive.dongle_id)
    have = list_local_segments(qlog_dir, dongle, route_id)
    if drive.maxqlog is None or not local_complete(have, drive.maxqlog):
        return None
    last_i = int(drive.maxqlog)
    start = _scan_start(qlog_dir, dongle, route_id, last_i, event_mod)
    if start is _INCOMPLETE:
        return None
    end = _scan_end(qlog_dir, dongle, route_id, last_i, event_mod)
    if end is _INCOMPLETE:
        return None
    return EndpointRead(
        start.lat if isinstance(start, Fix) else None,
        start.lon if isinstance(start, Fix) else None,
        end.lat if isinstance(end, Fix) else None,
        end.lon if isinstance(end, Fix) else None,
    )


def _scan_start(qlog_dir: Path, dongle: str, route_id: str, last_i: int, event_mod):
    """First valid fix in the opening window, None if that window has none."""
    stop = min(_ENDPOINT_WINDOW - 1, last_i)
    for segment in range(0, stop + 1):
        found = _segment_fixes(qlog_dir, dongle, route_id, segment, event_mod)
        if found is _INCOMPLETE:
            return _INCOMPLETE
        first, _last = found
        if first is not None:
            return first
    return None


def _scan_end(qlog_dir: Path, dongle: str, route_id: str, last_i: int, event_mod):
    """Last valid fix in the closing window, None if that window has none."""
    start = max(0, last_i - (_ENDPOINT_WINDOW - 1))
    for segment in range(last_i, start - 1, -1):
        found = _segment_fixes(qlog_dir, dongle, route_id, segment, event_mod)
        if found is _INCOMPLETE:
            return _INCOMPLETE
        _first, last = found
        if last is not None:
            return last
    return None


def _segment_fixes(qlog_dir: Path, dongle: str, route_id: str, segment: int, event_mod):
    blob = _read_segment(qlog_dir, dongle, route_id, segment)
    if blob is None:
        return _INCOMPLETE
    return fixes_in_segment(blob, event_mod)


def fixes_in_segment(blob: bytes, event_mod) -> tuple[Fix | None, Fix | None]:
    """First and last valid fix in one segment, in file order."""
    first: Fix | None = None
    last: Fix | None = None
    for event in _iter_events(decompress_qlog(blob), event_mod):
        fix = fix_from_event(event)
        if fix is None:
            continue
        if first is None:
            first = fix
        last = fix
    return first, last


@dataclass(frozen=True)
class GpsSample:
    """One valid fix plus horizontal accuracy.

    ``accuracy_m`` is None when the log omits it, or the value is 0.
    Zero and blank mean unknown. The caller keeps the fix and uses the
    jump check. A positive value is meters.
    """

    log_mono_ns: int
    lat: float
    lon: float
    accuracy_m: float | None


def sample_from_event(event) -> GpsSample | None:
    """Valid ``gpsLocationExternal``, or None. Same fix rule as ``fix_from_event``."""
    try:
        if event.which() != "gpsLocationExternal":
            return None
        mono = int(event.logMonoTime)
        gps = event.gpsLocationExternal
    except Exception:
        return None
    fix = _fix_from_gps(gps)
    if fix is None:
        return None
    return GpsSample(mono, fix.lat, fix.lon, _accuracy_m(gps))


def fix_from_event(event) -> Fix | None:
    sample = sample_from_event(event)
    if sample is None:
        return None
    return Fix(sample.lat, sample.lon)


def _fix_from_gps(gps) -> Fix | None:
    try:
        lat = float(gps.latitude)
        lon = float(gps.longitude)
    except Exception:
        return None
    if not math.isfinite(lat) or not math.isfinite(lon):
        return None
    if lat < -90.0 or lat > 90.0 or lon < -180.0 or lon > 180.0:
        return None
    flags = 0
    try:
        flags = int(gps.flags)
    except Exception:
        flags = 0
    has_fix = False
    try:
        has_fix = bool(gps.hasFix)
    except Exception:
        has_fix = False
    if not has_fix and (flags & 1) == 0:
        return None
    return Fix(lat, lon)


def _accuracy_m(gps) -> float | None:
    """Positive horizontal accuracy in meters, or None when it is unknown.

    The stub schema calls the field ``horizontalAccuracy``. Cereal calls
    it ``accuracy``. Zero, blank, and non-finite values are unknown.
    """
    for name in ("horizontalAccuracy", "accuracy"):
        try:
            raw = getattr(gps, name)
        except Exception:
            continue
        try:
            number = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(number) or number <= 0.0:
            return None
        return number
    return None


def encode_gps_segment(points: list[tuple[float, float, int, bool]], event_mod=None) -> bytes:
    """Build one bz2 qlog segment. Each point is lat, lon, flags, has_fix.

    Tests only. Coordinates here are synthetic.
    """
    import bz2

    from op_usage.qlog import _load_stub_schema

    if event_mod is None:
        event_mod = _load_stub_schema()
    parts: list[bytes] = []
    for index, (lat, lon, flags, has_fix) in enumerate(points):
        msg = event_mod.new_message()
        msg.logMonoTime = (index + 1) * 1_000_000_000
        gps = msg.init("gpsLocationExternal")
        gps.latitude = float(lat)
        gps.longitude = float(lon)
        gps.flags = int(flags)
        gps.hasFix = bool(has_fix)
        parts.append(msg.to_bytes())
    return bz2.compress(b"".join(parts))


def _read_segment(qlog_dir: Path, dongle: str, route_id: str, segment: int) -> bytes | None:
    path = segment_path(qlog_dir, dongle, route_id, segment)
    if not path.is_file() or path.stat().st_size <= 0:
        return None
    return path.read_bytes()


def _log_stats(stats: GpsFillStats) -> None:
    log.info(
        "gps endpoints: with_gps=%d no_gps=%d skipped_cached=%d skipped_incomplete=%d failed=%d",
        stats.with_gps,
        stats.no_gps,
        stats.skipped_cached,
        stats.skipped_incomplete,
        stats.failed,
    )
