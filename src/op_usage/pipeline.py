"""Fetch metadata → parse local qlogs → write index.html.

Incremental: watermark + 24h recheck. First run backfills from BACKFILL_START.
Qlog blobs are read from the local store only; Comma /files is `sync-qlogs`.
Demo/dry-run uses fixtures and never talks to comma.
"""

from __future__ import annotations

import json
import logging
import multiprocessing
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from op_usage.cache import SCHEMA_VERSION, Cache, DriveRow
from op_usage.comma_api import CommaClient, RouteMeta, iter_time_chunks, normalize_routes
from op_usage.commute import load_commute_route_ids
from op_usage.config import Settings, is_live_cache_path, is_live_site_dir
from op_usage.engagement import BIN_M, PROFILE_VERSION, fill_engagement_profiles
from op_usage.gps import fill_gps_cache
from op_usage.places import places_from_path
from op_usage.miles import recompute_miles
from op_usage.qlog import EngagedResult, extract_engaged_time_from_qlogs, load_event_module
from op_usage.route_config import load_route_config, load_route_labels
from op_usage.routes import assign_new_drives
from op_usage.traces import TraceExtract, TraceParams, extract_trace_from_qlogs, trace_params
from op_usage.qlog_store import list_local_segments, load_route_qlogs, missing_segments, split_route_name
from op_usage.publish import build_site_files, write_site_files
from op_usage.weights import make_weights_lookup

log = logging.getLogger(__name__)

# Completed drives older than the 24h settling list window, but recent enough
# that comma may still append qlog segments. Targeted re-list only — not a
# historical routes_segments scan, and not a parse trigger by itself.
LATE_UPLOAD_HOURS = 7 * 24
_START_WINDOW_PAD_MS = 60_000

# Spawn workers cache cereal/stub here. Must not hold sqlite or Comma clients.
_WORKER_EVENT_MOD = None


@dataclass
class RunStats:
    routes_listed: int = 0
    qlogs_parsed: int = 0
    qlogs_skipped_cached: int = 0
    qlogs_missing_local: int = 0
    html_path: str = ""


@dataclass(frozen=True)
class _ParseJob:
    qlog_dir: str
    route_name: str
    dongle_id: str
    maxqlog: int | None
    total_drive_time_s: float
    qlog_parsed: bool
    trace: TraceParams


@dataclass(frozen=True)
class _ParseOutcome:
    route_name: str
    kind: str
    qlog_parsed: bool = False
    total_drive_time_s: float = 0.0
    maxqlog: int | None = None
    have: tuple[int, ...] = ()
    missing: tuple[int, ...] = ()
    result: EngagedResult | None = None
    error: str = ""
    trace: TraceExtract | None = None


def generate_from_cache(settings: Settings, cache: Cache) -> Path:
    drives = list(cache.iter_drives())
    route_ids = _commute_route_ids(settings)
    places = places_from_path(settings.places_path)
    files = build_site_files(
        drives,
        generated_at=datetime.now(timezone.utc),
        display_tz=settings.display_tz,
        commute_route_ids=route_ids,
        weights_lookup=make_weights_lookup(cache),
        places=places,
        endpoints_by_route=cache.endpoint_map() if places is not None else None,
        profiles_by_route=cache.engagement_map(),
        assignments=cache.assignment_map(),
        route_defs=list(cache.route_def_map().values()),
        stored_places=cache.place_map(),
        labels=load_route_labels(),
        cfg=load_route_config(),
    )
    path = write_site_files(settings.site_dir, files)
    if places is not None:
        log.info("wrote %s (gps commute, %d files)", path, len(files))
    elif route_ids is None:
        log.info("wrote %s (one table, %d files)", path, len(files))
    else:
        log.info("wrote %s (commute split, %d route ids, %d files)", path, len(route_ids), len(files))
    return path


def _commute_route_ids(settings: Settings) -> set[str] | None:
    """None when no path is configured or the file is not there.

    An empty file is an empty set, which still splits the page.
    The log line is the count only — route ids are not secrets, but they
    also are not useful in the nightly log.
    """
    path = settings.commute_routes_path
    if path is None:
        return None
    route_ids = load_commute_route_ids(path)
    if route_ids is None:
        log.info("commute route file missing (%s)", path)
    else:
        log.info("commute route file %s (%d ids)", path, len(route_ids))
    return route_ids


