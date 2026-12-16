"""Public route pages, the filter view, and the stats JSON.

Numbers on the public site use the route mile cut, then the one-minute
engaged cut. Rates are summed raw values. The files have no coordinates,
no comma route ids, and no clock times for a drive.
"""

from __future__ import annotations

import html
import json
import math
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from op_usage import MIN_DRIVES_PER_COMMIT, SITE_VERSION
from op_usage.aggregate import WeightsLookup, aggregate_commits
from op_usage.cache import Assignment, DriveRow, EngagementRow, PlaceRow, RouteDef
from op_usage.places import Places
from op_usage.route_config import RouteConfig
from op_usage.engagement import chart_bin_counts
from op_usage.routes import display_names, home_work_place_ids, route_commit_sums, route_exclude_reason
from op_usage.site import _commit_rows, _main_table, format_drive_date, format_miles, format_pct, render_drives, render_site

_M_PER_MILE = 1609.344
_BIN_KM = 0.2

_LIST_NOTE = (
    "A drive under 1 mile is left out. "
    "A drive under 1 minute engaged is left out. "
    "The mile check is first. "
    "Engage % is engaged time divided by time not in park. "
    "Disengagements per 10 mi use the summed counts and the summed miles."
)
_FILTER_NOTE = (
    "Select Commute, one route, or All routes. "
    "Commute adds every commute route. "
    "Both directions are included. "
    "Select one or more branches. "
    "Each branch and each commit is one row. "
    "The page adds drives, miles, seconds, and disengagements. "
    "It then calculates the rates. "
    "It does not average rates."
)
_ROUTE_NOTE = (
    "The line is the share of samples with openpilot engaged. "
    "Distance starts when the car first moves. "
    "Each step is 200 m. "
    "The axis follows the route length. "
    "An older profile stops near 10 km. "
    "A current profile follows the whole drive. "
    "A mark below the line is one disengagement. "
    "n is the number of drives with samples. "
    "Each branch and each commit is its own line."
)

