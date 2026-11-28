"""Commute split.

GPS is the primary check when a places file is loaded. The route-id file
is the fallback for a drive with no usable start/end fix, and the only
check when that places file is missing or refused.

One drive is one route. Routes are not joined.

Default route-id path is ``~/.config/op-usage/commute_routes.txt``.
Override with ``OP_USAGE_COMMUTE_ROUTES``. One route id per line. The file
stays outside git (same idea as credentials.env).

Missing route file and no places file → the site stays one table.
Empty route file and no places file → an empty commute section, then
every other drive.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from op_usage import MIN_DURATION_S, MIN_MILES
from op_usage.aggregate import qualifies
from op_usage.cache import DriveRow, RouteEndpoints
from op_usage.places import Places, is_commute_endpoints

# Comma fullname is "{dongle_id}|{route_id}". A chained name may list several
# ids separated by "|", commas, or whitespace.
_CHUNK = re.compile(r"[\s,]+")


def load_commute_route_ids(path: Path) -> set[str] | None:
    """Route ids from ``path``, or None if that file does not exist.

    Blank lines and ``#`` comments are ignored. Ids are matched
    case-insensitively. An existing file with no ids returns an empty set,
    which is not the same as a missing file.
    """
    if not path.is_file():
        return None
    ids: set[str] = set()
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        ids.add(line.casefold())
    return ids


def route_name_parts(route_name: str) -> set[str]:
    """Pieces of a stored route name that a commute file may list.

    The whole string is included, plus each ``|`` / comma / whitespace piece.
    A drive is commute when any piece is in the file, so ``dongle|route_id``
    matches a line of ``route_id``, and a chained name matches if any of its
    ids is listed.
    """
    name = route_name.strip()
    if not name:
        return set()
    parts = {name}
    for chunk in _CHUNK.split(name):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts.add(chunk)
        for piece in chunk.split("|"):
            piece = piece.strip()
            if piece:
                parts.add(piece)
    return parts


def is_commute_route(route_name: str, route_ids: set[str]) -> bool:
    """True when any route-name part is in ``route_ids`` (case-insensitive)."""
    if not route_ids or not route_name.strip():
        return False
    folded = {route_id.casefold() for route_id in route_ids}
    return any(part.casefold() in folded for part in route_name_parts(route_name))


def partition_drives(
    drives: list[DriveRow],
    route_ids: set[str],
) -> tuple[list[DriveRow], list[DriveRow]]:
    """Split drives into (commute, non-commute). Every drive is in exactly one."""
    commute: list[DriveRow] = []
    other: list[DriveRow] = []
    for drive in drives:
        if is_commute_route(drive.route_name, route_ids):
            commute.append(drive)
        else:
            other.append(drive)
    return commute, other


def is_commute_drive(
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    route_ids: set[str],
) -> bool:
    """GPS when both ends exist. Otherwise the route-id list.

    ``places is None`` always uses the list, even if a fix is cached.
    """
    if places is not None and endpoints is not None and endpoints.usable:
        return is_commute_endpoints(
            float(endpoints.start_lat),
            float(endpoints.start_lon),
            float(endpoints.end_lat),
            float(endpoints.end_lon),
            places,
        )
    return is_commute_route(drive.route_name, route_ids)


def partition_by_places(
    drives: list[DriveRow],
    places: Places,
    endpoints_by_route: dict[str, RouteEndpoints],
    route_ids: set[str],
) -> tuple[list[DriveRow], list[DriveRow]]:
    """Split with GPS, falling back to ``route_ids`` when a drive has no fix."""
    commute: list[DriveRow] = []
    other: list[DriveRow] = []
    for drive in drives:
        if is_commute_drive(
            drive,
            places=places,
            endpoints=endpoints_by_route.get(drive.route_name),
            route_ids=route_ids,
        ):
            commute.append(drive)
        else:
            other.append(drive)
    return commute, other


def drop_reasons(drive: DriveRow) -> tuple[str, ...]:
    """Why a drive is left out of every stat. A drive can have more than one."""
    reasons: list[str] = []
    if float(drive.total_drive_time_s) < MIN_DURATION_S:
        reasons.append("under_3_min")
    if float(drive.length_miles) < MIN_MILES:
        reasons.append("under_1_mile")
    if (drive.engaged_time_s or 0.0) <= 0:
        reasons.append("never_engaged")
    return tuple(reasons)


def included_before(drive: DriveRow) -> bool:
    """Old include rule: at least 1 mile and openpilot engaged. No 3-minute cut."""
    if not drive.git_commit or drive.length_miles < MIN_MILES:
        return False
    return (drive.engaged_time_s or 0.0) > 0


class CommuteReport:
    def __init__(self) -> None:
        self.drives = 0
        self.commute_old = 0
        self.commute_new = 0
        self.dropped_under_3_min = 0
        self.dropped_under_1_mile = 0
        self.dropped_never_engaged = 0
        self.dropped = 0
        self.no_gps = 0


def build_commute_report(
    drives: list[DriveRow],
    *,
    places: Places | None,
    endpoints_by_route: dict[str, RouteEndpoints],
    route_ids: set[str],
    since: date | None = None,
    until: date | None = None,
    display_tz: str = "UTC",
) -> CommuteReport:
    """Counts only. Does not return coordinates.

    ``commute_old`` uses the route list and the old include rule.
    ``commute_new`` uses GPS (or the list, when there is no fix or no places
    file) and the new include rule. ``no_gps`` is every drive in the window
    that has no usable cached start and end.
    """
    tz = ZoneInfo(display_tz)
    report = CommuteReport()
    for drive in drives:
        if not _in_window(drive, since, until, tz):
            continue
        report.drives += 1
        ends = endpoints_by_route.get(drive.route_name)
        if ends is None or not ends.usable:
            report.no_gps += 1
        reasons = drop_reasons(drive)
        if reasons:
            report.dropped += 1
        if "under_3_min" in reasons:
            report.dropped_under_3_min += 1
        if "under_1_mile" in reasons:
            report.dropped_under_1_mile += 1
        if "never_engaged" in reasons:
            report.dropped_never_engaged += 1
        if included_before(drive) and is_commute_route(drive.route_name, route_ids):
            report.commute_old += 1
        if qualifies(drive) and is_commute_drive(
            drive,
            places=places,
            endpoints=ends,
            route_ids=route_ids,
        ):
            report.commute_new += 1
    return report


def format_commute_report(
    report: CommuteReport,
    *,
    since: date | None = None,
    until: date | None = None,
) -> str:
    """One count per line. No coordinates."""
    lines: list[str] = []
    if since is not None:
        lines.append(f"since={since.isoformat()}")
    if until is not None:
        lines.append(f"until={until.isoformat()}")
    lines.extend(
        (
            f"drives={report.drives}",
            f"commute_old={report.commute_old}",
            f"commute_new={report.commute_new}",
            f"dropped_under_3_min={report.dropped_under_3_min}",
            f"dropped_under_1_mile={report.dropped_under_1_mile}",
            f"dropped_never_engaged={report.dropped_never_engaged}",
            f"dropped={report.dropped}",
            f"no_gps={report.no_gps}",
        )
    )
    return "\n".join(lines) + "\n"


def _in_window(drive: DriveRow, since: date | None, until: date | None, tz: ZoneInfo) -> bool:
    if since is None and until is None:
        return True
    local = datetime.fromtimestamp(drive.start_time_utc_ms / 1000, tz=timezone.utc).astimezone(tz).date()
    if since is not None and local < since:
        return False
    if until is not None and local > until:
        return False
    return True
