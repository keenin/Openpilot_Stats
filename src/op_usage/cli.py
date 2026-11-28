"""CLI: demo | backfill | nightly | sync-qlogs | generate | deploy."""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from op_usage.cache import Cache
from op_usage.config import load_settings
from op_usage.pipeline import generate_from_cache, run_demo, run_pipeline
from op_usage.qlog_store import run_sync_qlogs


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
            "Process-pool workers for local qlog parse. Default: min(32, CPU count) "
            "or OP_USAGE_JOBS. --jobs 1 is serial (same as before). Workers read "
            "disk only; sqlite writes stay in the parent. Does not parallelize "
            "sync-qlogs or Comma listing."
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