_FILTER_SCRIPT = r"""
    var paintToken = 0;
    fetch("stats.json").then(function (res) {
      if (!res.ok) throw new Error("missing");
      return res.json();
    }).then(renderFilter).catch(function () {
      var out = document.getElementById("filter-out");
      if (!out) return;
      var note = document.createElement("p");
      note.className = "route-note";
      note.textContent = "The stats file did not load.";
      out.appendChild(note);
    });

    function renderFilter(stats) {
      var pick = document.getElementById("route-pick");
      var boxes = document.querySelectorAll("input[name=branch]");
      function selectedBranches() {
        var names = [];
        for (var i = 0; i < boxes.length; i++) {
          if (boxes[i].checked) names.push(boxes[i].value);
        }
        return names;
      }
      function branchSummary() {
        var chosen = selectedBranches().length;
        var total = boxes.length;
        var node = document.getElementById("branch-summary");
        if (!node) return;
        var noun = chosen === 1 ? "branch" : "branches";
        node.textContent = chosen + " of " + total + " " + noun + " selected";
      }
      function draw() {
        branchSummary();
        paintFilter(stats, pick.value, selectedBranches());
      }
      pick.addEventListener("change", draw);
      for (var i = 0; i < boxes.length; i++) boxes[i].addEventListener("change", draw);
      draw();
    }

    function routeIds(stats, pick) {
      var ids = [];
      for (var i = 0; i < stats.routes.length; i++) {
        var route = stats.routes[i];
        if (pick === "all" || (pick === "commute" && route.commute) || String(route.id) === pick) {
          ids.push(route.id);
        }
      }
      return ids;
    }

    function paintFilter(stats, pick, branches) {
      var token = ++paintToken;
      var out = document.getElementById("filter-out");
      out.replaceChildren();
      if (!branches.length) {
        var empty = document.createElement("p");
        empty.className = "route-note";
        empty.textContent = "Select a branch.";
        out.appendChild(empty);
        return;
      }
      var ids = routeIds(stats, pick);
      var rows = combineRows(stats.rows, ids, branches);
      out.appendChild(filterTable(rows));
      loadCharts(ids, branches, rows, token);
    }

    function combineRows(rows, ids, branches) {
      var wanted = {};
      for (var i = 0; i < ids.length; i++) wanted[ids[i]] = true;
      var branchSet = {};
      for (var b = 0; b < branches.length; b++) branchSet[branches[b]] = true;
      var buckets = {};
      var order = [];
      for (var r = 0; r < rows.length; r++) {
        var row = rows[r];
        if (!wanted[row.route] || !branchSet[row.branch]) continue;
        var key = row.branch + "\n" + row.commit;
        if (!buckets[key]) {
          buckets[key] = {
            branch: row.branch,
            commit: row.commit,
            drives: 0,
            miles: 0,
            engagedS: 0,
            totalS: 0,
            disengagements: 0
          };
          order.push(key);
        }
        var acc = buckets[key];
        acc.drives += row.drives;
        acc.miles += row.miles;
        acc.engagedS += row.engagedS;
        acc.totalS += row.totalS;
        acc.disengagements += row.disengagements;
      }
      var combined = [];
      for (var k = 0; k < order.length; k++) combined.push(buckets[order[k]]);
      return combined;
    }

    function ratePct(row) {
      if (!row.totalS) return 0;
      return 100 * row.engagedS / row.totalS;
    }

    function per10(row) {
      if (!row.miles) return "—";
      return (row.disengagements / row.miles * 10).toFixed(2);
    }

    function filterTable(rows) {
      var table = document.createElement("table");
      table.className = "main routes";
      var head = document.createElement("thead");
      var hr = document.createElement("tr");
      var labels = ["Branch", "Commit", "Drives", "Miles", "Engage %", "Diseng./10 mi"];
      labels.forEach(function (name) {
        var th = document.createElement("th");
        th.scope = "col";
        th.textContent = name;
        hr.appendChild(th);
      });
      head.appendChild(hr);
      table.appendChild(head);
      var body = document.createElement("tbody");
      rows.forEach(function (row) {
        var tr = document.createElement("tr");
        var cells = [row.branch, (row.commit || "").slice(0, 7), String(row.drives), row.miles.toFixed(1), ratePct(row).toFixed(1) + "%", per10(row)];
        cells.forEach(function (text, index) {
          var td = document.createElement("td");
          td.setAttribute("data-label", labels[index]);
          td.textContent = text;
          tr.appendChild(td);
        });
        body.appendChild(tr);
      });
      table.appendChild(body);
      var wrap = document.createElement("div");
      wrap.className = "scroll";
      wrap.appendChild(table);
      return wrap;
    }

    function loadCharts(ids, branches, rows, token) {
      var pending = ids.map(function (id) {
        return fetch("routes/route-" + id + ".json").then(function (res) {
          if (!res.ok) return null;
          return res.json();
        }).catch(function () { return null; });
      });
      Promise.all(pending).then(function (files) {
        if (token !== paintToken) return;
        var host = document.getElementById("filter-chart");
        if (!host) {
          host = document.createElement("section");
          host.id = "filter-chart";
          host.className = "route-chart";
          document.getElementById("filter-out").appendChild(host);
        }
        host.replaceChildren();
        host.removeAttribute("data-ready");
        var payload = combinedChart(files, branches, rows);
        if (!payload.panels.length) return;
        var data = document.createElement("script");
        data.type = "application/json";
        data.className = "route-chart-data";
        data.textContent = JSON.stringify(payload);
        host.appendChild(data);
        renderRouteChart(host);
      });
    }

    function combinedChart(files, branches, rows) {
      var branchSet = {};
      for (var i = 0; i < branches.length; i++) branchSet[branches[i]] = true;
      var buckets = {};
      var cap = 10;
      files.forEach(function (file) {
        if (!file || !file.series) return;
        if (file.capKm && file.capKm > cap) cap = file.capKm;
        file.series.forEach(function (series) {
          if (!branchSet[series.branch]) return;
          var key = series.branch + "\n" + series.commit;
          if (!buckets[key]) buckets[key] = { samples: [], engaged: [], ticks: [], n: 0, branch: series.branch, commit: series.commit };
          var acc = buckets[key];
          addCounts(acc.samples, series.samples || []);
          addCounts(acc.engaged, series.engaged || []);
          (series.ticksKm || []).forEach(function (tick) { acc.ticks.push(tick); });
          acc.n += series.n || 0;
        });
      });
      var panels = [];
      rows.forEach(function (row) {
        var acc = buckets[row.branch + "\n" + row.commit];
        if (!acc || !acc.n) return;
        var y = [];
        for (var i = 0; i < acc.samples.length; i++) {
          y.push(acc.samples[i] > 0 ? acc.engaged[i] / acc.samples[i] : null);
        }
        panels.push({
          title: row.branch + " " + (row.commit || "").slice(0, 7),
          n: acc.n,
          y: y,
          ticks: acc.ticks
        });
      });
      return { binKm: 0.2, capKm: cap, panels: panels };
    }

    function addCounts(into, values) {
      for (var i = 0; i < values.length; i++) {
        if (into.length <= i) into.push(0);
        into[i] += values[i];
      }
    }
"""