def load_fixture_drives(path: Path) -> list[DriveRow]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    drives: list[DriveRow] = []
    for item in raw:
        start = _ts_ms(item, "start_time_utc_ms", "start")
        end = _ts_ms(item, "end_time_utc_ms", "end")
        drives.append(
            DriveRow(
                route_name=item["route_name"],
                dongle_id=item.get("dongle_id", "demo"),
                start_time_utc_ms=start,
                end_time_utc_ms=end,
                length_miles=float(item["length_miles"]),
                total_drive_time_s=float(item.get("total_drive_time_s") or (end - start) / 1000.0),
                git_commit=item["git_commit"],
                git_branch=item.get("git_branch", ""),
                git_remote=item.get("git_remote", ""),
                maxqlog=item.get("maxqlog"),
                engaged_time_s=float(item["engaged_time_s"]),
                engaged_source=item.get("engaged_source", "selfdriveState.enabled"),
                qlog_parsed=True,
                not_in_park_time_s=(
                    None
                    if item.get("not_in_park_time_s") is None
                    else float(item["not_in_park_time_s"])
                ),
                weighted_engaged_time_s=(
                    None
                    if item.get("weighted_engaged_time_s") is None
                    else float(item["weighted_engaged_time_s"])
                ),
                steady_frac=(
                    None if item.get("steady_frac") is None else float(item["steady_frac"])
                ),
                parser_version=(
                    None if item.get("parser_version") is None else int(item["parser_version"])
                ),
                override_time_s=(
                    None if item.get("override_time_s") is None else float(item["override_time_s"])
                ),
            )
        )
    return drives


def refuse_demo_on_live_paths(settings: Settings) -> None:
    """Demo does a full DELETE FROM drives — never point it at live paths."""
    if is_live_cache_path(settings.cache_path):
        raise SystemExit(
            "demo refuses to use the live cache "
            f"({settings.cache_path}). Pass --cache /tmp/op-usage-demo.sqlite "
            "(or omit --cache to use a temp file)."
        )
    if is_live_site_dir(settings.site_dir):
        raise SystemExit(
            "demo refuses to overwrite the live site "
            f"({settings.site_dir}). Pass --out /tmp/op-usage-demo-site "
            "(or omit --out to use a temp directory)."
        )


def run_demo(settings: Settings, fixture_path: Path) -> RunStats:
    refuse_demo_on_live_paths(settings)
    with Cache(settings.cache_path) as cache:
        cache.replace_all(load_fixture_drives(fixture_path))
        html_path = generate_from_cache(settings, cache)
    return RunStats(html_path=str(html_path), routes_listed=0)


