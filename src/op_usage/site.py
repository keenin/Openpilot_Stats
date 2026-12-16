"""Generate a single static index.html. No browser calls to comma."""

from __future__ import annotations

import html
import json
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from op_usage import MIN_DRIVES_PER_COMMIT, MIN_DURATION_S, MIN_MILES, SITE_VERSION
from op_usage.aggregate import (
    CommitRow,
    DriveView,
    WeightsLookup,
    aggregate_commits,
    is_master_branch,
)
from op_usage.confidence import mean_interval
from op_usage.cache import DriveRow, EngagementRow, RouteEndpoints
from op_usage.commute import partition_by_places, partition_drives, previous_end_hints
from op_usage.engagement import BranchChart, build_branch_chart, chart_payload
from op_usage.places import Places
from op_usage.weights import github_owner_repo

# Simplified technical English. Short sentences. One fact each.
_ROUTE_NOTE = (
    "The line shows the share of samples with openpilot engaged. "
    "Distance starts when the car first moves. "
    "Each step is 200 m. "
    "The chart stops near 10 km. "
    "A mark below the line is one disengagement. "
    "n is the number of drives in that panel."
)


def render_site(
    commits: list[CommitRow],
    *,
    generated_at: datetime,
    display_tz: str,
    commute: list[CommitRow] | None = None,
    other: list[CommitRow] | None = None,
    charts: dict[tuple[str, str, str], BranchChart] | None = None,
    lead: str = "",
    title: str = "Openpilot Stats",
    extra_script: str = "",
    skip_tables: bool = False,
) -> str:
    """One table, or commute beside non-commute when ``commute`` is not None.

    ``commute is None`` keeps the original page: ``commits`` is the only
    table. When ``commute`` is a list (empty is fine), that list is the
    left column, ``other`` is the right, and rows share one group order.
    A missing group is a blank slot so the other side stays aligned.
    ``commits`` is the unsplit grouping used for the Combined line.
    ``charts`` are commute groups only. Each one is drawn inside that
    group's drive list, and only after the row is opened.
    """
    tz = ZoneInfo(display_tz)
    generated_local = generated_at.astimezone(tz)
    stamp = generated_local.strftime("%Y-%m-%d %H:%M %Z")
    if skip_tables:
        body = ""
    elif commute is None:
        body = _main_table(_commit_rows(commits, tz))
    else:
        other_rows = [] if other is None else other
        body = _split_columns(commute, other_rows, commits, tz, charts or {})
    return _PAGE.format(
        stamp=html.escape(stamp),
        body=lead + body,
        version=html.escape(SITE_VERSION),
        title=html.escape(title),
        extra_script=extra_script,
    )


def render_drives(
    drives: list[DriveRow],
    *,
    generated_at: datetime,
    display_tz: str,
    commute_route_ids: set[str] | None = None,
    weights_lookup: WeightsLookup | None = None,
    min_miles: float = MIN_MILES,
    min_drives: int = MIN_DRIVES_PER_COMMIT,
    places: Places | None = None,
    endpoints_by_route: dict[str, RouteEndpoints] | None = None,
    profiles_by_route: dict[str, EngagementRow] | None = None,
    min_duration_s: float = MIN_DURATION_S,
    min_engaged_s: float = 0.0,
    lead: str = "",
    title: str = "Openpilot Stats",
    extra_script: str = "",
) -> str:
    """Group drives and render HTML.

    ``places`` uses the commute cascade (zones, then distance and time,
    with a missing start filled from the previous drive's stored end).
    The route-id list is the fallback when a drive has no usable fix.
    ``commute_route_ids is None`` and no places file is one table.
    A route-id set, including an empty one, splits commute vs non-commute.
    Combined is the unsplit groups: every drive the single table would
    have shown. Coordinates are not written into the page.
    A commute chart is added only when ``profiles_by_route`` is set and
    that branch passes the drive gate. The chart data is distance and
    engagement. The SVG is built in the browser when the row opens.
    """
    grouped = {
        "min_miles": min_miles,
        "min_drives": min_drives,
        "weights_lookup": weights_lookup,
        "min_duration_s": min_duration_s,
        "min_engaged_s": min_engaged_s,
    }
    page = {
        "lead": lead,
        "title": title,
        "extra_script": extra_script,
    }
    commits = aggregate_commits(drives, **grouped)
    if places is None:
        if commute_route_ids is None:
            return render_site(commits, generated_at=generated_at, display_tz=display_tz, **page)
        commute_drives, other_drives = partition_drives(drives, commute_route_ids)
    else:
        ids = set() if commute_route_ids is None else commute_route_ids
        commute_drives, other_drives = partition_by_places(
            drives,
            places,
            endpoints_by_route or {},
            ids,
            display_tz=display_tz,
        )
    commute_rows = aggregate_commits(commute_drives, **grouped)
    charts = _commute_charts(
        commute_rows,
        drives,
        profiles_by_route,
        places,
        endpoints_by_route or {},
        display_tz,
        min_duration_s=min_duration_s,
        min_engaged_s=min_engaged_s,
    )
    return render_site(
        commits,
        generated_at=generated_at,
        display_tz=display_tz,
        commute=commute_rows,
        other=aggregate_commits(other_drives, **grouped),
        charts=charts,
        **page,
    )