def published(drive: DriveRow, cfg: RouteConfig | None = None) -> bool:
    """True when this drive is included in the public site.

    Distance is checked first. Miles are qlog miles when stored, otherwise
    comma distance. Engaged time must then reach the route threshold
    (one minute by default). The 3-minute wall-clock cut is not used.
    A drive with no git commit is left out.
    """
    settings = cfg or RouteConfig()
    if not (drive.git_commit or "").strip():
        return False
    return (
        route_exclude_reason(
            drive,
            min_miles=settings.min_miles,
            min_engaged_s=settings.min_engaged_s,
        )
        is None
    )


def combine_rows(rows: list[dict], route_ids: set[int], branches: set[str] | None = None) -> list[dict]:
    """Sum raw values for the selected routes and branches.

    One result per branch and commit. Rates are not averaged here.
    """
    buckets: dict[tuple[str, str], dict] = {}
    for row in rows:
        if int(row["route"]) not in route_ids:
            continue
        branch = str(row["branch"])
        if branches is not None and branch not in branches:
            continue
        key = (branch, str(row["commit"]))
        acc = buckets.get(key)
        if acc is None:
            acc = {
                "branch": branch,
                "commit": str(row["commit"]),
                "drives": 0,
                "miles": 0.0,
                "engagedS": 0.0,
                "totalS": 0.0,
                "disengagements": 0,
            }
            buckets[key] = acc
        acc["drives"] += int(row["drives"])
        acc["miles"] += float(row["miles"])
        acc["engagedS"] += float(row["engagedS"])
        acc["totalS"] += float(row["totalS"])
        acc["disengagements"] += int(row["disengagements"])
    return [buckets[key] for key in sorted(buckets)]


def axis_cap_km(n_bins: int, typical_miles: float | None) -> int:
    """Kilometres the route chart axis must cover. At least 10."""
    reach = max(n_bins, 1) * _BIN_KM
    route_km = 0.0 if typical_miles is None else float(typical_miles) * _M_PER_MILE / 1000.0
    return int(math.ceil(max(10.0, reach, route_km) - 1.0e-9))


