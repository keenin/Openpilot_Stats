"""Dry-run route report. Prints counts. Does not print coordinates.

The text can also be written next to the sqlite cache. It is not copied
into the site and it is not committed.
"""

from __future__ import annotations

import os
import time
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from op_usage.aggregate import denominator_s, qualifies
from op_usage.cache import Assignment, DriveRow
from op_usage.commute import is_commute_drive, previous_end_hints
from op_usage.places import Places, is_commute_endpoints
from op_usage.route_config import RouteConfig
from op_usage.routes import (
    cluster_endpoints,
    display_names,
    home_work_place_ids,
    joined_because_of_zone,
    miles_within_typical,
    route_commit_sums,
    route_exclude_reason,
)
from op_usage.traces import match_traces

_WINDOW_GAP_MIN = 45


def render_route_report(
    cache,
    *,
    cfg: RouteConfig,
    places: Places | None,
    route_ids: set[str],
    display_tz: str,
    since: date | None = None,
    until: date | None = None,
    labels: dict[int, str] | None = None,
) -> str:
    """Build the private report. Does not write the cache or the site."""
    started = time.perf_counter()
    tz = ZoneInfo(display_tz)
    drives = [drive for drive in cache.iter_drives() if _in_window(drive, since, until, tz)]
    drives.sort(key=lambda drive: (drive.start_time_utc_ms, drive.route_name))
    traces = cache.trace_map()
    engagements = cache.engagement_map()
    assignments = cache.assignment_map()
    route_defs = list(cache.route_def_map().values())
    stored_places = cache.place_map()
    label_map = labels or {}
    home_id, work_id = home_work_place_ids(stored_places, places, place_radius_m=cfg.place_radius_m)
    names = display_names(route_defs, home_id, work_id, label_map)
    passing = [drive for drive in drives if _keep(drive, cfg)]
    lines: list[str] = []

    dropped_miles = 0
    dropped_engaged = 0
    for drive in drives:
        reason = route_exclude_reason(drive, min_miles=cfg.min_miles, min_engaged_s=cfg.min_engaged_s)
        if reason == "miles":
            dropped_miles += 1
        elif reason == "engaged":
            dropped_engaged += 1

    def _status(drive: DriveRow) -> Assignment | None:
        return assignments.get(drive.route_name)

    one_offs = sum(1 for drive in passing if _is(_status(drive), "one_off"))
    unknown = sum(1 for drive in passing if _is(_status(drive), "unknown"))
    fallback = sum(1 for drive in passing if _is(_status(drive), "fallback"))
    unassigned = sum(1 for drive in passing if _status(drive) is None)
    excluded = sum(1 for drive in drives if _is(_status(drive), "excluded"))
    route_drive_counts: dict[int, int] = defaultdict(int)
    for drive in passing:
        row = _status(drive)
        if row is not None and row.status == "member" and row.route_id is not None:
            route_drive_counts[row.route_id] += 1
    shown_routes = [route for route in route_defs if route_drive_counts.get(route.route_id, 0) > 0]

    commute_routes = 0
    cascade_count = 0
    differ: list[tuple[int, str]] = []
    hints = previous_end_hints(drives, cache.endpoint_map())
    endpoints = cache.endpoint_map()
    for drive in passing:
        cascade = is_commute_drive(
            drive,
            places=places,
            endpoints=endpoints.get(drive.route_name),
            route_ids=route_ids,
            display_tz=display_tz,
            hint_start=hints.get(drive.route_name),
        )
        routed = _on_commute_route(_status(drive), route_defs, home_id, work_id)
        if routed:
            commute_routes += 1
        if cascade:
            cascade_count += 1
        if routed == cascade:
            continue
        reason = "route_only" if routed else "cascade_only"
        local = _local(drive, tz)
        differ.append(
            (
                drive.start_time_utc_ms,
                f"differ {local:%Y-%m-%d %H:%M} {drive.miles():.1f} {drive.route_name} {reason}",
            )
        )

    lines.append(f"routes={len(shown_routes)}")
    lines.append(f"one_offs={one_offs}")
    lines.append(f"unknown={unknown}")
    lines.append(f"fallback={fallback}")
    tiebreak = sum(
        1
        for drive in passing
        if (row := _status(drive)) is not None and row.status == "member" and row.reason == "tiebreak"
    )
    lines.append(f"tiebreak={tiebreak}")
    lines.append(f"unassigned={unassigned}")
    lines.append(f"excluded={excluded}")
    lines.append(f"commute_routes={commute_routes}")
    lines.append(f"commute_cascade={cascade_count}")
    lines.append(f"commute_differ={len(differ)}")
    lines.append(f"commute_zone_m={_zone_text(cfg.commute_zone_m)}")
    lines.append(
        "commute_zone_joined={count}".format(
            count=_zone_joined(passing, assignments, traces, route_defs, places, cfg, home_id, work_id)
        )
    )
    lines.append(f"dropped={dropped_miles + dropped_engaged}")
    lines.append(f"dropped_miles={dropped_miles}")
    lines.append(f"dropped_engaged={dropped_engaged}")

    for route in sorted(shown_routes, key=lambda item: item.route_id):
        pair = "" if route.pair_route_id is None else f" pair={route.pair_route_id}"
        label = names.get(route.route_id, f"Route {route.route_id}")
        lines.append(
            f"route {route.route_id} drives={route_drive_counts[route.route_id]}{pair} label={label}"
        )

    sums = route_commit_sums(passing, assignments, engagements)
    for row in sums:
        if row.drives <= 0:
            continue
        lines.append(
            "sums route={route} branch={branch} commit={commit} drives={drives} "
            "miles={miles:.2f} engaged_s={engaged:.1f} total_s={total:.1f} disengagements={dis}".format(
                route=row.route_id,
                branch=row.git_branch,
                commit=row.git_commit,
                drives=row.drives,
                miles=row.miles,
                engaged=row.engaged_s,
                total=row.total_s,
                dis=row.disengagements,
            )
        )

    for kind, pred in (
        ("current", qualifies),
        ("filtered", lambda drive: _keep(drive, cfg)),
    ):
        buckets: dict[tuple[str, str], list[DriveRow]] = defaultdict(list)
        for drive in drives:
            if pred(drive):
                buckets[(drive.git_branch or "", drive.git_commit or "")].append(drive)
        for branch, commit in sorted(buckets):
            group = buckets[(branch, commit)]
            lines.append(
                "totals {kind} branch={branch} commit={commit} drives={drives} "
                "miles={miles:.2f} engaged_s={engaged:.1f} total_s={total:.1f}".format(
                    kind=kind,
                    branch=branch,
                    commit=commit,
                    drives=len(group),
                    miles=sum(drive.miles() for drive in group),
                    engaged=sum(float(drive.engaged_time_s or 0.0) for drive in group),
                    total=sum(denominator_s(drive) for drive in group),
                )
            )

    hist = {bucket: 0 for bucket in range(0, 110, 10)}
    no_trace = 0
    for drive in passing:
        trace = traces.get(drive.route_name)
        if trace is None:
            no_trace += 1
            continue
        if trace.coverage >= 0.999:
            bucket = 100
        else:
            bucket = int(trace.coverage * 10.0) * 10
        hist[bucket] = hist.get(bucket, 0) + 1
    hist_text = " ".join(f"{bucket}={hist[bucket]}" for bucket in range(0, 110, 10))
    lines.append(f"coverage_hist {hist_text}")
    lines.append(f"coverage_no_trace={no_trace}")

    for line in _fallback_detail_lines(passing, assignments, traces, route_defs, names, cfg, tz):
        lines.append(line)
    for line in _near_miss_lines(passing, assignments, traces, route_defs, cfg, tz):
        lines.append(line)
    for _ms, line in sorted(differ):
        lines.append(line)
    lines.extend(_learned_lines(passing, traces, places, tz))
    lines.extend(_place_lines(stored_places, places, passing, traces, cfg, home_id, work_id))
    lines.append(f"runtime_s={time.perf_counter() - started:.3f}")
    return "\n".join(lines) + "\n"


