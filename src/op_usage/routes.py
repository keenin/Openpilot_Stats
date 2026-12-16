"""Group drives into stable routes.

A drive under 1 mile, or under 1 minute engaged, is left out. Distance
is checked first. The drive row stays in the cache.

Drives with both ends in places are matched inside one ordered pair.
A to B and B to A are different routes. Loops (A to A) stay apart when
the path or the direction differs. The drive is compared to each
route's representative trace, not to every drive in the pair.

A route needs two drives. One drive is a one-off until a second drive
matches it. Route numbers start at 1 and follow the earliest drive.
Adding a drive does not change numbers already stored.

When home and work are configured, an endpoint inside ``commute_zone_m``
counts as that place before the 250 m cluster step. A drive that then
matches the commute path but fails the length check stays on its own
commute variant. It is not merged into the main commute route.
``recluster-routes`` is the full rebuild. It refreshes representatives.
Nightly only attaches new drives, and only after that rebuild has run.

A drive with no GPS, or only one end, can join an existing route when
one signal is clear. Otherwise it is Unknown. That drive does not
create a route and does not move a representative.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from op_usage.aggregate import denominator_s
from op_usage.cache import Assignment, DriveRow, EngagementRow, PlaceRow, RouteDef, TraceRow
from op_usage.places import Places, distance_m
from op_usage.route_config import RouteConfig
from op_usage.traces import TraceMatch, match_traces

log = logging.getLogger(__name__)

_FAR = 1.0e9
_DEV_SLOP_M = 0.5


@dataclass
class ClusterStats:
    routes: int = 0
    one_offs: int = 0
    unknown: int = 0
    fallback: int = 0
    excluded: int = 0


@dataclass(frozen=True)
class RouteCommitSum:
    """Raw totals for one route, one branch, and one commit."""

    route_id: int
    git_branch: str
    git_commit: str
    drives: int
    miles: float
    engaged_s: float
    total_s: float
    disengagements: int


@dataclass
class EndpointCluster:
    """One place, before it has a stored number."""

    latitude: float
    longitude: float
    point_count: int
    keys: list[str] = field(default_factory=list)


@dataclass
class _Group:
    core: list[str]
    start_place: int
    end_place: int
    rep: str
    typical: float | None
    first_start_ms: int
    route_id: int | None = None


@dataclass
class _World:
    cfg: RouteConfig
    drives: dict[str, DriveRow]
    traces: dict[str, TraceRow]
    engagements: dict[str, EngagementRow]
    matches: dict[tuple[str, str], TraceMatch] = field(default_factory=dict)


def route_exclude_reason(
    drive: DriveRow,
    *,
    min_miles: float = 1.0,
    min_engaged_s: float = 60.0,
) -> str | None:
    """Why this drive is left out of routes.

    ``miles`` when distance is under ``min_miles``. ``engaged`` when
    engaged time is under ``min_engaged_s``. Distance is checked first.
    None means the drive can be grouped.

    Distance is ``qlog_miles`` when that value is stored. Otherwise it
    is comma ``length_miles``. This does not change the drive row.
    Run 2 can call this for the whole site.
    """
    if drive.qlog_miles is not None:
        miles = float(drive.qlog_miles)
    else:
        miles = float(drive.length_miles)
    if miles < min_miles:
        return "miles"
    engaged = drive.engaged_time_s
    if engaged is None or float(engaged) < min_engaged_s:
        return "engaged"
    return None


def miles_within_typical(drive: DriveRow, typical: float | None, cfg: RouteConfig) -> bool | None:
    """True or False for the length band. None when the check is skipped.

    A drive with no ``qlog_miles`` skipped the check. Comma distance is
    not used here. None does not mean the drive passed.
    """
    if drive.qlog_miles is None or typical is None:
        return None
    tolerance = max(cfg.length_frac * float(typical), cfg.length_min_mi)
    return abs(float(drive.qlog_miles) - float(typical)) <= tolerance + 1.0e-6


def snap_endpoint(
    lat: float,
    lon: float,
    places: Places | None,
    zone_m: float,
) -> tuple[float, float, str | None]:
    """Use the configured place when the point sits inside the commute zone.

    The role is ``home`` or ``work``. The original point is kept when
    nothing is configured, the zone is 0, or the point is farther out.
    The nearer place wins. An equal distance uses home.
    """
    if places is None or zone_m <= 0:
        return lat, lon, None
    home_d = distance_m(lat, lon, places.home.latitude, places.home.longitude)
    work_d = distance_m(lat, lon, places.work.latitude, places.work.longitude)
    limit = zone_m + 1.0e-4
    home_hit = home_d <= limit
    work_hit = work_d <= limit
    if home_hit and (not work_hit or home_d <= work_d):
        return places.home.latitude, places.home.longitude, "home"
    if work_hit:
        return places.work.latitude, places.work.longitude, "work"
    return lat, lon, None


def joined_because_of_zone(
    lat: float,
    lon: float,
    places: Places | None,
    cfg: RouteConfig,
) -> bool:
    """True when the commute zone, not the 250 m radius, placed this point.

    The point is inside the zone and farther than ``place_radius_m`` from
    the configured place it snapped to.
    """
    if places is None:
        return False
    _lat, _lon, role = snap_endpoint(lat, lon, places, cfg.commute_zone_m)
    if role is None:
        return False
    place = places.home if role == "home" else places.work
    return distance_m(lat, lon, place.latitude, place.longitude) > cfg.place_radius_m + 1.0e-4


def cluster_endpoints(
    points: list[tuple[float, float, str]],
    radius_m: float,
) -> tuple[list[EndpointCluster], dict[str, int]]:
    """Group end fixes. Each point keeps the cluster it joined.

    Points are ``(lat, lon, key)``. Order is fixed so the same points
    make the same clusters. The key map points at a cluster index.
    """
    clusters: list[EndpointCluster] = []
    key_index: dict[str, int] = {}
    ordered = sorted(points, key=lambda item: (item[0], item[1], item[2]))
    for lat, lon, key in ordered:
        best: int | None = None
        best_d: float | None = None
        for index, cluster in enumerate(clusters):
            dist = distance_m(lat, lon, cluster.latitude, cluster.longitude)
            if dist <= radius_m + 1.0e-4 and (best_d is None or dist < best_d):
                best = index
                best_d = dist
        if best is None:
            clusters.append(
                EndpointCluster(latitude=lat, longitude=lon, point_count=1, keys=[key])
            )
            key_index[key] = len(clusters) - 1
            continue
        cluster = clusters[best]
        count = cluster.point_count + 1
        cluster.latitude = ((cluster.latitude * cluster.point_count) + lat) / count
        cluster.longitude = ((cluster.longitude * cluster.point_count) + lon) / count
        cluster.point_count = count
        cluster.keys.append(key)
        key_index[key] = best
    return clusters, key_index


def home_work_place_ids(
    places: dict[int, PlaceRow],
    configured: Places | None,
    *,
    place_radius_m: float,
) -> tuple[int | None, int | None]:
    """Stored place numbers for the places file. None when nothing is close."""
    if configured is None or not places:
        return None, None
    home = _nearest_place(places, configured.home.latitude, configured.home.longitude, configured.home.radius_m + place_radius_m)
    work = _nearest_place(places, configured.work.latitude, configured.work.longitude, configured.work.radius_m + place_radius_m)
    if home is not None and home == work:
        home_d = distance_m(places[home].latitude, places[home].longitude, configured.home.latitude, configured.home.longitude)
        work_d = distance_m(places[work].latitude, places[work].longitude, configured.work.latitude, configured.work.longitude)
        if home_d <= work_d:
            work = _nearest_place(
                places,
                configured.work.latitude,
                configured.work.longitude,
                configured.work.radius_m + place_radius_m,
                skip=home,
            )
        else:
            home = _nearest_place(
                places,
                configured.home.latitude,
                configured.home.longitude,
                configured.home.radius_m + place_radius_m,
                skip=work,
            )
    return home, work


def display_names(
    routes: list[RouteDef],
    home_id: int | None,
    work_id: int | None,
    labels: dict[int, str],
) -> dict[int, str]:
    """Name each route. A label file wins. Commute names are numbered when needed."""
    roles: dict[int, str] = {}
    if home_id is not None and work_id is not None and home_id != work_id:
        for route in routes:
            if route.start_place == home_id and route.end_place == work_id:
                roles[route.route_id] = "Commute (to work)"
            elif route.start_place == work_id and route.end_place == home_id:
                roles[route.route_id] = "Commute (home)"
    counts: dict[str, int] = {}
    for role in roles.values():
        counts[role] = counts.get(role, 0) + 1
    seen: dict[str, int] = {}
    names: dict[int, str] = {}
    for route in sorted(routes, key=lambda item: item.route_id):
        custom = labels.get(route.route_id)
        if custom:
            names[route.route_id] = custom
            continue
        role = roles.get(route.route_id)
        if role is None:
            names[route.route_id] = f"Route {route.route_id}"
            continue
        if counts[role] == 1:
            names[route.route_id] = role
            continue
        seen[role] = seen.get(role, 0) + 1
        names[route.route_id] = f"{role} {seen[role]}"
    return names


def route_commit_sums(
    drives: list[DriveRow],
    assignments: dict[str, Assignment],
    engagements: dict[str, EngagementRow],
) -> list[RouteCommitSum]:
    """Raw sums for each numbered route, branch, and commit.

    Members count. A fallback drive counts when it was given a route.
    One-offs, Unknown, and excluded drives do not count.
    """
    by_name = {drive.route_name: drive for drive in drives}
    buckets: dict[tuple[int, str, str], list[float]] = {}
    counts: dict[tuple[int, str, str], int] = {}
    engaged: dict[tuple[int, str, str], float] = {}
    total: dict[tuple[int, str, str], float] = {}
    disengages: dict[tuple[int, str, str], int] = {}
    for name, assignment in assignments.items():
        if assignment.route_id is None or assignment.status not in ("member", "fallback"):
            continue
        drive = by_name.get(name)
        if drive is None:
            continue
        key = (assignment.route_id, drive.git_branch or "", drive.git_commit or "")
        counts[key] = counts.get(key, 0) + 1
        buckets[key] = buckets.get(key, [])
        buckets[key].append(drive.miles())
        engaged[key] = engaged.get(key, 0.0) + float(drive.engaged_time_s or 0.0)
        total[key] = total.get(key, 0.0) + denominator_s(drive)
        profile = engagements.get(name)
        extra = len(profile.disengage_m) if profile is not None else 0
        disengages[key] = disengages.get(key, 0) + extra
    sums: list[RouteCommitSum] = []
    for key in sorted(counts):
        route_id, branch, commit = key
        miles = buckets.get(key, [])
        sums.append(
            RouteCommitSum(
                route_id=route_id,
                git_branch=branch,
                git_commit=commit,
                drives=counts[key],
                miles=sum(miles),
                engaged_s=engaged.get(key, 0.0),
                total_s=total.get(key, 0.0),
                disengagements=disengages.get(key, 0),
            )
        )
    return sums


def recluster_routes(
    cache,
    cfg: RouteConfig | None = None,
    places: Places | None = None,
) -> ClusterStats:
    """Rebuild groups from every cached drive. Keep route numbers.

    Representatives are computed again. Rows are updated in place.
    Drive rows, qlogs, and old route numbers are not deleted.
    ``places`` snaps endpoints inside the commute zone before clustering.
    """
    settings = cfg or RouteConfig()
    drives = sorted(cache.iter_drives(), key=_drive_order)
    world = _World(
        cfg=settings,
        drives={drive.route_name: drive for drive in drives},
        traces=cache.trace_map(),
        engagements=cache.engagement_map(),
    )
    kept = [drive for drive in drives if _keep(drive, settings)]
    clusters, key_index = cluster_endpoints(
        _end_points(kept, world, places),
        settings.place_radius_m,
    )
    place_ids = _place_ids(clusters, cache.place_map(), settings.place_radius_m)
    for index, cluster in enumerate(clusters):
        cache.save_place(
            place_ids[index],
            latitude=cluster.latitude,
            longitude=cluster.longitude,
            point_count=cluster.point_count,
        )
    key_place = {key: place_ids[index] for key, index in key_index.items()}
    ends = {drive.route_name: _stored_ends(drive.route_name, world, key_place) for drive in drives}
    groups, assigned = _replay(world, drives, ends)
    _merge_duplicate_variants(world, groups, assigned)
    _retry_ambiguous(world, drives, groups, assigned)
    stored_routes = cache.route_def_map()
    _stamp_ids(groups, stored_routes, _old_members(cache.assignment_map()))
    for group in groups:
        if group.route_id is None:
            continue
        group.rep = _medoid(world, group.core)
        group.typical = _median_miles(group.core, world)
        for name in group.core:
            prev = assigned[name]
            reason = prev.reason if prev.reason in ("tiebreak", "length") else "trace"
            assigned[name] = Assignment(
                name, "member", group.route_id, prev.start_place, prev.end_place, reason
            )
    _fallback_pass(world, drives, groups, ends, assigned)
    pairs = _link_pairs(
        world,
        [group for group in groups if group.route_id is not None],
        _member_counts(assigned),
    )
    for group in groups:
        if group.route_id is None:
            continue
        cache.save_route_def(
            group.route_id,
            start_place=group.start_place,
            end_place=group.end_place,
            representative=group.rep,
            typical_miles=group.typical,
            first_start_ms=group.first_start_ms,
            pair_route_id=pairs.get(group.route_id),
        )
    for assignment in assigned.values():
        cache.save_assignment(
            assignment.route_name,
            status=assignment.status,
            route_id=assignment.route_id,
            start_place=assignment.start_place,
            end_place=assignment.end_place,
            reason=assignment.reason,
        )
    live_ids = {group.route_id for group in groups if group.route_id is not None}
    for route_id, old in stored_routes.items():
        if route_id in live_ids or old.pair_route_id is None:
            continue
        cache.save_route_def(
            route_id,
            start_place=old.start_place,
            end_place=old.end_place,
            representative=old.representative,
            typical_miles=old.typical_miles,
            first_start_ms=old.first_start_ms,
            pair_route_id=None,
        )
    cache.set_routes_clustered()
    cache.commit()
    stats = _stats(assigned)
    log.info(
        "recluster-routes routes=%d one_offs=%d unknown=%d fallback=%d excluded=%d",
        stats.routes,
        stats.one_offs,
        stats.unknown,
        stats.fallback,
        stats.excluded,
    )
    return stats


def assign_new_drives(
    cache,
    cfg: RouteConfig | None = None,
    places: Places | None = None,
) -> ClusterStats:
    """Attach drives that have no route row yet.

    Does nothing until ``recluster-routes`` has run. Does not move a
    representative. Does not change route numbers. A second match turns
    a one-off into the next route number. ``places`` applies the commute
    zone when a new endpoint is joined to a stored place.
    """
    started = time.perf_counter()
    stats = _assign_new_drives(cache, cfg, places)
    log.info("assign-routes runtime_s=%.3f", time.perf_counter() - started)
    return stats


def _assign_new_drives(cache, cfg: RouteConfig | None, places: Places | None) -> ClusterStats:
    settings = cfg or RouteConfig()
    if not cache.routes_clustered():
        log.info("assign-routes skipped; run recluster-routes first")
        return ClusterStats()
    drives = sorted(cache.iter_drives(), key=_drive_order)
    existing = cache.assignment_map()
    world = _World(
        cfg=settings,
        drives={drive.route_name: drive for drive in drives},
        traces=cache.trace_map(),
        engagements=cache.engagement_map(),
    )
    pending: list[DriveRow] = []
    place_rows = {
        place_id: [row.latitude, row.longitude, row.point_count]
        for place_id, row in cache.place_map().items()
    }
    place_counts = {place_id: row[2] for place_id, row in place_rows.items()}
    targets = _targets_from_store(cache.route_def_map(), existing)
    assigned = dict(existing)
    for drive in drives:
        if drive.route_name in existing:
            continue
        reason = route_exclude_reason(
            drive, min_miles=settings.min_miles, min_engaged_s=settings.min_engaged_s
        )
        # Wait for a trace before grouping. A short drive can be excluded now.
        if reason is None and drive.route_name not in world.traces:
            continue
        pending.append(drive)
    if not pending:
        return _stats(existing)
    stored_routes = cache.route_def_map()
    for drive in pending:
        reason = route_exclude_reason(
            drive, min_miles=settings.min_miles, min_engaged_s=settings.min_engaged_s
        )
        if reason:
            assigned[drive.route_name] = Assignment(drive.route_name, "excluded", None, None, None, reason)
            continue
        start_place, end_place = _attach_ends(
            drive.route_name,
            world,
            place_rows,
            settings.place_radius_m,
            places,
        )
        trace = world.traces.get(drive.route_name)
        both = (
            start_place is not None
            and end_place is not None
            and trace is not None
            and len(trace.points) >= 2
        )
        if both:
            _attach_both(world, drive, targets, assigned, start_place, end_place)
            continue
        numbered = [target for target in targets if target.route_id is not None]
        status, route_id, why = _fallback_choice(world, drive, numbered, start_place, end_place)
        assigned[drive.route_name] = Assignment(
            drive.route_name, status, route_id, start_place, end_place, why
        )
    for place_id, (lat, lon, count) in place_rows.items():
        if place_counts.get(place_id) == count:
            continue
        cache.save_place(place_id, latitude=lat, longitude=lon, point_count=count)
    pairs = _link_target_pairs(
        world,
        [target for target in targets if target.route_id is not None],
        _member_counts(assigned),
    )
    for target in targets:
        if target.route_id is None:
            continue
        pair = pairs.get(target.route_id)
        old = stored_routes.get(target.route_id)
        if (
            old is not None
            and old.pair_route_id == pair
            and old.representative == target.rep
            and old.typical_miles == target.typical
            and old.start_place == target.start_place
            and old.end_place == target.end_place
            and old.first_start_ms == target.first_start_ms
        ):
            continue
        cache.save_route_def(
            target.route_id,
            start_place=target.start_place,
            end_place=target.end_place,
            representative=target.rep,
            typical_miles=target.typical,
            first_start_ms=target.first_start_ms,
            pair_route_id=pair,
        )
    for name, assignment in assigned.items():
        if name in existing and existing[name] == assignment:
            continue
        cache.save_assignment(
            assignment.route_name,
            status=assignment.status,
            route_id=assignment.route_id,
            start_place=assignment.start_place,
            end_place=assignment.end_place,
            reason=assignment.reason,
        )
    cache.commit()
    stats = _stats(assigned)
    log.info(
        "assign-routes routes=%d one_offs=%d unknown=%d fallback=%d excluded=%d",
        stats.routes,
        stats.one_offs,
        stats.unknown,
        stats.fallback,
        stats.excluded,
    )
    return stats


def _keep(drive: DriveRow, cfg: RouteConfig) -> bool:
    return (
        route_exclude_reason(drive, min_miles=cfg.min_miles, min_engaged_s=cfg.min_engaged_s)
        is None
    )


def _drive_order(drive: DriveRow) -> tuple[int, str]:
    return (drive.start_time_utc_ms, drive.route_name)


def _end_points(
    drives: list[DriveRow],
    world: _World,
    configured: Places | None = None,
) -> list[tuple[float, float, str]]:
    """End fixes for clustering. Zone hits use the configured place first."""
    points: list[tuple[float, float, str]] = []
    zone = world.cfg.commute_zone_m
    for drive in drives:
        trace = world.traces.get(drive.route_name)
        if trace is None or not trace.points:
            continue
        start = trace.points[0]
        lat, lon, _role = snap_endpoint(start[0], start[1], configured, zone)
        points.append((lat, lon, f"{drive.route_name}:start"))
        if len(trace.points) >= 2:
            end = trace.points[-1]
            lat, lon, _role = snap_endpoint(end[0], end[1], configured, zone)
            points.append((lat, lon, f"{drive.route_name}:end"))
    return points


def _stored_ends(
    route_name: str,
    world: _World,
    key_place: dict[str, int],
) -> tuple[int | None, int | None]:
    trace = world.traces.get(route_name)
    if trace is None or not trace.points:
        return None, None
    start = key_place.get(f"{route_name}:start")
    end = key_place.get(f"{route_name}:end") if len(trace.points) >= 2 else None
    return start, end


def _place_ids(
    clusters: list[EndpointCluster],
    old: dict[int, PlaceRow],
    radius_m: float,
) -> dict[int, int]:
    """Keep an old place number when the new center is still nearby."""
    if not clusters:
        return {}
    if not old:
        order = sorted(range(len(clusters)), key=lambda index: (clusters[index].latitude, clusters[index].longitude, index))
        return {index: number for number, index in enumerate(order, start=1)}
    remaining = set(old)
    mapping: dict[int, int] = {}
    limit = radius_m * 2.0
    for index in sorted(range(len(clusters)), key=lambda i: (clusters[i].latitude, clusters[i].longitude, i)):
        cluster = clusters[index]
        best_id: int | None = None
        best_d: float | None = None
        for place_id in remaining:
            place = old[place_id]
            dist = distance_m(cluster.latitude, cluster.longitude, place.latitude, place.longitude)
            if dist <= limit + 1.0e-4 and (best_d is None or dist < best_d):
                best_id = place_id
                best_d = dist
        if best_id is None:
            continue
        mapping[index] = best_id
        remaining.remove(best_id)
    next_id = max(old) + 1
    for index in sorted(range(len(clusters)), key=lambda i: (clusters[i].latitude, clusters[i].longitude, i)):
        if index in mapping:
            continue
        mapping[index] = next_id
        next_id += 1
    return mapping


def _clearly_closer(best_m: float, other_m: float, cfg: RouteConfig) -> bool:
    """True when ``best_m`` is far enough below ``other_m`` to pick it."""
    if other_m - best_m >= cfg.dev_margin_m - 1.0e-6:
        return True
    if other_m > 0 and best_m <= other_m * (1.0 - cfg.dev_margin_frac) + 1.0e-9:
        return True
    return False


def _select_candidate(world: _World, drive: DriveRow, options):
    """Pick one path match, or say the drive is a tie or a miss.

    ``options`` is ``(item, representative name, typical miles)``.
    A length pass beats a length miss. If several remain, the lowest
    mean deviation wins when it is clearly lower. A real tie returns
    ``(None, "ambiguous")``. No path match returns ``(None, "none")``.
    Every path match failing the length check also returns ``"none"``,
    so a different length can still form its own group. A later merge
    folds that group back when the medoids match.
    """
    found = []
    for item, rep, typical in options:
        match = _cached_match(world, drive.route_name, rep)
        if match is None or not _geom_ok(match, world.cfg):
            continue
        length = miles_within_typical(drive, typical, world.cfg)
        found.append((item, match, length))
    if not found:
        return None, "none"
    passing = [item for item in found if item[2] is True]
    if passing:
        pool = passing
    elif any(item[2] is None for item in found):
        pool = [item for item in found if item[2] is not False]
    else:
        return None, "none"
    pool.sort(key=lambda item: (item[1].mean_dev_m, _option_order(item[0])))
    if len(pool) == 1:
        reason = "length" if len(found) > 1 and len(passing) == 1 else "trace"
        return pool[0][0], reason
    if _clearly_closer(pool[0][1].mean_dev_m, pool[1][1].mean_dev_m, world.cfg):
        return pool[0][0], "tiebreak"
    return None, "ambiguous"


def _option_order(item) -> tuple:
    start = getattr(item, "first_start_ms", 0) or 0
    rep = getattr(item, "rep", "") or ""
    return (start, rep)


def _join_group(world: _World, group: _Group, drive: DriveRow, assigned: dict, reason: str) -> None:
    group.core.append(drive.route_name)
    group.typical = _median_miles(group.core, world)
    if _shapes(world, drive.route_name) or not _shapes(world, group.rep):
        group.rep = _medoid(world, group.core)
    prev = assigned.get(drive.route_name)
    start = group.start_place if prev is None else prev.start_place
    end = group.end_place if prev is None else prev.end_place
    assigned[drive.route_name] = Assignment(drive.route_name, "pending", None, start, end, reason)


def _merge_duplicate_variants(world: _World, groups: list[_Group], assigned: dict) -> None:
    """Fold a same-place route into an earlier one when the medoids match.

    A one-off stays a one-off. Two numbered paths that are the same road
    become one route. The earlier drive keeps the group.
    """
    changed = True
    while changed:
        changed = False
        ordered = sorted(groups, key=lambda group: (group.first_start_ms, group.core[0] if group.core else ""))
        for index, keeper in enumerate(ordered):
            if len(keeper.core) < 2:
                continue
            for other in ordered[index + 1 :]:
                if len(other.core) < 2:
                    continue
                if other.start_place != keeper.start_place or other.end_place != keeper.end_place:
                    continue
                match = _cached_match(world, other.rep, keeper.rep)
                if match is None or not _geom_ok(match, world.cfg):
                    continue
                keeper.core.extend(other.core)
                keeper.first_start_ms = min(keeper.first_start_ms, other.first_start_ms)
                keeper.rep = _medoid(world, keeper.core)
                keeper.typical = _median_miles(keeper.core, world)
                for name in other.core:
                    prev = assigned[name]
                    assigned[name] = Assignment(
                        name, "pending", None, prev.start_place, prev.end_place, prev.reason
                    )
                groups.remove(other)
                changed = True
                break
            if changed:
                break


def _retry_ambiguous(world: _World, drives: list[DriveRow], groups: list[_Group], assigned: dict) -> None:
    """Try again after duplicate routes were merged."""
    for drive in drives:
        row = assigned.get(drive.route_name)
        if row is None or row.status != "fallback" or row.reason != "ambiguous":
            continue
        options = [
            (group, group.rep, group.typical)
            for group in groups
            if group.start_place == row.start_place and group.end_place == row.end_place
        ]
        picked, why = _select_candidate(world, drive, options)
        if picked is None:
            continue
        _join_group(world, picked, drive, assigned, why)


def _replay(
    world: _World,
    drives: list[DriveRow],
    ends: dict[str, tuple[int | None, int | None]],
) -> tuple[list[_Group], dict[str, Assignment]]:
    groups: list[_Group] = []
    assigned: dict[str, Assignment] = {}
    for drive in drives:
        reason = route_exclude_reason(
            drive, min_miles=world.cfg.min_miles, min_engaged_s=world.cfg.min_engaged_s
        )
        if reason:
            assigned[drive.route_name] = Assignment(drive.route_name, "excluded", None, None, None, reason)
            continue
        start_place, end_place = ends.get(drive.route_name, (None, None))
        trace = world.traces.get(drive.route_name)
        both = (
            start_place is not None
            and end_place is not None
            and trace is not None
            and len(trace.points) >= 2
        )
        if not both:
            continue
        options = [
            (group, group.rep, group.typical)
            for group in groups
            if group.start_place == start_place and group.end_place == end_place
        ]
        picked, why = _select_candidate(world, drive, options)
        if why == "ambiguous":
            assigned[drive.route_name] = Assignment(
                drive.route_name, "fallback", None, start_place, end_place, "ambiguous"
            )
            continue
        if picked is not None:
            _join_group(world, picked, drive, assigned, why)
            continue
        groups.append(
            _Group(
                core=[drive.route_name],
                start_place=start_place,
                end_place=end_place,
                rep=drive.route_name,
                typical=None if drive.qlog_miles is None else float(drive.qlog_miles),
                first_start_ms=drive.start_time_utc_ms,
            )
        )
        assigned[drive.route_name] = Assignment(
            drive.route_name, "one_off", None, start_place, end_place, "one_off"
        )
    return groups, assigned


def _stamp_ids(
    groups: list[_Group],
    old_routes: dict[int, RouteDef],
    old_members: dict[int, set[str]],
) -> None:
    multi = [group for group in groups if len(group.core) >= 2]
    if not old_routes:
        multi.sort(key=lambda group: (group.first_start_ms, group.core[0]))
        for number, group in enumerate(multi, start=1):
            group.route_id = number
        return
    pairs: list[tuple[int, int, int, int]] = []
    for index, group in enumerate(multi):
        names = set(group.core)
        for route_id, members in old_members.items():
            overlap = len(names & members)
            if overlap:
                pairs.append((overlap, -group.first_start_ms, index, route_id))
    pairs.sort(reverse=True)
    used_groups: set[int] = set()
    used_routes: set[int] = set()
    for _overlap, _start, index, route_id in pairs:
        if index in used_groups or route_id in used_routes:
            continue
        multi[index].route_id = route_id
        used_groups.add(index)
        used_routes.add(route_id)
    next_id = max(old_routes) + 1
    fresh = [group for group in multi if group.route_id is None]
    fresh.sort(key=lambda group: (group.first_start_ms, group.core[0]))
    for group in fresh:
        group.route_id = next_id
        next_id += 1


def _old_members(assignments: dict[str, Assignment]) -> dict[int, set[str]]:
    members: dict[int, set[str]] = {}
    for assignment in assignments.values():
        if assignment.status != "member" or assignment.route_id is None:
            continue
        members.setdefault(assignment.route_id, set()).add(assignment.route_name)
    return members


def _fallback_pass(
    world: _World,
    drives: list[DriveRow],
    groups: list[_Group],
    ends: dict[str, tuple[int | None, int | None]],
    assigned: dict[str, Assignment],
) -> None:
    numbered = [group for group in groups if group.route_id is not None]
    for drive in drives:
        if drive.route_name in assigned:
            continue
        start_place, end_place = ends.get(drive.route_name, (None, None))
        status, route_id, reason = _fallback_choice(world, drive, numbered, start_place, end_place)
        assigned[drive.route_name] = Assignment(
            drive.route_name, status, route_id, start_place, end_place, reason
        )


def _fallback_choice(world: _World, drive: DriveRow, numbered, start_place, end_place):
    """Return status, route id, and a short reason. Never creates a route."""
    one_sided = (start_place is None) ^ (end_place is None)
    if one_sided and drive.qlog_miles is not None:
        if start_place is not None:
            band = [
                group
                for group in numbered
                if group.start_place == start_place
                and miles_within_typical(drive, group.typical, world.cfg) is True
            ]
        else:
            band = [
                group
                for group in numbered
                if group.end_place == end_place
                and miles_within_typical(drive, group.typical, world.cfg) is True
            ]
        if len(band) == 1:
            return "fallback", band[0].route_id, "one_end"
    scored: list[tuple[float, int]] = []
    for group in numbered:
        if miles_within_typical(drive, group.typical, world.cfg) is False:
            continue
        score = _profile_score(world, drive.route_name, group.rep)
        if score is None:
            continue
        diff, overlap = score
        if overlap + 1.0e-9 < world.cfg.profile_overlap or diff > world.cfg.profile_max_diff:
            continue
        scored.append((diff, group.route_id))
    scored.sort()
    if scored and (
        len(scored) == 1 or scored[1][0] >= scored[0][0] + world.cfg.profile_margin - 1.0e-12
    ):
        return "fallback", scored[0][1], "profile"
    trace = world.traces.get(drive.route_name)
    if trace is None or not trace.points:
        return "unknown", None, "no_gps"
    return "unknown", None, "unclear"


def _geom_ok(match: TraceMatch, cfg: RouteConfig) -> bool:
    return match.max_dev_m <= cfg.match_m + _DEV_SLOP_M and match.overlap + 1.0e-9 >= cfg.overlap


def _cached_match(world: _World, drive_name: str, rep_name: str) -> TraceMatch | None:
    drive = world.traces.get(drive_name)
    rep = world.traces.get(rep_name)
    if drive is None or rep is None or len(drive.points) < 2 or len(rep.points) < 2:
        return None
    key = (drive_name, rep_name)
    found = world.matches.get(key)
    if found is None:
        found = match_traces(drive.points, rep.points, match_m=world.cfg.match_m)
        world.matches[key] = found
    return found


def _shapes(world: _World, route_name: str) -> bool:
    trace = world.traces.get(route_name)
    if trace is None or len(trace.points) < 2:
        return False
    return trace.coverage + 1.0e-9 >= world.cfg.shape_coverage


def _has_line(world: _World, route_name: str) -> bool:
    trace = world.traces.get(route_name)
    return trace is not None and len(trace.points) >= 2


def _medoid(world: _World, names: list[str]) -> str:
    shaping = [name for name in names if _shapes(world, name)]
    pool = shaping or [name for name in names if _has_line(world, name)]
    if not pool:
        return names[0]
    if len(pool) == 1:
        return pool[0]
    best = pool[0]
    best_score: float | None = None
    for cand in sorted(pool):
        score = 0.0
        for other in pool:
            if other == cand:
                continue
            match = _cached_match(world, other, cand)
            score += _FAR if match is None or match.overlap <= 0 else match.mean_dev_m
        if best_score is None or score < best_score - 1.0e-6 or (
            abs(score - best_score) <= 1.0e-6 and cand < best
        ):
            best = cand
            best_score = score
    return best


def _median_miles(names: list[str], world: _World) -> float | None:
    values = []
    for name in names:
        drive = world.drives.get(name)
        if drive is None or drive.qlog_miles is None:
            continue
        values.append(float(drive.qlog_miles))
    if not values:
        return None
    values.sort()
    mid = len(values) // 2
    if len(values) % 2:
        return values[mid]
    return (values[mid - 1] + values[mid]) / 2.0


def _profile_score(world: _World, drive_name: str, rep_name: str) -> tuple[float, float] | None:
    drive = world.engagements.get(drive_name)
    rep = world.engagements.get(rep_name)
    if drive is None or rep is None:
        return None
    limit = min(len(drive.sample_counts), len(rep.sample_counts), len(drive.engaged_counts), len(rep.engaged_counts))
    diffs: list[float] = []
    for index in range(limit):
        left = drive.sample_counts[index]
        right = rep.sample_counts[index]
        if left <= 0 or right <= 0:
            continue
        diffs.append(abs((drive.engaged_counts[index] / left) - (rep.engaged_counts[index] / right)))
    drive_bins = sum(1 for count in drive.sample_counts if count > 0)
    if not diffs or drive_bins <= 0:
        return None
    return sum(diffs) / len(diffs), len(diffs) / drive_bins


def _member_counts(assigned: dict[str, Assignment]) -> dict[int, int]:
    counts: dict[int, int] = {}
    for item in assigned.values():
        if item.status == "member" and item.route_id is not None:
            counts[item.route_id] = counts.get(item.route_id, 0) + 1
    return counts


def _link_pairs(
    world: _World,
    groups: list[_Group],
    drive_counts: dict[int, int] | None = None,
) -> dict[int, int | None]:
    """Pair A→B with one B→A. The link is mutual.

    A path match beats a place-only match. More drives beat fewer drives.
    A tie uses the lower route number. Each route is used once.
    """
    numbered = [group for group in groups if group.route_id is not None]
    counts = drive_counts or {}

    def drives_of(group: _Group) -> int:
        if group.route_id in counts:
            return counts[group.route_id]
        return len(group.core)

    edges: list[tuple[int, int, int, int, int, int]] = []
    for index, left in enumerate(numbered):
        for right in numbered[index + 1 :]:
            if left.route_id == right.route_id:
                continue
            if not _opposite_places(left, right):
                continue
            geom = _reverse_geom(world, left, right)
            if left.start_place == left.end_place and not geom:
                continue
            total = drives_of(left) + drives_of(right)
            lo = min(left.route_id or 0, right.route_id or 0)
            hi = max(left.route_id or 0, right.route_id or 0)
            edges.append((0 if geom else 1, -total, lo, hi, left.route_id or 0, right.route_id or 0))
    edges.sort()
    linked: dict[int, int | None] = {group.route_id: None for group in numbered if group.route_id is not None}
    used: set[int] = set()
    for _geom, _total, _lo, _hi, left_id, right_id in edges:
        if left_id in used or right_id in used:
            continue
        linked[left_id] = right_id
        linked[right_id] = left_id
        used.add(left_id)
        used.add(right_id)
    return linked


def _opposite_places(left: _Group, right: _Group) -> bool:
    return left.start_place == right.end_place and left.end_place == right.start_place


def _reverse_geom(world: _World, left: _Group, right: _Group) -> bool:
    match = _reverse_match(world, left.rep, right.rep)
    return match is not None and _geom_ok(match, world.cfg)


def _reverse_match(world: _World, rep_name: str, other_name: str) -> TraceMatch | None:
    forward = world.traces.get(rep_name)
    backward = world.traces.get(other_name)
    if forward is None or backward is None or len(forward.points) < 2 or len(backward.points) < 2:
        return None
    reversed_points = tuple(reversed(backward.points))
    return match_traces(forward.points, reversed_points, match_m=world.cfg.match_m)


def _nearest_place(
    places: dict[int, PlaceRow],
    lat: float,
    lon: float,
    limit_m: float,
    skip: int | None = None,
) -> int | None:
    best: int | None = None
    best_d: float | None = None
    for place_id, place in places.items():
        if place_id == skip:
            continue
        dist = distance_m(place.latitude, place.longitude, lat, lon)
        if dist <= limit_m + 1.0e-4 and (best_d is None or dist < best_d):
            best = place_id
            best_d = dist
    return best


@dataclass
class _Target:
    kind: str
    route_id: int | None
    start_place: int
    end_place: int
    rep: str
    typical: float | None
    first_start_ms: int
    names: list[str]


def _targets_from_store(routes: dict[int, RouteDef], assignments: dict[str, Assignment]) -> list[_Target]:
    targets = [
        _Target(
            kind="route",
            route_id=route.route_id,
            start_place=route.start_place,
            end_place=route.end_place,
            rep=route.representative,
            typical=route.typical_miles,
            first_start_ms=route.first_start_ms,
            names=[],
        )
        for route in routes.values()
    ]
    for assignment in assignments.values():
        if assignment.status != "one_off" or assignment.start_place is None or assignment.end_place is None:
            continue
        drive_id = assignment.route_name
        targets.append(
            _Target(
                kind="one_off",
                route_id=None,
                start_place=assignment.start_place,
                end_place=assignment.end_place,
                rep=drive_id,
                typical=None,
                first_start_ms=0,
                names=[drive_id],
            )
        )
    return targets


def _attach_ends(
    route_name: str,
    world: _World,
    place_rows: dict,
    radius_m: float,
    configured: Places | None,
):
    """Join both ends. A commute-zone hit uses the configured place."""
    trace = world.traces.get(route_name)
    if trace is None or not trace.points:
        return None, None
    zone = world.cfg.commute_zone_m
    start = trace.points[0]
    start_lat, start_lon, start_role = snap_endpoint(start[0], start[1], configured, zone)
    if start_role is not None and configured is not None:
        start_place = _place_for_role(start_role, place_rows, configured, radius_m)
    else:
        start_place = _join_place(start_lat, start_lon, place_rows, radius_m)
    if len(trace.points) < 2:
        return start_place, None
    end = trace.points[-1]
    end_lat, end_lon, end_role = snap_endpoint(end[0], end[1], configured, zone)
    if end_role is not None and configured is not None:
        end_place = _place_for_role(end_role, place_rows, configured, radius_m)
    else:
        end_place = _join_place(end_lat, end_lon, place_rows, radius_m)
    return start_place, end_place


def _place_for_role(role: str, place_rows: dict, configured: Places, radius_m: float) -> int:
    """Stored place for home or work. Creates one at the configured point if needed."""
    target = configured.home if role == "home" else configured.work
    limit = target.radius_m + radius_m
    best: int | None = None
    best_d: float | None = None
    for place_id, row in place_rows.items():
        dist = distance_m(row[0], row[1], target.latitude, target.longitude)
        if dist <= limit + 1.0e-4 and (best_d is None or dist < best_d):
            best = place_id
            best_d = dist
    if best is not None:
        place_rows[best][2] += 1
        return best
    return _join_place(target.latitude, target.longitude, place_rows, radius_m)


def _join_place(lat: float, lon: float, places: dict, radius_m: float) -> int:
    best: int | None = None
    best_d: float | None = None
    for place_id, row in places.items():
        dist = distance_m(lat, lon, row[0], row[1])
        if dist <= radius_m + 1.0e-4 and (best_d is None or dist < best_d):
            best = place_id
            best_d = dist
    if best is not None:
        places[best][2] += 1
        return best
    new_id = max(places) + 1 if places else 1
    places[new_id] = [lat, lon, 1]
    return new_id


def _attach_both(world, drive, targets, assigned, start_place, end_place) -> None:
    options = [
        (target, target.rep, _target_typical(world, target))
        for target in targets
        if target.start_place == start_place and target.end_place == end_place
    ]
    picked, why = _select_candidate(world, drive, options)
    if why == "ambiguous":
        assigned[drive.route_name] = Assignment(
            drive.route_name, "fallback", None, start_place, end_place, "ambiguous"
        )
        return
    if picked is not None and picked.kind == "route":
        assigned[drive.route_name] = Assignment(
            drive.route_name, "member", picked.route_id, start_place, end_place, why
        )
        return
    if picked is not None and picked.kind == "one_off":
        _promote(world, drive, picked, targets, assigned, start_place, end_place)
        return
    target = _Target(
        kind="one_off",
        route_id=None,
        start_place=start_place,
        end_place=end_place,
        rep=drive.route_name,
        typical=None if drive.qlog_miles is None else float(drive.qlog_miles),
        first_start_ms=drive.start_time_utc_ms,
        names=[drive.route_name],
    )
    targets.append(target)
    assigned[drive.route_name] = Assignment(
        drive.route_name, "one_off", None, start_place, end_place, "one_off"
    )


def _target_typical(world: _World, target: _Target) -> float | None:
    if target.kind == "route":
        return target.typical
    if target.typical is not None:
        return target.typical
    drive = world.drives.get(target.rep)
    if drive is None or drive.qlog_miles is None:
        return None
    return float(drive.qlog_miles)


def _promote(world, drive, one_off: _Target, targets, assigned, start_place, end_place) -> None:
    names = list(one_off.names) + [drive.route_name]
    route_ids = [target.route_id for target in targets if target.route_id is not None]
    route_id = (max(route_ids) if route_ids else 0) + 1
    rep = _medoid(world, names)
    typical = _median_miles(names, world)
    first = one_off.first_start_ms or _start_of(world, one_off.rep)
    other = world.drives.get(drive.route_name)
    if other is not None:
        first = min(first, other.start_time_utc_ms) if first else other.start_time_utc_ms
    seed = world.drives.get(one_off.rep)
    if seed is not None:
        first = min(first, seed.start_time_utc_ms) if first else seed.start_time_utc_ms
    targets.remove(one_off)
    for existing in targets:
        if existing.kind != "route":
            continue
        if existing.start_place != start_place or existing.end_place != end_place:
            continue
        match = _cached_match(world, rep, existing.rep)
        if match is None or not _geom_ok(match, world.cfg):
            continue
        for name in names:
            assigned[name] = Assignment(name, "member", existing.route_id, start_place, end_place, "trace")
        return
    targets.append(
        _Target(
            kind="route",
            route_id=route_id,
            start_place=start_place,
            end_place=end_place,
            rep=rep,
            typical=typical,
            first_start_ms=first,
            names=names,
        )
    )
    for name in names:
        assigned[name] = Assignment(name, "member", route_id, start_place, end_place, "trace")


def _start_of(world: _World, route_name: str) -> int:
    drive = world.drives.get(route_name)
    if drive is None:
        return 0
    return drive.start_time_utc_ms


def _link_target_pairs(
    world: _World,
    targets: list[_Target],
    drive_counts: dict[int, int] | None = None,
) -> dict[int, int | None]:
    groups = [
        _Group(
            core=list(target.names) or [target.rep],
            start_place=target.start_place,
            end_place=target.end_place,
            rep=target.rep,
            typical=target.typical,
            first_start_ms=target.first_start_ms,
            route_id=target.route_id,
        )
        for target in targets
    ]
    return _link_pairs(world, groups, drive_counts)


def _stats(assigned: dict[str, Assignment]) -> ClusterStats:
    stats = ClusterStats()
    for assignment in assigned.values():
        if assignment.status == "excluded":
            stats.excluded += 1
        elif assignment.status == "one_off":
            stats.one_offs += 1
        elif assignment.status == "unknown":
            stats.unknown += 1
        elif assignment.status == "fallback":
            stats.fallback += 1
    stats.routes = len(
        {
            item.route_id
            for item in assigned.values()
            if item.status == "member" and item.route_id is not None
        }
    )
    return stats