def build_site_files(
    drives: list[DriveRow],
    *,
    generated_at: datetime,
    display_tz: str,
    commute_route_ids: set[str] | None,
    weights_lookup: WeightsLookup | None,
    places: Places | None,
    endpoints_by_route: dict | None,
    profiles_by_route: dict[str, EngagementRow] | None,
    assignments: dict[str, Assignment],
    route_defs: list[RouteDef],
    stored_places: dict[int, PlaceRow],
    labels: dict[int, str],
    cfg: RouteConfig | None = None,
) -> dict[str, str]:
    """Relative path to file text. The same inputs always yield the same JSON."""
    settings = cfg or RouteConfig()
    profiles = profiles_by_route or {}
    home_id, work_id = home_work_place_ids(
        stored_places,
        places,
        place_radius_m=settings.place_radius_m,
    )
    names = display_names(route_defs, home_id, work_id, labels)
    shown = [drive for drive in drives if published(drive, settings)]
    sums = route_commit_sums(shown, assignments, profiles)
    by_route = _sums_by_route(sums)
    routes_meta = []
    for route in sorted(route_defs, key=lambda item: item.route_id):
        rows = by_route.get(route.route_id, [])
        routes_meta.append(
            {
                "id": route.route_id,
                "name": names.get(route.route_id, f"Route {route.route_id}"),
                "commute": _is_commute(route, home_id, work_id),
                "drives": sum(row.drives for row in rows),
                "typicalMi": None if route.typical_miles is None else round(float(route.typical_miles), 3),
                "pair": route.pair_route_id,
            }
        )
    active_ids = {item["id"] for item in routes_meta if item["drives"] > 0}
    for item in routes_meta:
        if item["pair"] not in active_ids:
            item["pair"] = None
    routes_meta = [item for item in routes_meta if item["id"] in active_ids]
    routes_meta.sort(key=lambda item: (-item["drives"], item["id"]))
    stat_rows = [
        {
            "route": row.route_id,
            "branch": row.git_branch,
            "commit": row.git_commit,
            "drives": row.drives,
            "miles": round(row.miles, 3),
            "engagedS": round(row.engaged_s, 1),
            "totalS": round(row.total_s, 1),
            "disengagements": row.disengagements,
        }
        for row in sums
    ]
    one_offs = _one_offs(drives, assignments, settings, display_tz)
    unknown = _unknown_count(drives, assignments, settings)
    stats = {
        "version": SITE_VERSION,
        "routes": routes_meta,
        "rows": stat_rows,
        "oneOffs": [{"date": item["date"], "miles": item["miles"]} for item in one_offs],
        "unknown": unknown,
    }
    files: dict[str, str] = {}
    lead = _route_list_html(routes_meta, by_route, one_offs, unknown, settings)
    files["index.html"] = render_drives(
        drives,
        generated_at=generated_at,
        display_tz=display_tz,
        commute_route_ids=commute_route_ids,
        weights_lookup=weights_lookup,
        places=places,
        endpoints_by_route=endpoints_by_route,
        profiles_by_route=profiles,
        min_miles=settings.min_miles,
        min_drives=MIN_DRIVES_PER_COMMIT,
        min_duration_s=0.0,
        min_engaged_s=settings.min_engaged_s,
        lead=lead,
    )
    files["filter.html"] = _filter_page(
        stats,
        generated_at=generated_at,
        display_tz=display_tz,
    )
    files["stats.json"] = _dump(stats)
    for route in route_defs:
        if route.route_id not in active_ids:
            continue
        series, n_bins = _series_for_route(shown, assignments, profiles, route.route_id)
        cap = axis_cap_km(n_bins, route.typical_miles)
        payload = {"id": route.route_id, "binKm": _BIN_KM, "capKm": cap, "series": series}
        files[f"routes/route-{route.route_id}.json"] = _dump(payload)
        files[f"routes/route-{route.route_id}.html"] = _route_page(
            route,
            names,
            shown,
            assignments,
            profiles,
            series,
            cap,
            generated_at=generated_at,
            display_tz=display_tz,
            weights_lookup=weights_lookup,
            min_miles=settings.min_miles,
            min_engaged_s=settings.min_engaged_s,
            live_ids=active_ids,
        )
    return files


def write_site_files(directory: Path, files: dict[str, str]) -> Path:
    """Write the public tree. Replace each file only after the text is ready.

    Stale route pages that this build did not emit are removed.
    """
    directory.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix="op-usage-site-"))
    try:
        for rel, text in files.items():
            if ".." in Path(rel).parts:
                raise ValueError(rel)
            dest = staging / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        for rel in files:
            final = directory / rel
            final.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staging / rel, final)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    routes_dir = directory / "routes"
    keep = {Path(rel).name for rel in files if rel.startswith("routes/")}
    if routes_dir.is_dir():
        for path in routes_dir.iterdir():
            if path.is_file() and path.name not in keep and _route_file(path.name):
                path.unlink()
    return directory / "index.html"


