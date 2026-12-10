"""Commute split.

GPS is the primary check when a places file is loaded. A drive is a
commute when the first matching rule says so:

1. Both ends exist and one is inside home and the other inside work.
   Either direction. This is the original zone rule.
2. Otherwise, length is about 6 miles (``drive.miles()``) and the local
   start is within ``COMMUTE_WINDOW_MARGIN_MIN`` of a time in
   ``COMMUTE_WINDOW_TIMES``. Fixes that exist must still look like a
   commute: at least one inside a zone, and the other missing or within
   ``COMMUTE_NEAR_M`` of the opposite place. No fix at all is not a
   contradiction. A contradicting fix blocks this rule only.
3. A missing start can use the previous drive's stored end as a stand-in
   for rules 1 and 2. The stand-in is not written anywhere. See the hint
   constants. It never removes a commute rules 1–2 already accepted, and
   it never chains through a drive whose own end is missing.

The route-id file is the fallback when a drive has no usable start and
end, and the only check when the places file is missing or refused.
The list is not used when both fixes exist. A drive the zone rule calls
a commute stays a commute.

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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from op_usage import MIN_DURATION_S, MIN_MILES
from op_usage.aggregate import qualifies
from op_usage.cache import DriveRow, RouteEndpoints
from op_usage.places import Places, distance_m, is_commute_endpoints, within

# Comma fullname is "{dongle_id}|{route_id}". A chained name may list several
# ids separated by "|", commas, or whitespace.
_CHUNK = re.compile(r"[\s,]+")
# loggerd route id: 8 hex counter, "--", 10-char id. e.g. 000001a3--c20ba54385
_COUNTER = re.compile(r"^([0-9a-fA-F]{8})--")

# Inclusive length band for "about 6 miles". Uses drive.miles() (qlog, else comma).
COMMUTE_MILES_MIN = 5.3
COMMUTE_MILES_MAX = 7.0

# Local start must fall within this many minutes of a window center.
COMMUTE_WINDOW_MARGIN_MIN = 45

# Local clock times (hour, minute) in the display timezone. 1:00 PM, 6:00 PM,
# 6:15 PM, 10:00 PM. The check is circular, so a margin that crosses midnight
# still matches; these particular centers do not cross midnight.
COMMUTE_WINDOW_TIMES = (
    (13, 0),
    (18, 0),
    (18, 15),
    (22, 0),
)

# The non-zone end may sit this far from the opposite place. Inclusive.
COMMUTE_NEAR_M = 1000.0

# Float error on an exact 1000 m edge is well under a millimeter.
_NEAR_SLOP_M = 1e-4

# Previous drive is the one immediately before this one on the same dongle,
# ordered by start time. Equal start times break ties by route name.
# Drives are not skipped. There is no skip count to tune.

# The previous drive must have its own stored end fix. A missing end is
# not filled from an older drive. There is no tune for that: without a
# stored end there is no stand-in point, and an inferred end is never used.

# Hex route counter (the leading 8 digits of the route id) must advance by
# exactly this many. 00000000 then 00000001 passes. A lower counter, including
# a reboot back to 00000000, does not. A larger jump does not.
HINT_COUNTER_STEP = 1

# This start minus the previous end. Several-hour gaps between commutes
# are normal. Negative gaps do not pass.
HINT_MAX_GAP_S = 12 * 60 * 60

# Dry-run sensitivity only. Classification uses HINT_MAX_GAP_S.
HINT_GAP_REPORT_S = (
    ("30m", 30 * 60),
    ("2h", 2 * 60 * 60),
    ("6h", 6 * 60 * 60),
    ("12h", 12 * 60 * 60),
)

_NEW_CASCADE = ("no_fix", "one_end_missing", "near_miss")
_DAY_MINUTES = 24 * 60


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


@dataclass(frozen=True)
class _Decision:
    commute: bool
    basis: str


@dataclass(frozen=True)
class _Prev:
    """Link from a drive to the one immediately before it on the same dongle."""

    gap_ms: int
    counters_ok: bool
    end_lat: float | None
    end_lon: float | None

    @property
    def eligible(self) -> bool:
        """Guardrails 1–3. The gap limit is separate."""
        if not self.counters_ok:
            return False
        return self.end_lat is not None and self.end_lon is not None

    def within_gap(self, seconds: int) -> bool:
        return 0 <= self.gap_ms <= seconds * 1000


def is_commute_drive(
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    route_ids: set[str],
    display_tz: str = "America/Los_Angeles",
    hint_start: tuple[float, float] | None = None,
) -> bool:
    """Zone rule, else distance and time when GPS does not contradict.

    ``places is None`` always uses the route-id list, even if a fix is cached.
    ``hint_start`` is an in-memory stand-in for a missing start. It is not stored.
    """
    return _decide(
        drive,
        places=places,
        endpoints=endpoints,
        route_ids=route_ids,
        display_tz=display_tz,
        hint_start=hint_start,
    ).commute


def partition_by_places(
    drives: list[DriveRow],
    places: Places,
    endpoints_by_route: dict[str, RouteEndpoints],
    route_ids: set[str],
    display_tz: str = "America/Los_Angeles",
) -> tuple[list[DriveRow], list[DriveRow]]:
    """Split with the cascade. A missing start may use the previous end."""
    hints = previous_end_hints(drives, endpoints_by_route)
    commute: list[DriveRow] = []
    other: list[DriveRow] = []
    for drive in drives:
        if is_commute_drive(
            drive,
            places=places,
            endpoints=endpoints_by_route.get(drive.route_name),
            route_ids=route_ids,
            display_tz=display_tz,
            hint_start=hints.get(drive.route_name),
        ):
            commute.append(drive)
        else:
            other.append(drive)
    return commute, other


def previous_end_hints(
    drives: Sequence[DriveRow],
    endpoints_by_route: Mapping[str, RouteEndpoints],
) -> dict[str, tuple[float, float]]:
    """Stand-in starts for drives with no start fix. Nothing is stored.

    The point is the previous drive's stored end, when the guardrails and
    the default gap all pass. Drives that already have a start are omitted.
    """
    out: dict[str, tuple[float, float]] = {}
    for name, prev in _previous_index(drives, endpoints_by_route).items():
        if _has_start(endpoints_by_route.get(name)):
            continue
        point = _hint_point(prev)
        if point is not None:
            out[name] = point
    return out


TO_WORK = "to_work"
TO_HOME = "to_home"
# Local start hour. Before this is dinner (~6 PM). At or after is night (~10 PM).
HOME_SPLIT_HOUR = 20
HOME_DINNER = "home_dinner"
HOME_NIGHT = "home_night"


def commute_direction(
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    hint_start: tuple[float, float] | None = None,
) -> str | None:
    """``to_work`` or ``to_home``. None when the ends do not say.

    Same zone and near-place checks as the commute cascade. A missing
    start can use ``hint_start``. That point is not stored. One fix is
    not enough. No places file means no direction.
    """
    if places is None:
        return None
    if _has_start(endpoints):
        hint_start = None
    ends = endpoints
    if hint_start is not None:
        ends = _with_start(endpoints, drive.route_name, hint_start)
    start, end = _fixes(ends)
    if start is None or end is None:
        return None
    start_role = _place_role(start[0], start[1], places)
    end_role = _place_role(end[0], end[1], places)
    if start_role == "home" and end_role == "work":
        return TO_WORK
    if start_role == "work" and end_role == "home":
        return TO_HOME
    return None


def route_kind(drive: DriveRow, direction: str | None, display_tz: str) -> str | None:
    """Panel id for one commute drive. None when the direction is unknown.

    Every work-bound drive is ``to_work``, including the return after dinner.
    A home drive that starts before 20:00 local is ``home_dinner``.
    At 20:00 or later it is ``home_night``.
    """
    if direction == TO_WORK:
        return TO_WORK
    if direction != TO_HOME:
        return None
    local = _local_start(drive, ZoneInfo(display_tz))
    if local.hour >= HOME_SPLIT_HOUR:
        return HOME_NIGHT
    return HOME_DINNER


def _place_role(lat: float, lon: float, places: Places) -> str | None:
    """``home``, ``work``, or None when the point matches both or neither.

    Inside a zone wins. Outside both zones, within the near distance of
    exactly one place still counts. That is the near-miss commute case.
    """
    home, work = _zone_flags(lat, lon, places)
    if home and not work:
        return "home"
    if work and not home:
        return "work"
    if home and work:
        return None
    near_home = _near_place(lat, lon, places.home.latitude, places.home.longitude)
    near_work = _near_place(lat, lon, places.work.latitude, places.work.longitude)
    if near_home and not near_work:
        return "home"
    if near_work and not near_home:
        return "work"
    return None


def drop_reasons(drive: DriveRow) -> tuple[str, ...]:
    """Why a drive is left out of every stat. A drive can have more than one."""
    reasons: list[str] = []
    if float(drive.total_drive_time_s) < MIN_DURATION_S:
        reasons.append("under_3_min")
    if drive.miles() < MIN_MILES:
        reasons.append("under_1_mile")
    if (drive.engaged_time_s or 0.0) <= 0:
        reasons.append("never_engaged")
    return tuple(reasons)


def included_before(drive: DriveRow) -> bool:
    """Old include rule: at least 1 mile and openpilot engaged. No 3-minute cut."""
    if not drive.git_commit or drive.miles() < MIN_MILES:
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
        self.cascade_unchanged = 0
        self.cascade_new_no_fix = 0
        self.cascade_new_one_end_missing = 0
        self.cascade_new_near_miss = 0
        self.cascade_rejected = 0
        self.cascade_lines: list[str] = []
        self.hint_no_start = 0
        self.hint_eligible = 0
        self.hint_gap = {label: 0 for label, _seconds in HINT_GAP_REPORT_S}
        self.hint_gap_any = 0
        self.hint_in_zone = 0
        self.hint_only = 0
        self.hint_zone = 0
        self.hint_lines: list[str] = []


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
    """Counts only. Does not return coordinates and does not write.

    ``commute_old`` uses the route list and the old include rule.
    ``commute_new`` uses the cascade, including a previous-end hint, and
    the new include rule. ``no_gps`` is every drive in the window that has
    no usable cached start and end.

    Cascade counts ignore the hint. ``cascade_unchanged`` plus the three
    ``cascade_new_*`` counts plus ``cascade_rejected`` is ``drives``.
    The hint section counts qualifying drives in the same date window
    (the 3-minute, 1-mile, and engaged cuts).
    """
    tz = ZoneInfo(display_tz)
    index = _previous_index(drives, endpoints_by_route)
    report = CommuteReport()
    cascade_rows: list[tuple[int, str, DriveRow]] = []
    hint_rows: list[tuple[int, str, DriveRow]] = []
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

        base = _cascade(
            drive,
            places=places,
            endpoints=ends,
            route_ids=route_ids,
            display_tz=display_tz,
        )
        prev = index.get(drive.route_name)
        hint = None if _has_start(ends) else _hint_point(prev)
        final = _apply_hint(
            base,
            drive,
            places=places,
            endpoints=ends,
            route_ids=route_ids,
            display_tz=display_tz,
            hint_start=hint,
        )
        if qualifies(drive) and final.commute:
            report.commute_new += 1
        _tally_cascade(report, base.basis)
        if base.basis in _NEW_CASCADE:
            cascade_rows.append((drive.start_time_utc_ms, base.basis, drive))

        if qualifies(drive) and not _has_start(ends):
            report.hint_no_start += 1
            if prev is not None and prev.eligible:
                report.hint_eligible += 1
                report.hint_gap_any += 1
                for label, seconds in HINT_GAP_REPORT_S:
                    if prev.within_gap(seconds):
                        report.hint_gap[label] += 1
                if (
                    places is not None
                    and prev.within_gap(HINT_MAX_GAP_S)
                    and prev.end_lat is not None
                    and prev.end_lon is not None
                    and _in_either_zone(prev.end_lat, prev.end_lon, places)
                ):
                    report.hint_in_zone += 1
        if qualifies(drive) and final.basis.startswith("hint_"):
            report.hint_only += 1
            if final.basis == "hint_zone":
                report.hint_zone += 1
            hint_rows.append((drive.start_time_utc_ms, final.basis, drive))

    report.cascade_lines = _lines(cascade_rows, tz)
    report.hint_lines = _lines(hint_rows, tz)
    return report


def format_commute_report(
    report: CommuteReport,
    *,
    since: date | None = None,
    until: date | None = None,
) -> str:
    """Counts, then one line per newly classified drive. No coordinates."""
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
            f"cascade_unchanged={report.cascade_unchanged}",
            f"cascade_new_no_fix={report.cascade_new_no_fix}",
            f"cascade_new_one_end_missing={report.cascade_new_one_end_missing}",
            f"cascade_new_near_miss={report.cascade_new_near_miss}",
            f"cascade_rejected={report.cascade_rejected}",
        )
    )
    lines.extend(report.cascade_lines)
    lines.append(f"hint_no_start={report.hint_no_start}")
    lines.append(f"hint_eligible={report.hint_eligible}")
    for label, _seconds in HINT_GAP_REPORT_S:
        lines.append(f"hint_gap_{label}={report.hint_gap[label]}")
    lines.extend(
        (
            f"hint_gap_any={report.hint_gap_any}",
            f"hint_in_zone={report.hint_in_zone}",
            f"hint_only={report.hint_only}",
            f"hint_zone={report.hint_zone}",
        )
    )
    lines.extend(report.hint_lines)
    return "\n".join(lines) + "\n"


def _decide(
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    route_ids: set[str],
    display_tz: str,
    hint_start: tuple[float, float] | None,
) -> _Decision:
    base = _cascade(
        drive,
        places=places,
        endpoints=endpoints,
        route_ids=route_ids,
        display_tz=display_tz,
    )
    if _has_start(endpoints):
        hint_start = None
    return _apply_hint(
        base,
        drive,
        places=places,
        endpoints=endpoints,
        route_ids=route_ids,
        display_tz=display_tz,
        hint_start=hint_start,
    )


def _apply_hint(
    base: _Decision,
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    route_ids: set[str],
    display_tz: str,
    hint_start: tuple[float, float] | None,
) -> _Decision:
    """Hint can add a commute. It does not take one away."""
    if base.commute or hint_start is None or places is None:
        return base
    hinted = _cascade(
        drive,
        places=places,
        endpoints=_with_start(endpoints, drive.route_name, hint_start),
        route_ids=route_ids,
        display_tz=display_tz,
    )
    if not hinted.commute:
        return base
    if hinted.basis == "zone":
        return _Decision(True, "hint_zone")
    return _Decision(True, "hint_" + hinted.basis)


def _cascade(
    drive: DriveRow,
    *,
    places: Places | None,
    endpoints: RouteEndpoints | None,
    route_ids: set[str],
    display_tz: str,
) -> _Decision:
    if places is None:
        hit = is_commute_route(drive.route_name, route_ids)
        return _Decision(hit, "route_list" if hit else "none")
    start, end = _fixes(endpoints)
    if _zone_pair(start, end, places):
        return _Decision(True, "zone")
    usable = start is not None and end is not None
    if not usable and is_commute_route(drive.route_name, route_ids):
        return _Decision(True, "route_list")
    if not _miles_ok(drive) or not _time_ok(drive, display_tz):
        return _Decision(False, "none")
    basis = _gps_basis(start, end, places)
    if basis == "contradiction":
        return _Decision(False, "contradiction")
    return _Decision(True, basis)


def _tally_cascade(report: CommuteReport, basis: str) -> None:
    if basis == "no_fix":
        report.cascade_new_no_fix += 1
    elif basis == "one_end_missing":
        report.cascade_new_one_end_missing += 1
    elif basis == "near_miss":
        report.cascade_new_near_miss += 1
    elif basis == "contradiction":
        report.cascade_rejected += 1
    else:
        report.cascade_unchanged += 1


def _lines(rows: list[tuple[int, str, DriveRow]], tz: ZoneInfo) -> list[str]:
    rows.sort(key=lambda item: (item[0], item[1]))
    return [_drive_line(drive, reason, tz) for _ms, reason, drive in rows]


def _drive_line(drive: DriveRow, reason: str, tz: ZoneInfo) -> str:
    local = _local_start(drive, tz)
    return f"{local:%Y-%m-%d %H:%M} {drive.miles():.1f} {reason}"


def _miles_ok(drive: DriveRow) -> bool:
    miles = drive.miles()
    return COMMUTE_MILES_MIN <= miles <= COMMUTE_MILES_MAX


def _time_ok(drive: DriveRow, display_tz: str) -> bool:
    local = _local_start(drive, ZoneInfo(display_tz))
    now = (
        local.hour * 60
        + local.minute
        + local.second / 60.0
        + local.microsecond / 60_000_000.0
    )
    for hour, minute in COMMUTE_WINDOW_TIMES:
        center = hour * 60 + minute
        delta = abs(now - center)
        if delta > _DAY_MINUTES / 2:
            delta = _DAY_MINUTES - delta
        if delta <= COMMUTE_WINDOW_MARGIN_MIN:
            return True
    return False


def _local_start(drive: DriveRow, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(drive.start_time_utc_ms / 1000, tz=timezone.utc).astimezone(tz)


def _fixes(
    endpoints: RouteEndpoints | None,
) -> tuple[tuple[float, float] | None, tuple[float, float] | None]:
    if endpoints is None:
        return None, None
    start = _point(endpoints.start_lat, endpoints.start_lon)
    end = _point(endpoints.end_lat, endpoints.end_lon)
    return start, end


def _point(lat: float | None, lon: float | None) -> tuple[float, float] | None:
    if lat is None or lon is None:
        return None
    return (float(lat), float(lon))


def _has_start(endpoints: RouteEndpoints | None) -> bool:
    return _fixes(endpoints)[0] is not None


def _zone_pair(
    start: tuple[float, float] | None,
    end: tuple[float, float] | None,
    places: Places,
) -> bool:
    if start is None or end is None:
        return False
    return is_commute_endpoints(start[0], start[1], end[0], end[1], places)


def _zone_flags(lat: float, lon: float, places: Places) -> tuple[bool, bool]:
    return within(lat, lon, places.home), within(lat, lon, places.work)


def _in_either_zone(lat: float, lon: float, places: Places) -> bool:
    home, work = _zone_flags(lat, lon, places)
    return home or work


def _near_place(lat: float, lon: float, place_lat: float, place_lon: float) -> bool:
    return distance_m(lat, lon, place_lat, place_lon) <= COMMUTE_NEAR_M + _NEAR_SLOP_M


def _opposite_near(home: bool, work: bool, lat: float, lon: float, places: Places) -> bool:
    if home and _near_place(lat, lon, places.work.latitude, places.work.longitude):
        return True
    if work and _near_place(lat, lon, places.home.latitude, places.home.longitude):
        return True
    return False


def _gps_basis(
    start: tuple[float, float] | None,
    end: tuple[float, float] | None,
    places: Places,
) -> str:
    """Step 3 after the zone rule has already failed. ``contradiction`` blocks."""
    if start is None and end is None:
        return "no_fix"
    if start is None or end is None:
        only = start if start is not None else end
        assert only is not None
        if _in_either_zone(only[0], only[1], places):
            return "one_end_missing"
        return "contradiction"
    s_home, s_work = _zone_flags(start[0], start[1], places)
    e_home, e_work = _zone_flags(end[0], end[1], places)
    if not (s_home or s_work or e_home or e_work):
        return "contradiction"
    ok = False
    if (s_home or s_work) and _opposite_near(s_home, s_work, end[0], end[1], places):
        ok = True
    if (e_home or e_work) and _opposite_near(e_home, e_work, start[0], start[1], places):
        ok = True
    if not ok:
        return "contradiction"
    return "near_miss"


def _with_start(
    endpoints: RouteEndpoints | None,
    route_name: str,
    start: tuple[float, float],
) -> RouteEndpoints:
    """In-memory copy. The cache row is not changed."""
    end_lat = None if endpoints is None else endpoints.end_lat
    end_lon = None if endpoints is None else endpoints.end_lon
    version = None if endpoints is None else endpoints.reader_version
    return RouteEndpoints(route_name, start[0], start[1], end_lat, end_lon, version)


def _hint_point(prev: _Prev | None) -> tuple[float, float] | None:
    if prev is None or not prev.eligible or not prev.within_gap(HINT_MAX_GAP_S):
        return None
    if prev.end_lat is None or prev.end_lon is None:
        return None
    return (prev.end_lat, prev.end_lon)


def _previous_index(
    drives: Sequence[DriveRow],
    endpoints_by_route: Mapping[str, RouteEndpoints],
) -> dict[str, _Prev]:
    grouped: dict[str, list[DriveRow]] = {}
    for drive in drives:
        grouped.setdefault(drive.dongle_id, []).append(drive)
    out: dict[str, _Prev] = {}
    for rows in grouped.values():
        rows.sort(key=lambda item: (item.start_time_utc_ms, item.route_name))
        for index in range(1, len(rows)):
            prev = rows[index - 1]
            drive = rows[index]
            end = _fixes(endpoints_by_route.get(prev.route_name))[1]
            out[drive.route_name] = _Prev(
                gap_ms=int(drive.start_time_utc_ms) - int(prev.end_time_utc_ms),
                counters_ok=_counters_consecutive(prev.route_name, drive.route_name),
                end_lat=None if end is None else end[0],
                end_lon=None if end is None else end[1],
            )
    return out


def _counters_consecutive(prev_name: str, this_name: str) -> bool:
    prev = _route_counter(prev_name)
    this = _route_counter(this_name)
    if prev is None or this is None:
        return False
    return this == prev + HINT_COUNTER_STEP


def _route_counter(route_name: str) -> int | None:
    route_id = route_name.strip()
    if "|" in route_id:
        route_id = route_id.split("|", 1)[1].strip()
    match = _COUNTER.match(route_id)
    if match is None:
        return None
    return int(match.group(1), 16)


def _in_window(drive: DriveRow, since: date | None, until: date | None, tz: ZoneInfo) -> bool:
    if since is None and until is None:
        return True
    local = datetime.fromtimestamp(drive.start_time_utc_ms / 1000, tz=timezone.utc).astimezone(tz).date()
    if since is not None and local < since:
        return False
    if until is not None and local > until:
        return False
    return True