def write_route_report(path: Path, text: str) -> None:
    """Write the report for the owner only. Mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _zone_text(meters: float) -> str:
    if meters == int(meters):
        return str(int(meters))
    return f"{meters:.1f}"


def _zone_joined(drives, assignments, traces, routes, places, cfg: RouteConfig, home_id, work_id) -> int:
    """Drives on a commute route only because an end sat inside the zone."""
    if places is None:
        return 0
    count = 0
    for drive in drives:
        if not _on_commute_route(assignments.get(drive.route_name), routes, home_id, work_id):
            continue
        trace = traces.get(drive.route_name)
        if trace is None or not trace.points:
            continue
        start = trace.points[0]
        hit = joined_because_of_zone(start[0], start[1], places, cfg)
        if not hit and len(trace.points) >= 2:
            end = trace.points[-1]
            hit = joined_because_of_zone(end[0], end[1], places, cfg)
        if hit:
            count += 1
    return count


def _keep(drive: DriveRow, cfg: RouteConfig) -> bool:
    return route_exclude_reason(drive, min_miles=cfg.min_miles, min_engaged_s=cfg.min_engaged_s) is None


def _is(row: Assignment | None, status: str) -> bool:
    return row is not None and row.status == status


def _on_commute_route(row: Assignment | None, routes, home_id, work_id) -> bool:
    if row is None or row.route_id is None or row.status not in ("member", "fallback"):
        return False
    if home_id is None or work_id is None or home_id == work_id:
        return False
    for route in routes:
        if route.route_id != row.route_id:
            continue
        ends = {route.start_place, route.end_place}
        return ends == {home_id, work_id}
    return False


def _fallback_detail_lines(drives, assignments, traces, routes, names, cfg: RouteConfig, tz: ZoneInfo) -> list[str]:
    """One line per fallback drive. Candidates are path matches. No coordinates."""
    lines = []
    for drive in drives:
        row = assignments.get(drive.route_name)
        if row is None or row.status != "fallback":
            continue
        trace = traces.get(drive.route_name)
        parts: list[str] = []
        if trace is not None and len(trace.points) >= 2 and row.start_place is not None and row.end_place is not None:
            for route in sorted(routes, key=lambda item: item.route_id):
                if route.start_place != row.start_place or route.end_place != row.end_place:
                    continue
                rep = traces.get(route.representative)
                if rep is None or len(rep.points) < 2:
                    continue
                match = match_traces(trace.points, rep.points, match_m=cfg.match_m)
                geom = match.max_dev_m <= cfg.match_m + 0.5 and match.overlap + 1.0e-9 >= cfg.overlap
                if not geom:
                    continue
                length = miles_within_typical(drive, route.typical_miles, cfg)
                length_text = {True: "pass", False: "fail"}.get(length, "skip")
                label = names.get(route.route_id, f"Route {route.route_id}")
                parts.append(
                    f"{label}:dev_m={match.mean_dev_m:.0f},cover={match.overlap * 100:.0f}%,length={length_text}"
                )
        local = _local(drive, tz)
        cand = "; ".join(parts) if parts else "none"
        lines.append(f"fallback_detail {local:%Y-%m-%d} {drive.miles():.1f} {drive.route_name} {cand}")
    return lines


def _near_miss_lines(drives, assignments, traces, routes, cfg: RouteConfig, tz: ZoneInfo) -> list[str]:
    lines: list[str] = []
    for drive in drives:
        row = assignments.get(drive.route_name)
        if row is None or row.status not in ("one_off", "unknown", "fallback"):
            continue
        if row.status == "fallback" and row.route_id is not None:
            continue
        trace = traces.get(drive.route_name)
        if trace is None or len(trace.points) < 2:
            continue
        if row.start_place is None or row.end_place is None:
            continue
        best: tuple[float, int, str, float] | None = None
        for route in routes:
            if route.start_place != row.start_place or route.end_place != row.end_place:
                continue
            rep = traces.get(route.representative)
            if rep is None or len(rep.points) < 2:
                continue
            match = match_traces(trace.points, rep.points, match_m=cfg.match_m)
            geom = match.max_dev_m <= cfg.match_m + 0.5 and match.overlap + 1.0e-9 >= cfg.overlap
            reason = None
            if geom and miles_within_typical(drive, route.typical_miles, cfg) is False:
                typical = float(route.typical_miles or 0.0)
                tolerance = max(cfg.length_frac * typical, cfg.length_min_mi)
                gap = abs(float(drive.qlog_miles or 0.0) - typical)
                if gap <= tolerance * 2.0 + 1.0e-6:
                    reason = "length"
            elif (not geom) and match.max_dev_m <= cfg.near_miss_m and match.overlap + 1.0e-9 >= cfg.near_miss_overlap:
                reason = "deviation"
            if reason is None:
                continue
            if best is None or match.max_dev_m < best[0]:
                best = (match.max_dev_m, route.route_id, reason, match.overlap)
        if best is None:
            continue
        local = _local(drive, tz)
        lines.append(
            f"near_miss {local:%Y-%m-%d %H:%M} {drive.miles():.1f} {drive.route_name} "
            f"route={best[1]} reason={best[2]} dev_m={best[0]:.0f} overlap={best[3]:.2f}"
        )
    return lines


def _learned_lines(drives, traces, places: Places | None, tz: ZoneInfo) -> list[str]:
    if places is None:
        return ["learned_commute n=0"]
    confirmed: list[DriveRow] = []
    for drive in drives:
        trace = traces.get(drive.route_name)
        if trace is None or len(trace.points) < 2:
            continue
        start = trace.points[0]
        end = trace.points[-1]
        if is_commute_endpoints(start[0], start[1], end[0], end[1], places):
            confirmed.append(drive)
    if not confirmed:
        return ["learned_commute n=0"]
    miles = sorted(drive.miles() for drive in confirmed)
    mid = len(miles) // 2
    if len(miles) % 2:
        median = miles[mid]
    else:
        median = (miles[mid - 1] + miles[mid]) / 2.0
    lines = [
        "learned_commute n={n} miles_min={low:.2f} miles_max={high:.2f} miles_median={mid:.2f}".format(
            n=len(confirmed),
            low=miles[0],
            high=miles[-1],
            mid=median,
        )
    ]
    minutes = []
    for drive in confirmed:
        local = _local(drive, tz)
        minutes.append(local.hour * 60 + local.minute)
    for center, span, count in _time_windows(minutes, _WINDOW_GAP_MIN):
        lines.append(
            f"learned_window {center // 60:02d}:{center % 60:02d} span_min={span} n={count}"
        )
    return lines


def _time_windows(minutes: list[int], gap: int) -> list[tuple[int, int, int]]:
    if not minutes:
        return []
    ordered = sorted(minutes)
    groups = [[ordered[0]]]
    for value in ordered[1:]:
        if value - groups[-1][-1] > gap:
            groups.append([value])
        else:
            groups[-1].append(value)
    windows = []
    for group in groups:
        center = group[len(group) // 2]
        windows.append((center, group[-1] - group[0], len(group)))
    return windows


def _place_lines(stored, configured, drives, traces, cfg: RouteConfig, home_id, work_id) -> list[str]:
    if configured is not None:
        home = "none" if home_id is None else str(home_id)
        work = "none" if work_id is None else str(work_id)
        return [f"places_file=set", f"home_place={home}", f"work_place={work}"]
    if stored:
        ranked = sorted(stored.values(), key=lambda place: (-place.point_count, place.place_id))
        saved = "yes"
    else:
        points = []
        for drive in drives:
            if not _keep(drive, cfg):
                continue
            trace = traces.get(drive.route_name)
            if trace is None or not trace.points:
                continue
            start = trace.points[0]
            points.append((start[0], start[1], f"{drive.route_name}:start"))
            if len(trace.points) >= 2:
                end = trace.points[-1]
                points.append((end[0], end[1], f"{drive.route_name}:end"))
        clusters, _keys = cluster_endpoints(points, cfg.place_radius_m)
        ranked = sorted(clusters, key=lambda cluster: (-cluster.point_count, cluster.latitude, cluster.longitude))
        saved = "no"
    lines = ["places_file=missing", f"suggest_saved={saved}"]
    if not ranked:
        lines.append("suggest_home place=none count=0")
        lines.append("suggest_work place=none count=0")
        return lines
    home = ranked[0]
    home_id_text = getattr(home, "place_id", 1)
    lines.append(f"suggest_home place={home_id_text} count={home.point_count}")
    if len(ranked) == 1:
        lines.append("suggest_work place=none count=0")
        return lines
    work = ranked[1]
    work_id_text = getattr(work, "place_id", 2)
    lines.append(f"suggest_work place={work_id_text} count={work.point_count}")
    return lines


def _in_window(drive: DriveRow, since: date | None, until: date | None, tz: ZoneInfo) -> bool:
    local = _local(drive, tz).date()
    if since is not None and local < since:
        return False
    if until is not None and local > until:
        return False
    return True


def _local(drive: DriveRow, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(drive.start_time_utc_ms / 1000.0, tz)
