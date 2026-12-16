"""CLI: demo | backfill | nightly | sync-qlogs | generate | backfill-gps | commute-report | miles-report | recompute-miles | backfill-engagement | backfill-traces | recluster-routes | route-report | deploy."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from datetime import date
from pathlib import Path

from op_usage.cache import Cache
from op_usage.commute import build_commute_report, format_commute_report, load_commute_route_ids
from op_usage.config import load_settings
from op_usage.engagement import fill_engagement_profiles
from op_usage.gps import fill_gps_cache
from op_usage.miles import build_miles_report, format_miles_report, recompute_miles
from op_usage.pipeline import generate_from_cache, run_demo, run_pipeline
from op_usage.qlog import load_event_module
from op_usage.places import places_from_path
from op_usage.qlog_store import run_sync_qlogs
from op_usage.route_config import load_route_config, load_route_labels
from op_usage.route_report import render_route_report, write_route_report
from op_usage.routes import recluster_routes
from op_usage.traces import backfill_traces

log = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    raw, verbose = _strip_verbose(raw)
    parser = argparse.ArgumentParser(
        prog="op-usage",
        description=(
            "Personal openpilot usage site (private pipeline → static HTML). "
            "-v/--verbose works before or after the subcommand."
        ),
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument("--out", type=Path, default=None, help="SITE_DIR override")
    shared.add_argument("--cache", type=Path, default=None, help="sqlite override")
    shared.add_argument("--qlog-dir", type=Path, default=None, help="OP_USAGE_QLOG_DIR override")
    sub = parser.add_subparsers(dest="cmd", required=True)

    reparse = argparse.ArgumentParser(add_help=False)
    reparse.add_argument(
        "--reparse-engaged",
        action="store_true",
        help=(
            "Clear cached qlog parses for routes this run will list "
            "(engaged_time_s, not_in_park_time_s, weighted_engaged_time_s, "
            "override_time_s, including zeros) and re-read those qlogs from "
            "the local store. Does not download from Comma. Does not wipe "
            "routes outside the fetch window. After an interrupted run, "
            "resume with plain backfill/nightly."
        ),
    )
    reparse.add_argument(
        "--metadata-only",
        action="store_true",
        help=(
            "Re-list route metadata (length_miles, times, git_*) from the comma API "
            "and skip every qlog parse. Use after the distance-field fix to refresh "
            "cached miles without --reparse-engaged. Does not call /files."
        ),
    )
    reparse.add_argument(
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Process-pool workers for local qlog parse and the miles recompute. "
            "Default: min(32, CPU count) or OP_USAGE_JOBS. --jobs 1 stays "
            "in-process. Workers read disk only; sqlite writes stay in the "
            "parent. Does not parallelize sync-qlogs or Comma listing."
        ),
    )

    demo = sub.add_parser("demo", parents=[shared], help="Generate site from fixture JSON (no JWT).")
    demo.add_argument(
        "--fixture",
        type=Path,
        default=_default_fixture(),
        help="JSON list of drives",
    )
    demo.epilog = (
        "Omitting --cache/--out writes to temp paths. Demo refuses the live "
        "default cache (~/.cache/op-usage/op-usage.sqlite) and ./site."
    )

    sub.add_parser(
        "backfill",
        parents=[shared, reparse],
        help="Full historical metadata list, parse local qlogs, write HTML.",
    )
    sub.add_parser(
        "nightly",
        parents=[shared, reparse],
        help="Incremental list (watermark + last-day recheck), parse local qlogs, HTML.",
    )
    sub.add_parser(
        "sync-qlogs",
        aliases=["download-qlogs"],
        parents=[shared],
        help="Download missing qlogs into the local store (Comma /files, qlogs only).",
        description=(
            "Download missing qlogs into the local store. Skips routes already "
            "complete on disk. Calls Comma /files (rate limit ~5/min); qlogs only, "
            "never rlogs or cameras. Parse/backfill never hit this path."
        ),
    )
    sub.add_parser("generate", parents=[shared], help="Rebuild index.html from the local cache only.")
    sub.add_parser(
        "backfill-gps",
        parents=[shared],
        help="Cache start/end GPS, and re-read older incomplete rows. Safe to run twice.",
        description=(
            "Read up to the first three and last three qlog segments. "
            "Routes with no cached row are read. An older row with no usable "
            "fix is read again and updated in place. A row that already has "
            "both ends is left as stored. Does not delete rows. Does not "
            "print coordinates. Does not call Comma. Nightly does not do "
            "this refresh."
        ),
    )
    report = sub.add_parser(
        "commute-report",
        parents=[shared],
        help="Print commute counts. Counts only, never coordinates. Read-only.",
        description=(
            "Compare the route-id list with the commute cascade, then "
            "the previous-end hint. Prints counts, plus one line per "
            "newly classified drive (local start, miles, reason). "
            "Never coordinates. Does not write the cache or the site. "
            "Dates are calendar days in DISPLAY_TZ."
        ),
    )
    report.add_argument("--since", default=None, metavar="YYYY-MM-DD", help="First local day, inclusive.")
    report.add_argument("--until", default=None, metavar="YYYY-MM-DD", help="Last local day, inclusive.")
    jobs_flag = argparse.ArgumentParser(add_help=False)
    jobs_flag.add_argument(
        "--jobs",
        type=int,
        default=None,
        metavar="N",
        help=(
            "Process-pool workers for local qlog reads. Default: min(32, CPU count) "
            "or OP_USAGE_JOBS. --jobs 1 stays in-process. Workers read disk only; "
            "sqlite writes stay in the parent."
        ),
    )
    sub.add_parser(
        "miles-report",
        parents=[shared, jobs_flag],
        help="Print comma miles vs qlog vEgo miles. Counts only.",
        description=(
            "Read-only. For each cached drive, integrate carState.vEgo from "
            "local qlogs (same 5s gap skip as engaged time) and compare it "
            "to comma distance. changed is how many differ by more than 0.5 mi. "
            "miles_before is the sum of comma distance. miles_after uses the "
            "vEgo integral when speed samples are usable, otherwise comma distance. "
            "Prints counts only. Does not write the cache, delete files, or "
            "download qlogs."
        ),
    )
    sub.add_parser(
        "backfill-engagement",
        parents=[shared, jobs_flag],
        help="Store engagement-along-route profiles from qlogs already on disk.",
        description=(
            "Read local qlogs and store one distance-bin profile per route "
            "(sample counts, engaged counts, disengagement distances). "
            "A route that already has the current profile version is skipped. "
            "A route with no qlog is left without a row, so a later sync can "
            "still be read. Does not download. Does not delete the sqlite "
            "file, a drive row, or a qlog. Safe to stop and run again. Then "
            "run generate, or wait for nightly, to refresh index.html."
        ),
    )
    sub.add_parser(
        "backfill-traces",
        parents=[shared, jobs_flag],
        help="Store a thinned GPS trace for each drive from qlogs already on disk.",
        description=(
            "Read local qlogs and store one thinned GPS trace per drive. "
            "A drive already at the current extractor key is skipped. "
            "A drive with no qlog is left without a row. "
            "Does not download. Does not delete a drive, a trace, or a qlog. "
            "Safe to stop and run again. Does not print coordinates. "
            "Nightly does this only for drives it is already parsing."
        ),
    )
    sub.add_parser(
        "recluster-routes",
        parents=[shared],
        help="Rebuild route groups. Keep route numbers. Refresh representatives.",
        description=(
            "Group cached drives into routes from stored traces. "
            "Route numbers stay. A new route gets the next number. "
            "Representatives are computed again. "
            "Does not download. Does not delete drives, traces, or qlogs. "
            "Does not print coordinates. This is the full rebuild."
        ),
    )
    route_report = sub.add_parser(
        "route-report",
        parents=[shared],
        help="Print route counts. Private. Does not change the site.",
        description=(
            "Print route counts, one-offs, Unknown, fallback, and the "
            "commute difference after the 1 mile and 1 minute filter. "
            "Also prints a coverage histogram, place suggestions, and runtime. "
            "Does not print coordinates. Does not write the site. "
            "A copy is written next to the sqlite cache. "
            "Does not write places.json."
        ),
    )
    route_report.add_argument("--since", default=None, metavar="YYYY-MM-DD", help="First local day, inclusive.")
    route_report.add_argument("--until", default=None, metavar="YYYY-MM-DD", help="Last local day, inclusive.")
    sub.add_parser(
        "recompute-miles",
        parents=[shared, jobs_flag],
        help="Store vEgo miles for parsed drives still on an older parser version.",
        description=(
            "Re-read qlogs already on disk and store qlog_miles. Falls back "
            "to comma distance when a drive has no usable speed. Does not "
            "download, and does not delete the sqlite file or the qlog cache. "
            "Safe to run twice. Then run generate, or wait for nightly, to "
            "refresh index.html."
        ),
    )
    dep = sub.add_parser("deploy", parents=[shared], help="git push site/index.html to branch site")
    dep.add_argument("--dry-run", action="store_true")

    args = parser.parse_args(raw)
    if getattr(args, "metadata_only", False) and getattr(args, "reparse_engaged", False):
        parser.error("--metadata-only cannot be combined with --reparse-engaged")
    if getattr(args, "jobs", None) is not None and args.jobs < 1:
        parser.error("--jobs must be >= 1")
    logging.basicConfig(
        level=logging.DEBUG if (verbose or args.verbose) else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    settings = load_settings()
    settings = _apply_paths(
        settings,
        args.out,
        args.cache,
        getattr(args, "qlog_dir", None),
        demo=args.cmd == "demo",
    )
    if getattr(args, "jobs", None) is not None:
        settings = replace(settings, parse_jobs=args.jobs)

    if args.cmd == "demo":
        stats = run_demo(settings, args.fixture)
        print(f"demo site → {stats.html_path}")
        return 0
    if args.cmd == "generate":
        with Cache(settings.cache_path) as cache:
            path = generate_from_cache(settings, cache)
        print(f"wrote {path}")
        return 0
    if args.cmd == "backfill-gps":
        with Cache(settings.cache_path) as cache:
            gps_stats = fill_gps_cache(
                cache,
                settings.qlog_dir,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
                refresh_stale=True,
            )
        print(
            f"backfill-gps with_gps={gps_stats.with_gps} no_gps={gps_stats.no_gps} "
            f"skipped_cached={gps_stats.skipped_cached} "
            f"skipped_incomplete={gps_stats.skipped_incomplete} "
            f"failed={gps_stats.failed}"
        )
        return 0
    if args.cmd == "commute-report":
        since = _parse_day(args.since)
        until = _parse_day(args.until)
        if since is not None and until is not None and since > until:
            raise SystemExit("--since must be on or before --until")
        route_ids = _route_ids(settings)
        places = places_from_path(settings.places_path)
        with Cache(settings.cache_path) as cache:
            text = format_commute_report(
                build_commute_report(
                    list(cache.iter_drives()),
                    places=places,
                    endpoints_by_route=cache.endpoint_map(),
                    route_ids=route_ids,
                    since=since,
                    until=until,
                    display_tz=settings.display_tz,
                ),
                since=since,
                until=until,
            )
        print(text, end="")
        return 0
    if args.cmd == "backfill-engagement":
        event_mod = None
        if settings.parse_jobs <= 1:
            event_mod = load_event_module(settings.openpilot_path, settings.cereal_path)
        with Cache(settings.cache_path) as cache:
            eng_stats = fill_engagement_profiles(
                cache,
                settings.qlog_dir,
                event_mod=event_mod,
                jobs=settings.parse_jobs,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
            )
        print(
            f"backfill-engagement updated={eng_stats.updated} "
            f"empty={eng_stats.empty} "
            f"skipped_current={eng_stats.skipped_current} "
            f"skipped_missing={eng_stats.skipped_missing} "
            f"failed={eng_stats.failed}"
        )
        return 0
    if args.cmd == "backfill-traces":
        event_mod = None
        if settings.parse_jobs <= 1:
            event_mod = load_event_module(settings.openpilot_path, settings.cereal_path)
        with Cache(settings.cache_path) as cache:
            trace_stats = backfill_traces(
                cache,
                settings.qlog_dir,
                load_route_config(),
                event_mod=event_mod,
                jobs=settings.parse_jobs,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
            )
        print(
            f"backfill-traces updated={trace_stats.updated} "
            f"empty={trace_stats.empty} "
            f"skipped_current={trace_stats.skipped_current} "
            f"skipped_missing={trace_stats.skipped_missing} "
            f"failed={trace_stats.failed}"
        )
        return 0
    if args.cmd == "recluster-routes":
        with Cache(settings.cache_path) as cache:
            clustered = recluster_routes(
                cache,
                load_route_config(),
                places_from_path(settings.places_path),
            )
        print(
            f"recluster-routes routes={clustered.routes} "
            f"one_offs={clustered.one_offs} "
            f"unknown={clustered.unknown} "
            f"fallback={clustered.fallback} "
            f"excluded={clustered.excluded}"
        )
        return 0
    if args.cmd == "route-report":
        since = _parse_day(args.since)
        until = _parse_day(args.until)
        if since is not None and until is not None and since > until:
            raise SystemExit("--since must be on or before --until")
        with Cache(settings.cache_path) as cache:
            text = render_route_report(
                cache,
                cfg=load_route_config(),
                places=places_from_path(settings.places_path),
                route_ids=_route_ids(settings),
                display_tz=settings.display_tz,
                since=since,
                until=until,
                labels=load_route_labels(),
            )
        report_path = settings.cache_path.parent / "route-report.txt"
        write_route_report(report_path, text)
        print(text, end="")
        return 0
    if args.cmd in ("miles-report", "recompute-miles"):
        event_mod = None
        if settings.parse_jobs <= 1:
            event_mod = load_event_module(settings.openpilot_path, settings.cereal_path)
        with Cache(settings.cache_path) as cache:
            if args.cmd == "miles-report":
                print(
                    format_miles_report(
                        build_miles_report(
                            cache,
                            settings.qlog_dir,
                            event_mod=event_mod,
                            jobs=settings.parse_jobs,
                            openpilot_path=settings.openpilot_path,
                            cereal_path=settings.cereal_path,
                        )
                    ),
                    end="",
                )
                return 0
            miles_stats = recompute_miles(
                cache,
                settings.qlog_dir,
                event_mod=event_mod,
                jobs=settings.parse_jobs,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
            )
        print(
            f"recompute-miles updated={miles_stats.updated} "
            f"no_speed={miles_stats.no_speed} "
            f"skipped_current={miles_stats.skipped_current} "
            f"skipped_missing={miles_stats.skipped_missing} "
            f"skipped_unparsed={miles_stats.skipped_unparsed} "
            f"failed={miles_stats.failed}"
        )
        return 0
    if args.cmd in ("sync-qlogs", "download-qlogs"):
        stats = run_sync_qlogs(settings)
        print(
            f"sync-qlogs checked={stats.routes_checked} "
            f"skipped={stats.routes_skipped_complete} "
            f"downloaded={stats.qlogs_downloaded} "
            f"incomplete={stats.routes_incomplete} "
            f"failed={stats.qlogs_failed}"
        )
        return 0
    if args.cmd in ("backfill", "nightly"):
        stats = run_pipeline(
            settings,
            backfill=args.cmd == "backfill",
            reparse_engaged=args.reparse_engaged,
            metadata_only=args.metadata_only,
        )
        extra = " metadata_only" if args.metadata_only else ""
        skip = f" cached_skip={stats.qlogs_skipped_cached}" if args.cmd == "nightly" else ""
        missing = (
            ""
            if args.metadata_only
            else f" missing_local={stats.qlogs_missing_local}"
        )
        jobs_bit = "" if args.metadata_only else f" jobs={settings.parse_jobs}"
        print(
            f"{args.cmd} listed={stats.routes_listed} parsed={stats.qlogs_parsed}"
            f"{skip}{missing}{jobs_bit}{extra} → {stats.html_path}"
        )
        return 0
    return _deploy(settings, dry_run=args.dry_run)


def _route_ids(settings) -> set[str]:
    path = settings.commute_routes_path
    if path is None:
        return set()
    found = load_commute_route_ids(path)
    if found is None:
        log.warning("commute route file missing (%s); route-id commute count is 0", path)
        return set()
    return found


def _parse_day(raw: str | None) -> date | None:
    if raw is None or not str(raw).strip():
        return None
    text = str(raw).strip()
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise SystemExit(f"date must be YYYY-MM-DD, got {text!r}") from None


def _strip_verbose(argv: list[str]) -> tuple[list[str], bool]:
    """Allow `op-usage -v backfill` and `op-usage backfill -v` (argparse only does one)."""
    verbose = False
    kept: list[str] = []
    for arg in argv:
        if arg in ("-v", "--verbose"):
            verbose = True
        else:
            kept.append(arg)
    return kept, verbose


def _apply_paths(
    settings,
    out: Path | None,
    cache: Path | None,
    qlog_dir: Path | None = None,
    *,
    demo: bool = False,
):
    """Apply --out/--cache/--qlog-dir; demo fills omitted cache/site with temps."""
    updates = {}
    if cache is not None:
        updates["cache_path"] = cache.resolve()
    elif demo:
        updates["cache_path"] = Path(tempfile.mkdtemp(prefix="op-usage-demo-")) / "demo.sqlite"
    if out is not None:
        updates["site_dir"] = out.resolve()
    elif demo:
        updates["site_dir"] = Path(tempfile.mkdtemp(prefix="op-usage-demo-site-"))
    if qlog_dir is not None:
        updates["qlog_dir"] = qlog_dir.resolve()
    return replace(settings, **updates) if updates else settings


def _default_fixture() -> Path:
    here = Path(__file__).resolve().parents[2] / "fixtures" / "drives.json"
    if here.is_file():
        return here
    return Path.cwd() / "fixtures" / "drives.json"


def _deploy(settings, dry_run: bool) -> int:
    site = settings.site_dir
    index = site / "index.html"
    if not index.is_file():
        print(f"missing {index} — run: python -m op_usage generate (or demo)", file=sys.stderr)
        return 1
    script = Path(__file__).resolve().parents[2] / "scripts" / "deploy.sh"
    if dry_run:
        print(f"git push branch site via {script} (SITE_DIR={site})")
        return 0
    env = os.environ.copy()
    env["SITE_DIR"] = str(site)
    return subprocess.call([str(script)], env=env)


if __name__ == "__main__":
    raise SystemExit(main())
