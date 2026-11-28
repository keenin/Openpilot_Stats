"""Start and end GPS fixes from local qlogs.

One drive is one route. Nothing stitches routes together.

The start fix is the first valid ``gpsLocationExternal`` in segment 0.
The end fix is the last valid fix in segment ``maxqlog``.
A fix is valid when ``flags`` bit 0 is set or ``hasFix`` is true, and the
coordinates are finite and in range.

Results are cached on the route, including a no-GPS result. A route that
is already cached is not read again. Incomplete qlogs are skipped so a
later sync can fill them.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

from op_usage.cache import Cache, DriveRow
from op_usage.qlog import _iter_events, decompress_qlog, load_event_module
from op_usage.qlog_store import list_local_segments, local_complete, segment_path, split_route_name

log = logging.getLogger(__name__)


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
) -> GpsFillStats:
    """Cache endpoints for routes that do not have a row yet.

    ``route_names`` limits the work. Nightly passes the routes it is already
    parsing. ``None`` walks every drive (the one-time backfill).
    """
    stats = GpsFillStats()
    pending: list[DriveRow] = []
    for drive in cache.iter_drives():
        if route_names is not None and drive.route_name not in route_names:
            continue
        if cache.get_route_endpoints(drive.route_name) is not None:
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
        )
        cache.commit()
        if read.usable:
            stats.with_gps += 1
        else:
            stats.no_gps += 1
    _log_stats(stats)
    return stats


def read_route_endpoints(qlog_dir: Path, drive: DriveRow, event_mod) -> EndpointRead | None:
    """Read the first and last segments. ``None`` when the route is not complete on disk."""
    dongle, route_id = split_route_name(drive.route_name, drive.dongle_id)
    have = list_local_segments(qlog_dir, dongle, route_id)
    if drive.maxqlog is None or not local_complete(have, drive.maxqlog):
        return None
    first_i = 0
    last_i = int(drive.maxqlog)
    first_blob = _read_segment(qlog_dir, dongle, route_id, first_i)
    if first_blob is None:
        return None
    if last_i == first_i:
        start, end = fixes_in_segment(first_blob, event_mod)
    else:
        last_blob = _read_segment(qlog_dir, dongle, route_id, last_i)
        if last_blob is None:
            return None
        start, _end_ignored = fixes_in_segment(first_blob, event_mod)
        _start_ignored, end = fixes_in_segment(last_blob, event_mod)
    return EndpointRead(
        start.lat if start is not None else None,
        start.lon if start is not None else None,
        end.lat if end is not None else None,
        end.lon if end is not None else None,
    )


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


def fix_from_event(event) -> Fix | None:
    try:
        if event.which() != "gpsLocationExternal":
            return None
        return _fix_from_gps(event.gpsLocationExternal)
    except Exception:
        return None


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