def _route_file(name: str) -> bool:
    if not name.startswith("route-"):
        return False
    stem, dot, ext = name.rpartition(".")
    return dot == "." and ext in {"html", "json"} and stem[6:].isdigit()


def _dump(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"


def _sums_by_route(sums) -> dict[int, list]:
    found: dict[int, list] = {}
    for row in sums:
        found.setdefault(row.route_id, []).append(row)
    return found


def _is_commute(route: RouteDef, home_id: int | None, work_id: int | None) -> bool:
    if home_id is None or work_id is None or home_id == work_id:
        return False
    return {route.start_place, route.end_place} == {home_id, work_id}


def _one_offs(drives, assignments, cfg: RouteConfig, display_tz: str) -> list[dict]:
    tz = ZoneInfo(display_tz)
    rows = []
    for drive in drives:
        assignment = assignments.get(drive.route_name)
        if assignment is None or assignment.status != "one_off":
            continue
        if not published(drive, cfg):
            continue
        rows.append(
            {
                "ms": drive.start_time_utc_ms,
                "date": format_drive_date(drive.start_time_utc_ms, tz),
                "miles": round(drive.miles(), 3),
            }
        )
    rows.sort(key=lambda item: (-item["ms"], -item["miles"]))
    return rows


def _unknown_count(drives, assignments, cfg: RouteConfig) -> int:
    count = 0
    for drive in drives:
        assignment = assignments.get(drive.route_name)
        if assignment is None or assignment.status != "unknown":
            continue
        if published(drive, cfg):
            count += 1
    return count


def _route_list_html(routes_meta, by_route, one_offs, unknown: int, cfg: RouteConfig) -> str:
    parts = [
        '    <p class="route-title">Routes</p>',
        f'    <p class="route-note">{html.escape(_LIST_NOTE)}</p>',
        '    <p class="totals"><a class="hash" href="filter.html">Compare routes</a></p>',
    ]
    if routes_meta:
        body = "\n".join(
            _route_list_row(item, by_route.get(item["id"], []), cfg) for item in routes_meta
        )
        parts.append(
            "    <div class=\"scroll\">\n"
            "    <table class=\"main routes\">\n"
            "      <thead><tr>"
            "<th scope=\"col\">Route</th>"
            "<th scope=\"col\">Drives</th>"
            "<th scope=\"col\">Typical length</th>"
            "<th scope=\"col\">Engage %</th>"
            "<th scope=\"col\">Diseng./10 mi</th>"
            "<th scope=\"col\">Best branch</th>"
            "</tr></thead>\n"
            f"      <tbody>\n{body}\n      </tbody>\n"
            "    </table>\n"
            "    </div>"
        )
    else:
        parts.append('    <p class="route-title">No numbered routes yet.</p>')
    if one_offs:
        rows = "\n".join(
            f"<tr><td>{html.escape(item['date'])}</td><td class=\"num\">{format_miles(item['miles'])} mi</td></tr>"
            for item in one_offs
        )
        parts.append(
            "    <details class=\"one-offs\">\n"
            "      <summary>One-off drives</summary>\n"
            "      <table class=\"main routes\">\n"
            "        <thead><tr><th scope=\"col\">Date</th><th scope=\"col\">Length</th></tr></thead>\n"
            f"        <tbody>\n{rows}\n        </tbody>\n"
            "      </table>\n"
            "    </details>"
        )
    else:
        parts.append('    <p class="route-title">One-off drives: 0</p>')
    parts.append(f'    <p class="route-title">Unknown drives: {unknown}</p>')
    return "\n".join(parts) + "\n"


def _route_list_row(item: dict, rows: list, cfg: RouteConfig) -> str:
    drives = int(item["drives"])
    miles = sum(row.miles for row in rows)
    engaged = sum(row.engaged_s for row in rows)
    total = sum(row.total_s for row in rows)
    dis = sum(row.disengagements for row in rows)
    typical = "—" if item["typicalMi"] is None else f"{format_miles(item['typicalMi'])} mi"
    name = html.escape(item["name"])
    href = f"routes/route-{item['id']}.html"
    return (
        "        <tr>"
        f'<td data-label="Route"><a class="hash" href="{href}">{name}</a></td>'
        f'<td class="num" data-label="Drives">{drives}</td>'
        f'<td class="num" data-label="Length">{html.escape(typical)}</td>'
        f'<td class="num" data-label="Engage %">{html.escape(_pct(engaged, total))}</td>'
        f'<td class="num" data-label="Diseng./10 mi">{html.escape(_per_10(dis, miles))}</td>'
        f'<td data-label="Best branch">{html.escape(_best_branch(rows, cfg))}</td>'
        "</tr>"
    )


def _pct(engaged: float, total: float) -> str:
    if total <= 0:
        return "0.0%"
    return format_pct(100.0 * engaged / total)


def _per_10(disengagements: int, miles: float) -> str:
    if miles <= 0:
        return "—"
    return f"{disengagements / miles * 10:.2f}"


def _best_branch(rows: list, cfg: RouteConfig | None = None) -> str:
    minimum = 3 if cfg is None else int(cfg.best_min_drives)
    buckets: dict[str, list[float]] = {}
    for row in rows:
        name = row.git_branch or "unknown"
        bucket = buckets.setdefault(name, [0.0, 0.0, 0.0])
        bucket[0] += row.drives
        bucket[1] += row.engaged_s
        bucket[2] += row.total_s
    buckets = {name: values for name, values in buckets.items() if values[0] >= minimum}
    if not buckets:
        return "—"

    def sort_key(item: tuple[str, list[float]]) -> tuple[float, float, str]:
        name, (drives, engaged, total) = item
        pct = 0.0 if total <= 0 else engaged / total
        return (-pct, -drives, name)

    name, (drives, _engaged, _total) = min(buckets.items(), key=sort_key)
    return f"{name} (n={int(drives)})"


def _filter_page(stats: dict, *, generated_at: datetime, display_tz: str) -> str:
    options = [
        '<option value="commute">Commute</option>',
        '<option value="all">All routes</option>',
    ]
    branches: list[str] = []
    seen: set[str] = set()
    for row in stats["rows"]:
        if row["branch"] not in seen:
            seen.add(row["branch"])
            branches.append(row["branch"])
    for route in stats["routes"]:
        options.append(
            f'<option value="{int(route["id"])}">{html.escape(str(route["name"]))}</option>'
        )
    checks = []
    for branch in sorted(branches):
        safe = html.escape(branch)
        checks.append(
            f'<label><input type="checkbox" name="branch" value="{safe}" checked> {safe}</label>'
        )
    if not checks:
        checks.append("<p>No branches yet.</p>")
    body = (
        '    <p class="totals"><a class="hash" href="index.html">All stats</a></p>\n'
        '    <p class="section">Compare routes</p>\n'
        f'    <p class="route-note">{html.escape(_FILTER_NOTE)}</p>\n'
        '    <form class="filter-controls">\n'
        '      <label>Route\n'
        f'        <select id="route-pick" name="route">{"".join(options)}</select>\n'
        "      </label>\n"
        '      <details class="branch-picker">\n'
        f'        <summary><span id="branch-summary">{len(branches)} of {len(branches)} branches selected</span></summary>\n'
        '        <fieldset class="branches">\n'
        "          <legend>Branches</legend>\n"
        f'          {"".join(checks)}\n'
        "        </fieldset>\n"
        "      </details>\n"
        "    </form>\n"
        '    <div id="filter-out"></div>\n'
    )
    return render_site(
        [],
        generated_at=generated_at,
        display_tz=display_tz,
        lead=body,
        title="Compare routes",
        extra_script=_FILTER_SCRIPT,
        skip_tables=True,
    )


def _series_for_route(drives, assignments, profiles, route_id: int):
    groups: dict[tuple[str, str], list[DriveRow]] = {}
    for drive in drives:
        assignment = assignments.get(drive.route_name)
        if assignment is None or assignment.route_id != route_id:
            continue
        if assignment.status not in ("member", "fallback"):
            continue
        key = (drive.git_branch or "", drive.git_commit or "")
        groups.setdefault(key, []).append(drive)
    series = []
    max_bins = 0
    for branch, commit in sorted(groups):
        ticks: list[float] = []
        used = []
        for drive in groups[(branch, commit)]:
            profile = profiles.get(drive.route_name)
            if profile is None or not profile.sample_counts or sum(profile.sample_counts) <= 0:
                continue
            used.append(profile)
            ticks.extend(round(meters / 1000.0, 3) for meters in profile.disengage_m)
        if not used:
            continue
        samples, engaged = chart_bin_counts(used)
        n = len(used)
        max_bins = max(max_bins, len(samples))
        series.append(
            {
                "branch": branch,
                "commit": commit,
                "n": n,
                "samples": samples,
                "engaged": engaged,
                "ticksKm": ticks,
            }
        )
    return series, max_bins


def _route_page(
    route: RouteDef,
    names: dict[int, str],
    drives: list[DriveRow],
    assignments: dict[str, Assignment],
    profiles: dict[str, EngagementRow],
    series: list[dict],
    cap: int,
    *,
    generated_at: datetime,
    display_tz: str,
    weights_lookup: WeightsLookup | None,
    min_miles: float,
    min_engaged_s: float,
    live_ids: set[int] | None = None,
) -> str:
    name = names.get(route.route_id, f"Route {route.route_id}")
    members = _route_members(drives, assignments, route.route_id)
    rows = aggregate_commits(
        members,
        min_miles=min_miles,
        min_duration_s=0.0,
        min_engaged_s=min_engaged_s,
        weights_lookup=weights_lookup,
    )
    tz = ZoneInfo(display_tz)
    chart = _chart_html(name, series, cap)
    pair = ""
    pair_ok = route.pair_route_id is not None and route.pair_route_id in names
    if live_ids is not None:
        pair_ok = pair_ok and route.pair_route_id in live_ids
    if pair_ok and route.pair_route_id is not None:
        pair = (
            '    <p class="route-note">Return route: '
            f'<a class="hash" href="route-{route.pair_route_id}.html">'
            f'{html.escape(names[route.pair_route_id])}</a></p>\n'
        )
    table = _main_table(_commit_rows(rows, tz)) if rows else '    <p class="section">No drives pass the filter.</p>\n'
    body = (
        '    <p class="totals"><a class="hash" href="../index.html">All stats</a>'
        ' · <a class="hash" href="../filter.html">Compare routes</a></p>\n'
        f'    <p class="route-title">{html.escape(name)}</p>\n'
        f"{pair}"
        f"{chart}"
        f"{table}"
    )
    return render_site(
        [],
        generated_at=generated_at,
        display_tz=display_tz,
        lead=body,
        title=name,
        skip_tables=True,
    )


def _route_members(drives, assignments, route_id: int) -> list[DriveRow]:
    found = []
    for drive in drives:
        assignment = assignments.get(drive.route_name)
        if assignment is None or assignment.route_id != route_id:
            continue
        if assignment.status in ("member", "fallback"):
            found.append(drive)
    return found


def _chart_html(name: str, series: list[dict], cap: int) -> str:
    panels = []
    for item in series:
        samples = item["samples"]
        engaged = item["engaged"]
        fractions = []
        for index, count in enumerate(samples):
            if count <= 0:
                fractions.append(None)
            else:
                fractions.append(round(engaged[index] / count, 4))
        short = (item["commit"] or "")[:7]
        panels.append(
            {
                "title": f"{item['branch']} {short}".strip(),
                "n": item["n"],
                "y": fractions,
                "ticks": item["ticksKm"],
            }
        )
    if not panels:
        return ""
    payload = {"binKm": _BIN_KM, "capKm": cap, "panels": panels}
    text = json.dumps(payload, separators=(",", ":")).replace("<", "\\u003c")
    return (
        '<section class="route-chart">'
        f'<p class="route-title">Engagement along {html.escape(name)}</p>'
        f'<p class="route-note">{html.escape(_ROUTE_NOTE)}</p>'
        f'<script type="application/json" class="route-chart-data">{text}</script>'
        "</section>\n"
    )