def run_pipeline(
    settings: Settings,
    *,
    backfill: bool,
    reparse_engaged: bool = False,
    metadata_only: bool = False,
) -> RunStats:
    if not settings.has_auth:
        raise SystemExit(
            "COMMA_JWT and DONGLE_ID are required. Put them in "
            "~/.config/op-usage/credentials.env (see .env.example)."
        )
    if metadata_only and reparse_engaged:
        raise SystemExit("--metadata-only cannot be combined with --reparse-engaged")
    stats = RunStats()
    client = CommaClient(
        jwt=settings.comma_jwt or "",
        dongle_id=settings.dongle_id or "",
        api_base=settings.api_base,
        timeout_s=settings.request_timeout_s,
        files_min_interval_s=settings.files_min_interval_s,
    )
    log.info("verifying JWT via GET /v1/me")
    client.verify_auth()

    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    recheck_ms = now_ms - settings.recheck_hours * 3600 * 1000
    event_mod = None if metadata_only else load_event_module(settings.openpilot_path, settings.cereal_path)

    with Cache(settings.cache_path) as cache:
        cache.set_meta("dongle_id", settings.dongle_id or "")
        if cache.schema_upgraded_from:
            log.warning(
                "cache schema_version %s → %s; cached qlog rows will not "
                "reparse unless you pass --reparse-engaged (or SQL-clear qlog_parsed).",
                cache.schema_upgraded_from,
                SCHEMA_VERSION,
            )
        start_ms = _window_start(
            cache, settings, backfill=backfill, recheck_after_ms=recheck_ms
        )
        log.info(
            "listing routes %s → now (chunk=%dd, backfill=%s, metadata_only=%s)",
            datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).date(),
            settings.chunk_days,
            backfill,
            metadata_only,
        )
        listed: list[RouteMeta] = []
        sample_logged = False
        for lo, hi in iter_time_chunks(start_ms, now_ms, settings.chunk_days):
            payload, sample_logged = _list_chunk(
                client, lo, hi, settings.dongle_id or "", sample_logged
            )
            listed.extend(payload)

        if not backfill:
            late_since = now_ms - LATE_UPLOAD_HOURS * 3600 * 1000
            extra = _coalesce_start_windows(cache.late_upload_starts(
                since_ms=late_since, recheck_after_ms=recheck_ms
            ))
            for lo, hi in extra:
                if lo >= start_ms:
                    continue
                payload, sample_logged = _list_chunk(
                    client, lo, hi, settings.dongle_id or "", sample_logged
                )
                listed.extend(payload)

        listed = _dedupe_routes(listed)
        stats.routes_listed = len(listed)
        miles_gt0 = sum(1 for m in listed if m.length_miles > 0)
        miles_ge1 = sum(1 for m in listed if m.length_miles >= 1)
        log.info(
            "listed %d routes; length_miles>0=%d length_miles>=1=%d",
            len(listed),
            miles_gt0,
            miles_ge1,
        )
        if listed and miles_gt0 == 0:
            log.warning(
                "every listed route has length_miles=0 after mapping distance/length — "
                "check the sample keys logged above"
            )

        # Compare incoming maxqlog to the cached row *before* upsert overwrites it.
        need_parse: set[str] = set()
        listed_names: set[str] = set()
        for meta in listed:
            incoming = _meta_to_row(meta)
            listed_names.add(meta.route_name)
            if not metadata_only and cache.needs_qlog_parse(incoming):
                need_parse.add(meta.route_name)
            cache.upsert_route_meta(incoming)
            cache.set_watermark_ms(meta.start_time_utc_ms)

        if reparse_engaged:
            n = cache.clear_engaged_parses(route_names=[m.route_name for m in listed])
            log.info(
                "cleared %d cached qlog parses among %d listed routes; "
                "will re-read local qlogs (no download; other cache rows left intact)",
                n,
                len(listed),
            )
            need_parse = {m.route_name for m in listed}

        if not metadata_only:
            need_parse.update(
                row.route_name for row in cache.iter_drives() if not row.qlog_parsed
            )

        cache.commit()

        if metadata_only:
            log.info("metadata-only: skipped local qlog parse for %d listed routes", len(listed))
        else:
            stats.qlogs_skipped_cached = sum(
                1 for name in listed_names if name not in need_parse
            )
            _parse_local_qlogs(cache, settings, need_parse, event_mod, stats)
            # Endpoints for routes this run is already parsing. A cached row
            # is not read again, including an older incomplete fix.
            # `backfill-gps` is the explicit refresh for those.
            fill_gps_cache(
                cache,
                settings.qlog_dir,
                route_names=need_parse,
                event_mod=event_mod,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
            )
            # Older rows keep comma distance until this parser version has
            # stored a vEgo integral. Local qlogs only; nothing is deleted.
            miles_stats = recompute_miles(
                cache,
                settings.qlog_dir,
                event_mod=event_mod,
                jobs=settings.parse_jobs,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
            )
            log.info(
                "recompute-miles updated=%d no_speed=%d skipped_current=%d "
                "skipped_missing=%d skipped_unparsed=%d failed=%d",
                miles_stats.updated,
                miles_stats.no_speed,
                miles_stats.skipped_current,
                miles_stats.skipped_missing,
                miles_stats.skipped_unparsed,
                miles_stats.failed,
            )
            # A drive with no profile row is filled from qlogs on disk.
            # An older profile version stays until backfill-engagement.
            # A drive parsed above already has the current version.
            # Nothing is deleted. metadata-only does not reach this.
            fill_engagement_profiles(
                cache,
                settings.qlog_dir,
                event_mod=event_mod,
                jobs=settings.parse_jobs,
                openpilot_path=settings.openpilot_path,
                cereal_path=settings.cereal_path,
                only_missing=True,
            )
            # New drives only, and only after an explicit recluster.
            # This does not read old qlogs again.
            assign_new_drives(
                cache,
                load_route_config(),
                places_from_path(settings.places_path),
            )

        cache.mark_run()
        cache.commit()
        html_path = generate_from_cache(settings, cache)
        stats.html_path = str(html_path)
    return stats


