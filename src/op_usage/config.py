"""Load settings from env / ~/.config/op-usage/credentials.env (never from git)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_CACHE = "~/.cache/op-usage/op-usage.sqlite"
DEFAULT_QLOG_DIR = "~/.cache/op-usage/qlogs"
DEFAULT_SITE = "./site"
# Route ids only. Never coordinates. Stays outside the repo.
DEFAULT_COMMUTE_ROUTES = "~/.config/op-usage/commute_routes.txt"
# Home/work centers. Stays outside the repo. Never commit this file.
DEFAULT_PLACES = "~/.config/op-usage/places.json"


def _expand(path: str) -> Path:
    return Path(path).expanduser().resolve()


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip("'").strip('"')
        if key and key not in os.environ:
            os.environ[key] = value


def load_credential_files() -> list[Path]:
    """Load first-found config files. Existing process env always wins."""
    loaded: list[Path] = []
    seen: set[Path] = set()
    explicit = os.environ.get("OP_USAGE_CONFIG")
    candidates: list[Path] = []
    if explicit:
        candidates.append(_expand(explicit))
    candidates.append(_expand("~/.config/op-usage/credentials.env"))
    candidates.append(Path.cwd() / ".env")
    for path in candidates:
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        _load_env_file(path)
        loaded.append(path)
    return loaded


@dataclass(frozen=True)
class Settings:
    comma_jwt: str | None
    dongle_id: str | None
    api_base: str
    cache_path: Path
    qlog_dir: Path
    site_dir: Path
    display_tz: str
    backfill_start: str
    openpilot_path: Path | None
    cereal_path: Path | None
    chunk_days: int
    recheck_hours: int
    files_min_interval_s: float
    request_timeout_s: float
    parse_jobs: int = 1
    # None skips the commute split (tests). load_settings always sets a path;
    # a missing file there still renders one table.
    commute_routes_path: Path | None = None
    # None skips the places file (tests). load_settings always sets a path.
    places_path: Path | None = None

    @property
    def has_auth(self) -> bool:
        return bool(self.comma_jwt and self.dongle_id)


def default_cache_path() -> Path:
    return _expand(DEFAULT_CACHE)


def default_site_dir() -> Path:
    return _expand(DEFAULT_SITE)


def default_qlog_dir() -> Path:
    return _expand(DEFAULT_QLOG_DIR)


def default_commute_routes_path() -> Path:
    return _expand(DEFAULT_COMMUTE_ROUTES)


def default_places_path() -> Path:
    return _expand(DEFAULT_PLACES)


def is_live_cache_path(path: Path) -> bool:
    return path.expanduser().resolve() == default_cache_path()


def is_live_site_dir(path: Path) -> bool:
    return path.expanduser().resolve() == default_site_dir()


def is_live_qlog_dir(path: Path) -> bool:
    return path.expanduser().resolve() == default_qlog_dir()


def default_parse_jobs() -> int:
    """Local qlog parse workers. `--jobs 1` is serial. Cap keeps pools bounded."""
    return min(32, max(1, os.cpu_count() or 1))


def parse_jobs_from_env() -> int:
    raw = os.environ.get("OP_USAGE_JOBS")
    if raw is None or not str(raw).strip():
        return default_parse_jobs()
    try:
        n = int(str(raw).strip())
    except ValueError:
        raise SystemExit(f"OP_USAGE_JOBS must be an integer >= 1, got {raw!r}") from None
    if n < 1:
        raise SystemExit("OP_USAGE_JOBS must be >= 1")
    return n


def load_settings() -> Settings:
    load_credential_files()
    jwt = os.environ.get("COMMA_JWT") or None
    dongle = os.environ.get("DONGLE_ID") or None
    op_path = os.environ.get("OPENPILOT_PATH")
    cereal_path = os.environ.get("CEREAL_PATH")
    return Settings(
        comma_jwt=jwt.strip() if jwt else None,
        dongle_id=dongle.strip() if dongle else None,
        api_base=os.environ.get("COMMA_API_BASE", "https://api.commadotai.com").rstrip("/"),
        cache_path=_expand(os.environ.get("CACHE_PATH", DEFAULT_CACHE)),
        qlog_dir=_expand(
            os.environ.get("OP_USAGE_QLOG_DIR")
            or os.environ.get("QLOG_DIR")
            or DEFAULT_QLOG_DIR
        ),
        site_dir=_expand(os.environ.get("SITE_DIR", DEFAULT_SITE)),
        display_tz=os.environ.get("DISPLAY_TZ", "America/Los_Angeles"),
        backfill_start=os.environ.get("BACKFILL_START", "2018-01-01"),
        openpilot_path=_expand(op_path) if op_path else None,
        cereal_path=_expand(cereal_path) if cereal_path else None,
        chunk_days=int(os.environ.get("CHUNK_DAYS", "14")),
        recheck_hours=int(os.environ.get("RECHECK_HOURS", "24")),
        files_min_interval_s=float(os.environ.get("FILES_MIN_INTERVAL_S", "13")),
        request_timeout_s=float(os.environ.get("REQUEST_TIMEOUT_S", "60")),
        parse_jobs=parse_jobs_from_env(),
        commute_routes_path=_commute_routes_path_from_env(),
        places_path=_places_path_from_env(),
    )


def _commute_routes_path_from_env() -> Path:
    raw = (os.environ.get("OP_USAGE_COMMUTE_ROUTES") or "").strip()
    if raw:
        return _expand(raw)
    return default_commute_routes_path()


def _places_path_from_env() -> Path:
    raw = (os.environ.get("OP_USAGE_PLACES") or "").strip()
    if raw:
        return _expand(raw)
    return default_places_path()