def write_site(path: Path, html_text: str) -> Path:
    """Write index.html via a temp file in the same directory, then replace.

    A failure before the replace leaves any previous index.html in place.
    """
    path.mkdir(parents=True, exist_ok=True)
    index = path / "index.html"
    tmp = index.with_name(f".{index.name}.tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(html_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, index)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return index


def format_duration(seconds: float) -> str:
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_pct(pct: float) -> str:
    return f"{pct:.1f}%"


def format_miles(miles: float) -> str:
    return f"{miles:,.1f}"


_SINGLE_DRIVE = "single drive, no reliability data"


def engaged_reliability(commit: CommitRow) -> str | None:
    """Time-weighted engage % and a 95% range, or the single-drive label.

    The mean weights each drive by its Engage % denominator (not-in-park
    seconds, or wall-clock when that integral is missing), so the number
    matches the Engage % column for the same drives. The range is a
    Student-t interval on the logit of each drive's percentage, transformed
    back to percent, so the ends stay inside 0–100. One drive returns that
    drive's percentage and the label, with no range. None means there is
    nothing to add (no drives, or the weights sum to zero).
    """
    interval = mean_interval(
        tuple(d.engage_pct for d in commit.drives),
        tuple(d.not_in_park_time_s for d in commit.drives),
    )
    if interval.n == 1:
        return f"{format_pct(interval.mean)} {_SINGLE_DRIVE}"
    if interval.low is None or interval.high is None:
        return None
    return (
        f"avg per drive {format_pct(interval.mean)} "
        f"(range {format_pct(interval.low)}-{format_pct(interval.high)})"
    )


@dataclass(frozen=True)
class SectionStats:
    """Sums over the commit rows a table actually shows.

    Engage % is engaged / not_in_park over those sums, same as a CommitRow.
    """

    drive_count: int
    total_miles: float
    engaged_time_s: float
    override_time_s: float
    not_in_park_time_s: float

    @property
    def engage_pct(self) -> float:
        if self.not_in_park_time_s <= 0:
            return 0.0
        return 100.0 * self.engaged_time_s / self.not_in_park_time_s


def section_stats(commits: list[CommitRow]) -> SectionStats:
    return SectionStats(
        drive_count=sum(c.drive_count for c in commits),
        total_miles=sum(c.total_miles for c in commits),
        engaged_time_s=sum(c.engaged_time_s for c in commits),
        override_time_s=sum(c.override_time_s for c in commits),
        not_in_park_time_s=sum(c.not_in_park_time_s for c in commits),
    )


def format_section_stats(stats: SectionStats) -> str:
    label = "1 drive" if stats.drive_count == 1 else f"{stats.drive_count} drives"
    return (
        f"{label} · {format_miles(stats.total_miles)} mi · "
        f"{format_duration(stats.engaged_time_s)} engaged · "
        f"{format_duration(stats.override_time_s)} override · "
        f"{format_pct(stats.engage_pct)}"
    )


def format_date_range(first_ms: int, last_ms: int, tz: ZoneInfo) -> str:
    first = _local(first_ms, tz)
    last = _local(last_ms, tz)
    if first.date() == last.date():
        return first.strftime("%b %-d, %Y")
    if first.year == last.year:
        return f"{first.strftime('%b %-d')} → {last.strftime('%b %-d, %Y')}"
    return f"{first.strftime('%b %-d, %Y')} → {last.strftime('%b %-d, %Y')}"


def format_drive_date(ms: int, tz: ZoneInfo) -> str:
    """Calendar day only. The public page does not show the clock time."""
    return _local(ms, tz).strftime("%Y-%m-%d")


def _local(ms: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).astimezone(tz)


def commit_url(remote: str, full_hash: str) -> str | None:
    if not full_hash:
        return None
    repo = github_owner_repo(remote)
    if not repo:
        return None
    return f"https://github.com/{repo}/commit/{full_hash}"


def _hash_title(commit: CommitRow) -> str:
    last = commit.git_commit
    first = commit.era_first_commit or last
    if first and last and first.lower() != last.lower():
        return f"{first} … {last}"
    return last


def _section_caption(title: str, stats: SectionStats) -> str:
    return f"{title} · {format_section_stats(stats)}"


def _commit_rows(commits: list[CommitRow], tz: ZoneInfo) -> str:
    return "\n".join(_commit_block(c, tz) for c in commits)


def group_key(row: CommitRow) -> tuple[str, str, str]:
    """Identity shared by the two sides of one group.

    Other branches are one row per SHA, so the SHA lines up even when the
    two sides show different branch labels. A master row is a weights era;
    the commit span on the row (first SHA, last SHA) is the key.
    """
    last = (row.git_commit or "").lower()
    first = (row.era_first_commit or row.git_commit or "").lower()
    if is_master_branch(row.git_branch):
        return ("master", first, last)
    return ("sha", last, "")


def aligned_group_rows(
    commute: list[CommitRow],
    other: list[CommitRow],
) -> list[tuple[CommitRow | None, CommitRow | None]]:
    """Pairs in one order: newest last-drive on either side first.

    The side that does not have a group is None. The page renders that as
    a blank slot so the following groups stay on the same row.
    """
    left = {group_key(row): row for row in commute}
    right = {group_key(row): row for row in other}

    def newest(key: tuple[str, str, str]) -> int:
        times = [side[key].last_drive_ms for side in (left, right) if key in side]
        return max(times) if times else 0

    keys = sorted(set(left) | set(right), key=lambda key: (-newest(key), key))
    return [(left.get(key), right.get(key)) for key in keys]


def _commute_charts(
    rows: list[CommitRow],
    drives: list[DriveRow],
    profiles: dict[str, EngagementRow] | None,
    places: Places | None,
    endpoints: dict[str, RouteEndpoints],
    display_tz: str,
    min_duration_s: float = MIN_DURATION_S,
    min_engaged_s: float = 0.0,
) -> dict[tuple[str, str, str], BranchChart]:
    """One chart per commute group that passes the gate. Own drives only."""
    if profiles is None or places is None:
        return {}
    hints = previous_end_hints(drives, endpoints)
    by_route = {drive.route_name: drive for drive in drives}
    charts: dict[tuple[str, str, str], BranchChart] = {}
    for row in rows:
        members = [
            by_route[view.route_name]
            for view in row.drives
            if view.route_name in by_route
        ]
        chart = build_branch_chart(
            members,
            profiles=profiles,
            places=places,
            endpoints_by_route=endpoints,
            hints=hints,
            display_tz=display_tz,
            min_duration_s=min_duration_s,
            min_engaged_s=min_engaged_s,
        )
        if chart is not None:
            charts[group_key(row)] = chart
    return charts


def _chart_section(chart: BranchChart) -> str:
    """Numbers only. The SVG is built when the row opens."""
    payload = json.dumps(chart_payload(chart), separators=(",", ":")).replace("<", "\\u003c")
    return (
        '<section class="route-chart">'
        '<p class="route-title">Engagement along the route</p>'
        f'<p class="route-note">{html.escape(_ROUTE_NOTE)}</p>'
        f'<script type="application/json" class="route-chart-data">{payload}</script>'
        "</section>"
    )


def _split_columns(
    commute: list[CommitRow],
    other: list[CommitRow],
    combined: list[CommitRow],
    tz: ZoneInfo,
    charts: dict[tuple[str, str, str], BranchChart],
) -> str:
    parts = [
        '    <div class="columns">',
        _section_label("commute", "Commute", commute),
        _section_label("other", "Non-commute", other),
        _colhead("commute"),
        _colhead("other"),
    ]
    for left, right in aligned_group_rows(commute, other):
        chart_html = ""
        if left is not None:
            chart = charts.get(group_key(left))
            if chart is not None:
                chart_html = _chart_section(chart)
        parts.append(_slot(left, tz, "commute", chart_html))
        parts.append(_slot(right, tz, "other"))
    parts.append("    </div>")
    combined_line = html.escape(_section_caption("Combined", section_stats(combined)))
    parts.append(f'    <p class="totals">{combined_line}</p>')
    return "\n".join(parts)


def _section_label(side: str, title: str, rows: list[CommitRow]) -> str:
    caption = html.escape(_section_caption(title, section_stats(rows)))
    return f'      <p class="section {side}">{caption}</p>'


def _colhead(side: str) -> str:
    return (
        f'      <div class="colhead {side}">\n'
        f'        <table class="main">\n'
        f"{_COLS}\n"
        f"{_THEAD}\n"
        f"        </table>\n"
        f"      </div>"
    )


def _slot(row: CommitRow | None, tz: ZoneInfo, side: str, chart_html: str = "") -> str:
    if row is None:
        return f'      <div class="slot {side} empty"></div>'
    return (
        f'      <div class="slot {side}">\n'
        f'        <table class="main">\n'
        f"{_COLS}\n"
        f"          {_commit_block(row, tz, group=side, chart_html=chart_html)}\n"
        f"        </table>\n"
        f"      </div>"
    )


def _main_table(rows: str, caption: str | None = None) -> str:
    # Label sits outside the table. table.main uses overflow:hidden for the
    # rounded card, which would clip a <caption>.
    label = ""
    if caption:
        label = f'    <p class="section">{html.escape(caption)}</p>\n'
    return (
        f"{label}"
        f'    <table class="main">\n'
        f"{_THEAD}\n"
        f"      {rows}\n"
        f"    </table>"
    )


_COLS = """          <colgroup>
            <col style="width:20%">
            <col style="width:13%">
            <col style="width:17%">
            <col style="width:8%">
            <col style="width:9%">
            <col style="width:12%">
            <col style="width:11%">
            <col style="width:10%">
          </colgroup>"""


_THEAD = """      <thead>
        <tr>
          <th scope="col">Branch</th>
          <th scope="col">Commit</th>
          <th scope="col">Date range</th>
          <th scope="col">Drives</th>
          <th scope="col">Miles</th>
          <th scope="col">Engaged time</th>
          <th scope="col" title="Connect gray / selfdriveState.overriding while engaged">Override</th>
          <th scope="col" title="engaged time / time not in Park, summed for the group. The line under the row is the time-weighted average and a 95% confidence range">Engage %</th>
        </tr>
      </thead>"""


def _commit_block(
    commit: CommitRow,
    tz: ZoneInfo,
    *,
    group: str = "",
    chart_html: str = "",
) -> str:
    url = commit_url(commit.git_remote, commit.git_commit)
    short = html.escape(commit.short_hash)
    full = html.escape(_hash_title(commit))
    if url:
        hash_html = (
            f'<a class="hash" href="{html.escape(url)}" title="{full}" '
            f'target="_blank" rel="noopener noreferrer">{short}</a>'
        )
    else:
        hash_html = f'<span class="hash" title="{full}">{short}</span>'
    cid = html.escape(commit.git_commit)
    nested = "\n".join(_drive_row(d, tz) for d in reversed(commit.drives))
    side = {"commute": "Commute", "other": "Non-commute"}.get(group, "")
    noun = "drive" if commit.drive_count == 1 else "drives"
    label = html.escape(
        " ".join(
            part
            for part in (
                str(commit.drive_count),
                side,
                commit.git_branch,
                commit.short_hash,
                noun,
            )
            if part
        )
    )
    detail_id = html.escape(
        f"drives-{group or 'all'}-{commit.git_commit}-{commit.first_drive_ms}"
    )
    note = engaged_reliability(commit)
    note_row = ""
    if note:
        note_row = (
            '<tr class="reliability-row">'
            f'<td colspan="8"><span class="reliability">{note}</span></td>'
            "</tr>"
        )
    return f"""
    <tbody class="commit" data-commit="{cid}">
      <tr>
        <td class="branch">{html.escape(commit.git_branch)}</td>
        <td class="mono">{hash_html}</td>
        <td>{html.escape(format_date_range(commit.first_drive_ms, commit.last_drive_ms, tz))}</td>
        <td>
          <button type="button" class="expand" aria-expanded="false" aria-controls="{detail_id}" aria-label="{label}" data-target="{cid}">
            {commit.drive_count}
          </button>
        </td>
        <td class="num">{format_miles(commit.total_miles)}</td>
        <td class="num">{format_duration(commit.engaged_time_s)}</td>
        <td class="num">{format_duration(commit.override_time_s)}</td>
        <td class="num pct">{format_pct(commit.engage_pct)}</td>
      </tr>
      {note_row}
      <tr class="detail" id="{detail_id}" hidden>
        <td colspan="8">
          <table class="nested">
            <thead>
              <tr><th scope="col">Drive</th><th scope="col">Miles</th><th scope="col" title="engaged time / time not in Park">Engage %</th></tr>
            </thead>
            <tbody>
              {nested}
            </tbody>
          </table>
          {chart_html}
        </td>
      </tr>
    </tbody>
    """


def _drive_row(drive: DriveView, tz: ZoneInfo) -> str:
    return (
        f"<tr>"
        f"<td>{html.escape(format_drive_date(drive.start_time_utc_ms, tz))}</td>"
        f"<td class='num'>{format_miles(drive.length_miles)}</td>"
        f"<td class='num'>{format_pct(drive.engage_pct)}</td>"
        f"</tr>"
    )


_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <link rel="icon" href="data:,">
  <meta name="color-scheme" content="dark">
  <meta name="text-scale" content="scale">
  <title>{title}</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #0f1218;
      --card: #171b24;
      --ink: #e7ebf0;
      --muted: #8b93a2;
      --line: #2a3140;
      --accent: #3dde7a;
      --btn: #222838;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Segoe UI", system-ui, sans-serif;
      background: var(--bg);
      color: var(--ink);
      line-height: 1.45;
    }}
    main {{
      max-width: 1080px;
      margin: 0 auto;
      padding: 1.5rem 1rem 2.5rem;
    }}
    main:has(.columns) {{
      max-width: 1600px;
    }}
    .columns {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) minmax(0, 1fr);
      column-gap: 1.5rem;
      row-gap: 0.55rem;
      align-items: stretch;
    }}
    .columns table.main {{
      table-layout: fixed;
      width: 100%;
    }}
    .columns table.main th,
    .columns table.main td {{
      padding-inline: 0.4rem;
    }}
    .columns .branch {{
      word-break: normal;
      overflow-wrap: break-word;
    }}
    .slot.empty {{
      background: var(--card);
      border-radius: 10px;
      min-height: 2.75rem;
    }}
    table.main {{
      width: 100%;
      border-collapse: collapse;
      background: var(--card);
      border-radius: 10px;
      overflow: hidden;
    }}
    table.main thead th {{
      text-align: start;
      font-size: 0.75rem;
      letter-spacing: 0.04em;
      text-transform: uppercase;
      color: var(--muted);
      font-weight: 600;
      padding-block: 0.65rem;
      padding-inline: 0.8rem;
      border-bottom: 1px solid var(--line);
    }}
    table.main td {{
      padding-block: 0.6rem;
      padding-inline: 0.8rem;
      border-bottom: 1px solid var(--line);
      vertical-align: top;
    }}
    .branch {{ word-break: break-all; }}
    .mono, .hash {{
      font-family: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
      font-size: 0.92rem;
    }}
    a.hash {{ color: var(--accent); text-decoration: none; }}
    a.hash:focus-visible {{ text-decoration: underline; }}
    @media (hover: hover) {{
      a.hash:hover {{ text-decoration: underline; }}
    }}
    .num {{ font-variant-numeric: tabular-nums; }}
    tbody.commit:has(tr.reliability-row) > tr:first-child td {{
      border-bottom-color: transparent;
      padding-bottom: 0.15rem;
    }}
    tr.reliability-row td {{
      padding-top: 0;
      padding-bottom: 0.65rem;
      border-bottom: 1px solid var(--line);
    }}
    .reliability {{
      color: var(--muted);
      font-size: 0.75rem;
      font-weight: 400;
      line-height: 1.3;
    }}
    .pct {{ color: var(--accent); font-weight: 650; }}
    button.expand {{
      background: var(--btn);
      color: var(--ink);
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 0.1rem 0.65rem;
      cursor: pointer;
      font: inherit;
      font-variant-numeric: tabular-nums;
    }}
    button.expand:focus-visible,
    button.expand[aria-expanded="true"] {{
      border-color: var(--accent);
      color: var(--accent);
    }}
    @media (hover: hover) {{
      button.expand:hover {{
        border-color: var(--accent);
        color: var(--accent);
      }}
    }}
    @media (forced-colors: active) {{
      button.expand[aria-expanded="true"] {{
        outline: 2px solid Highlight;
      }}
    }}
    table.nested {{
      width: 100%;
      border-collapse: collapse;
      background: #12161e;
      border-radius: 8px;
    }}
    table.nested th, table.nested td {{
      padding-block: 0.35rem;
      padding-inline: 0.55rem;
      font-size: 0.88rem;
      border-bottom: 1px solid var(--line);
    }}
    .updated {{
      color: var(--muted);
      font-size: 0.8rem;
      margin: 0.7rem 0.15rem 0;
    }}
    p.section {{
      margin: 0 0.15rem 0.45rem;
      font-size: 0.95rem;
      font-weight: 650;
    }}
    .totals {{
      margin: 1rem 0.15rem 0;
      font-size: 0.95rem;
      font-weight: 650;
    }}
    @media (max-width: 72em) {{
      .columns {{
        display: flex;
        flex-direction: column;
      }}
      .columns .commute {{ order: 0; }}
      .columns .other {{ order: 1; }}
      .slot.empty {{ display: none; }}
      .colhead {{ display: none; }}
      p.section.other {{ margin-top: 1.35rem; }}
      table.main thead {{ display: none; }}
      table.main, table.main tbody, table.main tr, table.main td {{ display: block; width: 100%; }}
      table.main tr.detail[hidden] {{ display: none; }}
      table.main td {{ border-bottom: none; padding: 0.2rem 0.8rem; }}
      table.main tbody.commit {{ border-bottom: 1px solid var(--line); padding: 0.5rem 0; }}
    }}
    .route-chart {{
      margin-top: 0.85rem;
      max-width: 100%;
      container: route-chart / inline-size;
    }}
    .route-title {{
      margin: 0 0 0.35rem;
      font-size: 1rem;
      font-weight: 650;
    }}
    .route-note, .route-marks {{
      margin: 0 0 0.75rem;
      font-size: 1rem;
      line-height: 1.45;
    }}
    .route-panels {{
      display: grid;
      gap: 1rem;
    }}
    @container route-chart (inline-size > 40rem) {{
      .route-panels {{ grid-template-columns: 1fr 1fr; }}
    }}
    .route-panel {{
      margin: 0;
      min-width: 0;
    }}
    .route-panel figcaption {{
      font-size: 1rem;
      font-weight: 650;
      margin: 0 0 0.3rem;
    }}
    .route-chart svg {{
      width: 100%;
      height: auto;
      display: block;
      color: var(--ink);
    }}
    .route-axis {{ stroke: var(--line); stroke-width: 1; fill: none; }}
    .route-line {{
      fill: none;
      stroke: var(--accent);
      stroke-width: 2;
      stroke-linejoin: round;
      stroke-linecap: round;
    }}
    .route-chart circle.route-line {{ fill: var(--accent); }}
    .route-tick {{ stroke: #e6b15a; stroke-width: 1.5; }}
    .route-label {{
      fill: currentColor;
      font-size: 13px;
      font-family: "Segoe UI", system-ui, sans-serif;
    }}
    .route-chart summary {{
      min-block-size: 1.5rem;
      cursor: pointer;
    }}
    .route-values {{
      width: 100%;
      border-collapse: collapse;
      margin-top: 0.35rem;
    }}
    .route-values th, .route-values td {{
      text-align: start;
      padding: 0.3rem 0.45rem;
      border-bottom: 1px solid var(--line);
      font-variant-numeric: tabular-nums;
    }}
    @media (pointer: coarse) {{
      .route-chart summary {{ min-block-size: 2.75rem; }}
      details.one-offs summary {{ min-block-size: 2.75rem; }}
    }}
    .scroll {{
      overflow-x: auto;
      max-width: 100%;
    }}
    details.one-offs {{
      margin: 1rem 0.15rem;
    }}
    details.one-offs summary {{
      cursor: pointer;
      font-weight: 650;
    }}
    .filter-controls {{
      display: grid;
      gap: 0.8rem;
      margin: 0 0.15rem 1rem;
    }}
    .filter-controls select,
    .filter-controls label {{
      font: inherit;
      font-size: 1rem;
    }}
    .filter-controls select {{
      display: block;
      margin-top: 0.25rem;
      min-block-size: 2.75rem;
      max-width: 100%;
      background: var(--btn);
      color: var(--ink);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 0.3rem 0.5rem;
    }}
    fieldset.branches {{
      border: 1px solid var(--line);
      border-radius: 8px;
      margin: 0;
      padding: 0.6rem 0.8rem;
    }}
    fieldset.branches label {{
      display: flex;
      align-items: center;
      gap: 0.5rem;
      min-block-size: 2.75rem;
    }}
    details.branch-picker {{
      margin: 0;
    }}
    details.branch-picker summary {{
      cursor: pointer;
      font-weight: 650;
      min-block-size: 2.75rem;
    }}
    @media (max-width: 72em) {{
      table.main.routes {{ display: table; width: 100%; }}
      table.main.routes thead {{ display: table-header-group; }}
      table.main.routes tbody {{ display: table-row-group; }}
      table.main.routes tr {{ display: table-row; }}
      table.main.routes th,
      table.main.routes td {{
        display: table-cell;
        width: auto;
        border-bottom: 1px solid var(--line);
      }}
    }}
    @media (max-width: 42rem) {{
      table.main.routes thead {{ display: none; }}
      table.main.routes,
      table.main.routes tbody,
      table.main.routes tr {{ display: block; width: 100%; }}
      table.main.routes tr {{
        padding-block: 0.35rem;
        border-bottom: 1px solid var(--line);
      }}
      table.main.routes td {{
        display: flex;
        justify-content: space-between;
        gap: 0.75rem;
        width: auto;
        border-bottom: none;
        padding-block: 0.2rem;
      }}
      table.main.routes td::before {{
        content: attr(data-label);
        color: var(--muted);
        font-weight: 650;
      }}
    }}
    @media (forced-colors: active) {{
      .route-line, .route-tick, .route-axis {{ stroke: CanvasText; }}
    }}
  </style>
</head>
<body>
  <main>
{body}
    <p class="updated">Updated {stamp}</p>
    <p class="updated">Override is Connect gray (selfdriveState.overriding) while engaged, in seconds.</p>
    <p class="updated">When a group has two or more drives, the line under the row is a 95% confidence range around the time-weighted average engage percentage, the same ratio as the Engage % column. One drive has no range. Drives on the same route are correlated, so the real uncertainty is larger than this range.</p>
    <p class="updated">Version {version}</p>
  </main>
  <script>
    var SVGNS = "http://www.w3.org/2000/svg";

    function renderRouteCharts(row) {{
      var nodes = row.querySelectorAll(".route-chart");
      for (var i = 0; i < nodes.length; i++) renderRouteChart(nodes[i]);
    }}

    function renderRouteChart(root) {{
      if (root.getAttribute("data-ready") === "1") return;
      var dataNode = root.querySelector(".route-chart-data");
      if (!dataNode) return;
      var data;
      try {{
        data = JSON.parse(dataNode.textContent || "");
      }} catch (err) {{
        return;
      }}
      if (!data || !data.panels || !data.panels.length) return;
      var wrap = document.createElement("div");
      wrap.className = "route-panels";
      for (var p = 0; p < data.panels.length; p++) {{
        wrap.appendChild(renderRoutePanel(data, data.panels[p]));
      }}
      root.appendChild(wrap);
      root.setAttribute("data-ready", "1");
    }}

    function renderRoutePanel(data, panel) {{
      var fig = document.createElement("figure");
      fig.className = "route-panel";
      var cap = document.createElement("figcaption");
      cap.textContent = panel.title + " (n=" + panel.n + ")";
      fig.appendChild(cap);
      fig.appendChild(renderRouteSvg(data, panel));
      var marks = markSentence(panel.ticks || []);
      if (marks) {{
        var note = document.createElement("p");
        note.className = "route-marks";
        note.textContent = marks;
        fig.appendChild(note);
      }}
      fig.appendChild(renderRouteValues(data, panel));
      return fig;
    }}

    function axisTicks(cap) {{
      var step = 2;
      if (cap > 16) step = 4;
      if (cap > 40) step = 10;
      var ticks = [];
      var km = 0;
      while (km < cap - 1e-6) {{
        ticks.push(km);
        km += step;
      }}
      var last = ticks.length ? ticks[ticks.length - 1] : 0;
      if (Math.abs(last - cap) > 0.05) ticks.push(cap);
      if (ticks.length >= 2) {{
        var prev = ticks[ticks.length - 2];
        var end = ticks[ticks.length - 1];
        if ((end - prev) / cap < 0.15) ticks.splice(ticks.length - 2, 1);
      }}
      return ticks;
    }}

    function renderRouteSvg(data, panel) {{
      var svg = document.createElementNS(SVGNS, "svg");
      svg.setAttribute("viewBox", "0 0 360 200");
      svg.setAttribute("role", "img");
      var title = document.createElementNS(SVGNS, "title");
      title.textContent = panel.title + ". n=" + panel.n + ". Engaged share along the drive.";
      svg.appendChild(title);
      var left = 36, right = 348, top = 22, bottom = 140, cap = data.capKm || 10;
      [0, 0.5, 1].forEach(function (tick) {{
        var y = yPx(tick, top, bottom);
        svg.appendChild(hLine(left, right, y, "route-axis"));
        svg.appendChild(label(left - 6, y + 4, String(tick), "end"));
      }});
      axisTicks(cap).forEach(function (km, index, ticks) {{
        var x = xPx(km, left, right, cap);
        var end = index === ticks.length - 1;
        var text = end ? (km + " km") : String(km);
        var anchor = index === 0 ? "start" : (end ? "end" : "middle");
        svg.appendChild(label(x, 178, text, anchor));
      }});
      var y = panel.y || [];
      var binKm = data.binKm || 0.2;
      var seg = [];
      function flush() {{
        if (seg.length === 1) {{
          svg.appendChild(dot(seg[0][0], seg[0][1], left, right, top, bottom, cap));
        }} else if (seg.length > 1) {{
          svg.appendChild(poly(seg, left, right, top, bottom, cap));
        }}
        seg = [];
      }}
      for (var i = 0; i < y.length; i++) {{
        if (y[i] === null || y[i] === undefined) {{
          flush();
          continue;
        }}
        seg.push([Math.min(cap, i * binKm), y[i]]);
      }}
      flush();
      var ticks = panel.ticks || [];
      for (var t = 0; t < ticks.length; t++) {{
        var tx = xPx(ticks[t], left, right, cap);
        var y0 = yPx(0, top, bottom);
        svg.appendChild(vLine(tx, y0, y0 + 10, "route-tick"));
      }}
      return svg;
    }}

    function renderRouteValues(data, panel) {{
      var details = document.createElement("details");
      var summary = document.createElement("summary");
      summary.textContent = "Values for " + panel.title;
      details.appendChild(summary);
      var table = document.createElement("table");
      table.className = "route-values";
      var head = document.createElement("thead");
      var hr = document.createElement("tr");
      ["Distance", "Engaged share"].forEach(function (name) {{
        var th = document.createElement("th");
        th.scope = "col";
        th.textContent = name;
        hr.appendChild(th);
      }});
      head.appendChild(hr);
      table.appendChild(head);
      var body = document.createElement("tbody");
      var y = panel.y || [];
      var binKm = data.binKm || 0.2;
      for (var i = 0; i < y.length; i++) {{
        if (y[i] === null || y[i] === undefined) continue;
        var tr = document.createElement("tr");
        var dist = document.createElement("td");
        var share = document.createElement("td");
        dist.textContent = binLabel(i, binKm, y.length);
        share.textContent = shareText(y[i]);
        tr.appendChild(dist);
        tr.appendChild(share);
        body.appendChild(tr);
      }}
      table.appendChild(body);
      details.appendChild(table);
      return details;
    }}

    function binLabel(index, binKm, count) {{
      var start = index * binKm;
      if (index === count - 1) return start.toFixed(1) + " km and further";
      return start.toFixed(1) + "–" + ((index + 1) * binKm).toFixed(1) + " km";
    }}

    function shareText(value) {{
      if (value >= 0.995) return "1";
      if (value <= 0.005) return "0";
      return Number(value).toFixed(2);
    }}

    function markSentence(ticks) {{
      if (!ticks.length) return "";
      var parts = [];
      for (var i = 0; i < ticks.length && i < 12; i++) parts.push(Number(ticks[i]).toFixed(1) + " km");
      if (ticks.length === 1) return "Disengagement at " + parts[0] + ".";
      if (ticks.length > 12) return ticks.length + " disengagements.";
      if (parts.length === 2) return "Disengagements at " + parts[0] + " and " + parts[1] + ".";
      return "Disengagements at " + parts.join(", ") + ".";
    }}

    function xPx(km, left, right, cap) {{
      var clamped = km;
      if (clamped < 0) clamped = 0;
      if (clamped > cap) clamped = cap;
      return left + (clamped / cap) * (right - left);
    }}

    function yPx(frac, top, bottom) {{
      var f = frac;
      if (f < 0) f = 0;
      if (f > 1) f = 1;
      return bottom - f * (bottom - top);
    }}

    function hLine(x1, x2, y, cls) {{
      var line = document.createElementNS(SVGNS, "line");
      line.setAttribute("x1", x1);
      line.setAttribute("x2", x2);
      line.setAttribute("y1", y);
      line.setAttribute("y2", y);
      line.setAttribute("class", cls);
      return line;
    }}

    function vLine(x, y1, y2, cls) {{
      var line = document.createElementNS(SVGNS, "line");
      line.setAttribute("x1", x);
      line.setAttribute("x2", x);
      line.setAttribute("y1", y1);
      line.setAttribute("y2", y2);
      line.setAttribute("class", cls);
      return line;
    }}

    function label(x, y, text, anchor) {{
      var node = document.createElementNS(SVGNS, "text");
      node.setAttribute("x", x);
      node.setAttribute("y", y);
      node.setAttribute("text-anchor", anchor);
      node.setAttribute("class", "route-label");
      node.textContent = text;
      return node;
    }}

    function poly(seg, left, right, top, bottom, cap) {{
      var node = document.createElementNS(SVGNS, "polyline");
      var parts = [];
      for (var i = 0; i < seg.length; i++) {{
        parts.push(xPx(seg[i][0], left, right, cap) + "," + yPx(seg[i][1], top, bottom));
      }}
      node.setAttribute("points", parts.join(" "));
      node.setAttribute("class", "route-line");
      return node;
    }}

    function dot(km, frac, left, right, top, bottom, cap) {{
      var node = document.createElementNS(SVGNS, "circle");
      node.setAttribute("cx", xPx(km, left, right, cap));
      node.setAttribute("cy", yPx(frac, top, bottom));
      node.setAttribute("r", "2.5");
      node.setAttribute("class", "route-line");
      return node;
    }}

    document.querySelectorAll("button.expand").forEach(function (btn) {{
      btn.addEventListener("click", function () {{
        var row = btn.closest("tbody").querySelector("tr.detail");
        var open = btn.getAttribute("aria-expanded") === "true";
        btn.setAttribute("aria-expanded", open ? "false" : "true");
        if (!row) return;
        row.hidden = open;
        if (!open) renderRouteCharts(row);
      }});
    }});
    document.querySelectorAll(".route-chart").forEach(function (node) {{
      if (node.closest("tr.detail")) return;
      renderRouteChart(node);
    }});
    {extra_script}
  </script>
</body>
</html>
"""