def _parse_local_qlogs(
    cache: Cache,
    settings: Settings,
    need_parse: set[str],
    event_mod,
    stats: RunStats,
) -> None:
    """Read qlog bytes from disk only. Never calls Comma /files or CDN.

    `--jobs 1` stays in-process (same as before). jobs>1 uses a spawn process
    pool; workers return parse results and the parent commits `save_engaged`.
    """
    jobs = max(1, int(settings.parse_jobs or 1))
    trace = trace_params(load_route_config())
    work: list[_ParseJob] = []
    for name in need_parse:
        row = cache.get_drive(name)
        if row is None:
            continue
        work.append(
            _ParseJob(
                qlog_dir=str(settings.qlog_dir),
                route_name=row.route_name,
                dongle_id=row.dongle_id,
                maxqlog=row.maxqlog,
                total_drive_time_s=row.total_drive_time_s,
                qlog_parsed=row.qlog_parsed,
                trace=trace,
            )
        )
    if not work:
        return
    log.info("parsing %d local qlog routes (jobs=%d)", len(work), jobs)
    if jobs == 1:
        done = 0
        for job in work:
            done += 1
            _commit_parse_outcome(
                cache,
                settings.qlog_dir,
                _parse_route_job(job, event_mod=event_mod),
                stats,
                done=done,
                total=len(work),
                log_progress=False,
            )
        return

    ctx = multiprocessing.get_context("spawn")
    initargs = (
        str(settings.openpilot_path) if settings.openpilot_path else None,
        str(settings.cereal_path) if settings.cereal_path else None,
        log.getEffectiveLevel(),
    )
    done = 0
    with ProcessPoolExecutor(
        max_workers=jobs,
        mp_context=ctx,
        initializer=_init_parse_worker,
        initargs=initargs,
    ) as pool:
        futures = [pool.submit(_parse_route_job, job) for job in work]
        for fut in as_completed(futures):
            done += 1
            try:
                outcome = fut.result()
            except Exception as exc:
                log.warning("qlog parse worker failed: %s", exc)
                continue
            _commit_parse_outcome(
                cache,
                settings.qlog_dir,
                outcome,
                stats,
                done=done,
                total=len(work),
                log_progress=True,
            )


def _init_parse_worker(
    openpilot_path: str | None,
    cereal_path: str | None,
    log_level: int,
) -> None:
    """Load cereal/stub once per spawn worker. No sqlite, no Comma client."""
    global _WORKER_EVENT_MOD
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    _WORKER_EVENT_MOD = load_event_module(
        Path(openpilot_path) if openpilot_path else None,
        Path(cereal_path) if cereal_path else None,
        quiet=True,
    )


def _parse_route_job(job: _ParseJob, event_mod=None) -> _ParseOutcome:
    """Disk + parse only. Picklable for spawn; must not open sqlite or hit Comma."""
    mod = event_mod if event_mod is not None else _WORKER_EVENT_MOD
    trace: TraceExtract | None = None
    try:
        blobs = load_route_qlogs(
            Path(job.qlog_dir),
            route_name=job.route_name,
            dongle_id=job.dongle_id,
            maxqlog=job.maxqlog,
        )
        if blobs is None:
            dongle, route_id = split_route_name(job.route_name, job.dongle_id)
            have = list_local_segments(Path(job.qlog_dir), dongle, route_id)
            missing = missing_segments(have, job.maxqlog)
            return _ParseOutcome(
                route_name=job.route_name,
                kind="missing",
                qlog_parsed=job.qlog_parsed,
                total_drive_time_s=job.total_drive_time_s,
                maxqlog=job.maxqlog,
                have=tuple(have),
                missing=tuple(missing),
            )
        trace = _safe_trace(blobs, mod, job.trace)
        result = extract_engaged_time_from_qlogs(blobs, event_mod=mod)
        if result.sample_count == 0:
            return _ParseOutcome(
                route_name=job.route_name,
                kind="empty",
                qlog_parsed=job.qlog_parsed,
                total_drive_time_s=job.total_drive_time_s,
                maxqlog=job.maxqlog,
                result=result,
                trace=trace,
            )
        return _ParseOutcome(
            route_name=job.route_name,
            kind="parsed",
            qlog_parsed=job.qlog_parsed,
            total_drive_time_s=job.total_drive_time_s,
            maxqlog=job.maxqlog,
            result=result,
            trace=trace,
        )
    except Exception as exc:
        return _ParseOutcome(
            route_name=job.route_name,
            kind="error",
            qlog_parsed=job.qlog_parsed,
            total_drive_time_s=job.total_drive_time_s,
            maxqlog=job.maxqlog,
            error=str(exc),
            trace=trace,
        )


def _safe_trace(blobs, event_mod, params: TraceParams) -> TraceExtract | None:
    """Trace from bytes already loaded for the engaged-time parse."""
    try:
        return extract_trace_from_qlogs(blobs, event_mod, params)
    except Exception as exc:
        log.warning("trace extract failed: %s", type(exc).__name__)
        return None


def _commit_parse_outcome(
    cache: Cache,
    qlog_dir: Path,
    outcome: _ParseOutcome,
    stats: RunStats,
    *,
    done: int,
    total: int,
    log_progress: bool,
) -> None:
    """Parent-only sqlite writes. One writer; workers never open the cache."""
    name = outcome.route_name
    if outcome.trace is not None:
        extract = outcome.trace
        cache.save_trace(
            name,
            trace_version=extract.trace_version,
            extract_key=extract.extract_key,
            coverage=extract.coverage,
            distance_m=extract.distance_m,
            points=extract.points,
        )
        cache.commit()
    prefix = f"  [{done}/{total}] " if log_progress else "  "
    if outcome.kind == "missing":
        missing = list(outcome.missing) if outcome.maxqlog is not None else "unknown"
        log.warning(
            "qlogs missing locally for %s (qlog_dir=%s maxqlog=%s have=%s "
            "missing=%s); skip parse (qlogs_missing_local). "
            "Run: python3 -m op_usage sync-qlogs",
            name,
            qlog_dir,
            outcome.maxqlog,
            list(outcome.have),
            missing,
        )
        stats.qlogs_missing_local += 1
        if outcome.qlog_parsed:
            # maxqlog grew (or similar) but files are not here yet; keep
            # last-known engaged and retry after sync fills the gaps.
            cache.mark_qlog_unparsed(name)
            cache.commit()
        return
    if outcome.kind == "empty":
        log.info(
            "%s%s empty qlog parse (samples=0); keeping last-known engaged",
            prefix,
            name,
        )
        return
    if outcome.kind != "parsed" or outcome.result is None:
        log.warning("qlog parse failed for %s: %s", name, outcome.error or outcome.kind)
        return
    result = outcome.result
    cache.save_engaged(
        name,
        result.engaged_time_s,
        result.source,
        result.not_in_park_time_s,
        result.weighted_engaged_time_s,
        result.steady_frac,
        result.parser_version,
        result.override_time_s,
        result.speed_miles,
    )
    cache.save_engagement(
        name,
        profile_version=PROFILE_VERSION,
        bin_m=int(BIN_M),
        sample_counts=result.engagement_samples,
        engaged_counts=result.engagement_engaged,
        disengage_m=result.engagement_disengage_m,
    )
    cache.commit()
    stats.qlogs_parsed += 1
    park_log = (
        result.not_in_park_time_s
        if result.not_in_park_time_s is not None
        else outcome.total_drive_time_s
    )
    log.info(
        "%s%s engaged=%.1fs override=%s weighted=%s not_in_park=%.1fs source=%s "
        "samples=%d gear_samples=%d speed_samples=%d speed_miles=%s parser=%d",
        prefix,
        name,
        result.engaged_time_s,
        (
            f"{result.override_time_s:.1f}s"
            if result.override_time_s is not None
            else "null"
        ),
        (
            f"{result.weighted_engaged_time_s:.1f}s"
            if result.weighted_engaged_time_s is not None
            else "null"
        ),
        park_log,
        result.source,
        result.sample_count,
        result.gear_sample_count,
        result.speed_sample_count,
        f"{result.speed_miles:.2f}" if result.speed_miles is not None else "null",
        result.parser_version,
    )


def _list_chunk(
    client: CommaClient,
    lo: int,
    hi: int,
    dongle_id: str,
    sample_logged: bool,
) -> tuple[list[RouteMeta], bool]:
    payload = client.list_routes_segments(lo, hi)
    if payload and not sample_logged:
        _log_length_fields(payload[0])
        sample_logged = True
    chunk = normalize_routes(payload, dongle_id)
    log.info("  chunk %s..%s → %d routes", lo, hi, len(chunk))
    if len(payload) >= 1000:
        log.warning(
            "chunk returned %d items — possible API cap; shrink CHUNK_DAYS.",
            len(payload),
        )
    return chunk, sample_logged


def _coalesce_start_windows(
    starts: list[int], pad_ms: int = _START_WINDOW_PAD_MS
) -> list[tuple[int, int]]:
    """Merge nearby drive starts into tiny targeted list windows."""
    if not starts:
        return []
    ordered = sorted(starts)
    windows: list[tuple[int, int]] = []
    lo = ordered[0]
    hi = ordered[0] + pad_ms
    for start in ordered[1:]:
        if start <= hi + pad_ms:
            hi = max(hi, start + pad_ms)
        else:
            windows.append((lo, hi))
            lo = start
            hi = start + pad_ms
    windows.append((lo, hi))
    return windows


def _log_length_fields(item: dict) -> None:
    """One-line dump of length-related keys from the first routes_segments object."""
    keys = sorted(str(k) for k in item.keys())
    log.info("routes_segments sample keys: %s", keys)
    for key in ("distance", "length", "length_miles"):
        if key in item:
            log.info("  sample %s=%r", key, item[key])


def _dedupe_routes(routes: list[RouteMeta]) -> list[RouteMeta]:
    """Keep the last listing per route_name; drop nameless rows (chunk overlap)."""
    by_name: dict[str, RouteMeta] = {}
    for meta in routes:
        if meta.route_name:
            by_name[meta.route_name] = meta
    return list(by_name.values())


def _window_start(
    cache: Cache,
    settings: Settings,
    *,
    backfill: bool,
    recheck_after_ms: int,
) -> int:
    watermark = cache.watermark_ms()
    if backfill or watermark == 0:
        start = datetime.fromisoformat(settings.backfill_start).replace(tzinfo=timezone.utc)
        return int(start.timestamp() * 1000)
    window = max(0, watermark - settings.recheck_hours * 3600 * 1000)
    settling = cache.earliest_settling_start_ms(recheck_after_ms)
    if settling is not None:
        window = min(window, settling)
    return window


def _ts_ms(item: dict, ms_key: str, iso_key: str) -> int:
    if ms_key in item:
        return int(item[ms_key])
    raw = item[iso_key]
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _meta_to_row(meta: RouteMeta) -> DriveRow:
    # API wall-clock; engage % uses not_in_park_time_s from the qlog parse.
    duration = max(0.0, (meta.end_time_utc_ms - meta.start_time_utc_ms) / 1000.0)
    return DriveRow(
        **asdict(meta),
        total_drive_time_s=duration,
        engaged_time_s=None,
        engaged_source=None,
        qlog_parsed=False,
    )
