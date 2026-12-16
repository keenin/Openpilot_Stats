"""SQLite cache: per-route metadata, engaged time, incremental watermark.

qlog_parsed=1 rows are not re-read unless incoming maxqlog grew or
parses are explicitly cleared. The 24h end-time window is a listing
hint (see pipeline), not a nightly re-download trigger.
total_drive_time_s is API wall-clock; engage % uses not_in_park_time_s
after a parse. override_time_s is selfdriveState.overriding seconds
(NULL when those samples are missing). length_miles is comma distance.
qlog_miles is the vEgo integral when that parse had usable speed, else
NULL (fall back to length_miles). A metadata upsert does not clear
qlog_miles.

route_engagement holds one distance-bin profile per route (sample
counts, engaged counts, disengagement distances). It is created if
missing. Rows are updated in place. Opening the cache does not delete
them.

drive_traces, route_places, route_defs, and route_assignments are
private route data. They are created if missing. Opening the cache
does not delete them and does not reparse qlogs.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator

from op_usage import MIN_MILES
from op_usage.config import is_live_cache_path

SCHEMA_VERSION = "6"  # route tables; does not auto-clear qlog rows

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drives (
  route_name TEXT PRIMARY KEY,
  dongle_id TEXT NOT NULL,
  start_time_utc_ms INTEGER NOT NULL,
  end_time_utc_ms INTEGER NOT NULL,
  length_miles REAL NOT NULL,
  total_drive_time_s REAL NOT NULL,
  git_commit TEXT,
  git_branch TEXT,
  git_remote TEXT,
  maxqlog INTEGER,
  engaged_time_s REAL,
  engaged_source TEXT,
  not_in_park_time_s REAL,
  weighted_engaged_time_s REAL,
  steady_frac REAL,
  parser_version INTEGER,
  override_time_s REAL,
  qlog_miles REAL,
  qlog_parsed INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_drives_commit ON drives(git_commit);
CREATE INDEX IF NOT EXISTS idx_drives_start ON drives(start_time_utc_ms);

CREATE TABLE IF NOT EXISTS route_endpoints (
  route_name TEXT PRIMARY KEY,
  has_gps INTEGER NOT NULL,
  start_lat REAL,
  start_lon REAL,
  end_lat REAL,
  end_lon REAL,
  reader_version INTEGER,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS commit_weights (
  repo TEXT NOT NULL,
  git_commit TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (repo, git_commit)
);

CREATE TABLE IF NOT EXISTS route_engagement (
  route_name TEXT PRIMARY KEY,
  profile_version INTEGER NOT NULL,
  bin_m INTEGER NOT NULL,
  sample_counts TEXT NOT NULL,
  engaged_counts TEXT NOT NULL,
  disengage_m TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS drive_traces (
  route_name TEXT PRIMARY KEY,
  trace_version INTEGER NOT NULL,
  extract_key TEXT NOT NULL,
  coverage REAL NOT NULL,
  distance_m REAL NOT NULL,
  points TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_places (
  place_id INTEGER PRIMARY KEY,
  latitude REAL NOT NULL,
  longitude REAL NOT NULL,
  point_count INTEGER NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_defs (
  route_id INTEGER PRIMARY KEY,
  start_place INTEGER NOT NULL,
  end_place INTEGER NOT NULL,
  representative TEXT NOT NULL,
  typical_miles REAL,
  first_start_ms INTEGER NOT NULL,
  pair_route_id INTEGER,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS route_assignments (
  route_name TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  route_id INTEGER,
  start_place INTEGER,
  end_place INTEGER,
  reason TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
"""


@dataclass
class DriveRow:
    route_name: str
    dongle_id: str
    start_time_utc_ms: int
    end_time_utc_ms: int
    length_miles: float
    total_drive_time_s: float
    git_commit: str
    git_branch: str
    git_remote: str
    maxqlog: int | None
    engaged_time_s: float | None
    engaged_source: str | None
    qlog_parsed: bool
    updated_at: str = ""
    not_in_park_time_s: float | None = None
    weighted_engaged_time_s: float | None = None
    steady_frac: float | None = None
    parser_version: int | None = None
    override_time_s: float | None = None
    qlog_miles: float | None = None

    def miles(self) -> float:
        """Miles for filters and totals. vEgo integral, else comma distance."""
        if self.qlog_miles is not None:
            return float(self.qlog_miles)
        return float(self.length_miles)


@dataclass(frozen=True)
class RouteEndpoints:
    """Cached start/end fix, or a stored no-GPS result. Missing row means not parsed.

    ``reader_version`` is None on rows written before the wider segment
    window. A missing value is an older reader, not a reason to delete.
    """

    route_name: str
    start_lat: float | None
    start_lon: float | None
    end_lat: float | None
    end_lon: float | None
    reader_version: int | None = None

    @property
    def usable(self) -> bool:
        return None not in (self.start_lat, self.start_lon, self.end_lat, self.end_lon)


@dataclass(frozen=True)
class TraceRow:
    """Private thinned trace. ``points`` is lat, lon, wheel meters."""

    route_name: str
    trace_version: int
    extract_key: str
    coverage: float
    distance_m: float
    points: tuple[tuple[float, float, float], ...]


@dataclass(frozen=True)
class PlaceRow:
    """One clustered end point. Coordinates stay in this private cache."""

    place_id: int
    latitude: float
    longitude: float
    point_count: int


@dataclass(frozen=True)
class RouteDef:
    """A numbered route. ``route_id`` does not change once stored."""

    route_id: int
    start_place: int
    end_place: int
    representative: str
    typical_miles: float | None
    first_start_ms: int
    pair_route_id: int | None


@dataclass(frozen=True)
class Assignment:
    """One drive's route status. The drive row itself is not this record."""

    route_name: str
    status: str
    route_id: int | None
    start_place: int | None
    end_place: int | None
    reason: str


@dataclass(frozen=True)
class EngagementRow:
    """Cached distance profile. Counts are JSON lists. No coordinates."""

    route_name: str
    profile_version: int
    bin_m: int
    sample_counts: tuple[int, ...]
    engaged_counts: tuple[int, ...]
    disengage_m: tuple[float, ...]


class Cache:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA_SQL)
        self._migrate_drives_columns()
        self._migrate_endpoint_columns()
        previous = self.get_meta("schema_version")
        self.set_meta("schema_version", SCHEMA_VERSION)
        self._conn.commit()
        self.schema_upgraded_from = previous if previous and previous != SCHEMA_VERSION else None

    def _migrate_drives_columns(self) -> None:
        """Add columns introduced after the original CREATE TABLE."""
        cols = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(drives)")}
        if "not_in_park_time_s" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN not_in_park_time_s REAL")
        if "weighted_engaged_time_s" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN weighted_engaged_time_s REAL")
        if "steady_frac" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN steady_frac REAL")
        if "parser_version" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN parser_version INTEGER")
        if "override_time_s" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN override_time_s REAL")
        if "qlog_miles" not in cols:
            self._conn.execute("ALTER TABLE drives ADD COLUMN qlog_miles REAL")

    def _migrate_endpoint_columns(self) -> None:
        """Add endpoint columns without dropping or rewriting existing rows."""
        cols = {str(row[1]) for row in self._conn.execute("PRAGMA table_info(route_endpoints)")}
        if "reader_version" not in cols:
            self._conn.execute("ALTER TABLE route_endpoints ADD COLUMN reader_version INTEGER")

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Cache:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def get_meta(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def watermark_ms(self) -> int:
        raw = self.get_meta("watermark_ms")
        return int(raw) if raw else 0

    def set_watermark_ms(self, ms: int) -> None:
        current = self.watermark_ms()
        if ms > current:
            self.set_meta("watermark_ms", str(ms))

    def mark_run(self) -> None:
        self.set_meta("last_run_iso", _now())

    def get_drive(self, route_name: str) -> DriveRow | None:
        row = self._conn.execute("SELECT * FROM drives WHERE route_name = ?", (route_name,)).fetchone()
        return None if row is None else _row_to_drive(row)

    def upsert_route_meta(self, drive: DriveRow) -> None:
        """Insert or refresh comma API metadata. Does not clear cached qlog parse."""
        self._conn.execute(_UPSERT_ROUTE_SQL, _drive_values(drive, qlog_parsed=0))

    def save_engaged(
        self,
        route_name: str,
        engaged_time_s: float,
        engaged_source: str,
        not_in_park_time_s: float | None = None,
        weighted_engaged_time_s: float | None = None,
        steady_frac: float | None = None,
        parser_version: int | None = None,
        override_time_s: float | None = None,
        qlog_miles: float | None = None,
    ) -> None:
        self._conn.execute(
            """
            UPDATE drives SET
              engaged_time_s = ?, engaged_source = ?, not_in_park_time_s = ?,
              weighted_engaged_time_s = ?, steady_frac = ?, parser_version = ?,
              override_time_s = ?, qlog_miles = ?,
              qlog_parsed = 1, updated_at = ?
            WHERE route_name = ?
            """,
            (
                engaged_time_s,
                engaged_source,
                not_in_park_time_s,
                weighted_engaged_time_s,
                steady_frac,
                parser_version,
                override_time_s,
                qlog_miles,
                _now(),
                route_name,
            ),
        )

    def save_qlog_miles(
        self,
        route_name: str,
        qlog_miles: float | None,
        parser_version: int,
    ) -> None:
        """Store the vEgo integral and stamp the parser. Leaves engaged times.

        ``qlog_miles`` NULL means this parser found no usable speed, so the
        page keeps comma ``length_miles``. Does not touch qlog files.
        """
        self._conn.execute(
            """
            UPDATE drives SET
              qlog_miles = ?,
              parser_version = ?,
              updated_at = ?
            WHERE route_name = ?
            """,
            (qlog_miles, parser_version, _now(), route_name),
        )

    def mark_qlog_unparsed(self, route_name: str) -> None:
        """Clear qlog_parsed so a later local parse retries. Keeps last engaged times."""
        self._conn.execute(
            "UPDATE drives SET qlog_parsed = 0, updated_at = ? WHERE route_name = ?",
            (_now(), route_name),
        )

    def clear_engaged_parses(self, route_names: Iterable[str] | None = None) -> int:
        """Drop cached qlog results so the next fetch re-reads those routes.

        qlog_parsed=1 (including zeros) is otherwise skipped forever. If
        route_names is given, only those rows are cleared.
        """
        sql = """
            UPDATE drives SET
              qlog_parsed = 0,
              engaged_time_s = NULL,
              engaged_source = NULL,
              not_in_park_time_s = NULL,
              weighted_engaged_time_s = NULL,
              steady_frac = NULL,
              parser_version = NULL,
              override_time_s = NULL,
              qlog_miles = NULL,
              updated_at = ?
        """
        if route_names is None:
            cur = self._conn.execute(sql, (_now(),))
        else:
            names = [name for name in route_names if name]
            if not names:
                return 0
            placeholders = ",".join("?" * len(names))
            cur = self._conn.execute(
                f"{sql} WHERE route_name IN ({placeholders})",
                (_now(), *names),
            )
        return int(cur.rowcount or 0)

    def needs_qlog_parse(self, drive: DriveRow) -> bool:
        """True if incoming API metadata still needs a local qlog parse.

        Parse only when the row is unparsed or incoming maxqlog grew.
        `drive` must be the *new* listing, compared before upsert_route_meta.
        """
        existing = self.get_drive(drive.route_name)
        if existing is None or not existing.qlog_parsed:
            return True
        old, new = existing.maxqlog, drive.maxqlog
        return new is not None and (old is None or new > old)

    def earliest_settling_start_ms(self, recheck_after_ms: int) -> int | None:
        """Earliest start among in-flight / recently-ended cached drives.

        Used to keep settling routes in the nightly *list* window so
        maxqlog growth is visible. Does not include ancient unparsed rows.
        """
        row = self._conn.execute(
            "SELECT MIN(start_time_utc_ms) FROM drives WHERE end_time_utc_ms >= ?",
            (recheck_after_ms,),
        ).fetchone()
        if row is None or row[0] is None:
            return None
        return int(row[0])

    def late_upload_starts(self, *, since_ms: int, recheck_after_ms: int) -> list[int]:
        """Start times of completed-but-recent drives (late qlog uploads).

        `since_ms <= end < recheck_after_ms` — older than the 24h settling
        list window, but recent enough that comma may still append qlogs.
        """
        rows = self._conn.execute(
            """
            SELECT start_time_utc_ms FROM drives
            WHERE end_time_utc_ms >= ? AND end_time_utc_ms < ?
            ORDER BY start_time_utc_ms
            """,
            (since_ms, recheck_after_ms),
        )
        return [int(row[0]) for row in rows]

    def iter_drives(self) -> Iterator[DriveRow]:
        for row in self._conn.execute("SELECT * FROM drives"):
            yield _row_to_drive(row)

    def get_route_endpoints(self, route_name: str) -> RouteEndpoints | None:
        row = self._conn.execute(
            "SELECT * FROM route_endpoints WHERE route_name = ?",
            (route_name,),
        ).fetchone()
        return None if row is None else _row_to_endpoints(row)

    def endpoint_map(self) -> dict[str, RouteEndpoints]:
        out: dict[str, RouteEndpoints] = {}
        for row in self._conn.execute("SELECT * FROM route_endpoints"):
            item = _row_to_endpoints(row)
            out[item.route_name] = item
        return out

    def save_route_endpoints(
        self,
        route_name: str,
        *,
        start_lat: float | None,
        start_lon: float | None,
        end_lat: float | None,
        end_lon: float | None,
        reader_version: int | None = None,
    ) -> None:
        has_gps = int(
            start_lat is not None
            and start_lon is not None
            and end_lat is not None
            and end_lon is not None
        )
        self._conn.execute(
            """
            INSERT INTO route_endpoints (
              route_name, has_gps, start_lat, start_lon, end_lat, end_lon,
              reader_version, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_name) DO UPDATE SET
              has_gps = excluded.has_gps,
              start_lat = excluded.start_lat,
              start_lon = excluded.start_lon,
              end_lat = excluded.end_lat,
              end_lon = excluded.end_lon,
              reader_version = excluded.reader_version,
              updated_at = excluded.updated_at
            """,
            (
                route_name,
                has_gps,
                start_lat,
                start_lon,
                end_lat,
                end_lon,
                reader_version,
                _now(),
            ),
        )

    def replace_all(self, drives: Iterable[DriveRow]) -> None:
        """Used by demo/fixtures — full replace, no comma API."""
        if is_live_cache_path(self.path):
            raise RuntimeError(
                "refusing to DELETE FROM drives on the live cache "
                f"({self.path}). Pass --cache to a temp sqlite for demo."
            )
        self._conn.execute("DELETE FROM drives")
        self._conn.execute("DELETE FROM route_endpoints")
        self._conn.execute("DELETE FROM route_engagement")
        self._conn.execute("DELETE FROM drive_traces")
        self._conn.execute("DELETE FROM route_places")
        self._conn.execute("DELETE FROM route_defs")
        self._conn.execute("DELETE FROM route_assignments")
        for drive in drives:
            self._conn.execute(_DRIVE_INSERT_SQL, _drive_values(drive, qlog_parsed=1))
        self._conn.commit()

    def get_commit_weights(self, repo: str, git_commit: str) -> str | None:
        row = self._conn.execute(
            "SELECT fingerprint FROM commit_weights WHERE repo = ? AND git_commit = ?",
            (repo, git_commit.lower()),
        ).fetchone()
        return None if row is None else str(row["fingerprint"])

    def set_commit_weights(self, repo: str, git_commit: str, fingerprint: str) -> None:
        self._conn.execute(
            """
            INSERT INTO commit_weights(repo, git_commit, fingerprint, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(repo, git_commit) DO UPDATE SET
              fingerprint = excluded.fingerprint,
              updated_at = excluded.updated_at
            """,
            (repo, git_commit.lower(), fingerprint, _now()),
        )

    def get_engagement(self, route_name: str) -> EngagementRow | None:
        row = self._conn.execute(
            "SELECT * FROM route_engagement WHERE route_name = ?",
            (route_name,),
        ).fetchone()
        return None if row is None else _row_to_engagement(row)

    def engagement_map(self) -> dict[str, EngagementRow]:
        out: dict[str, EngagementRow] = {}
        for row in self._conn.execute("SELECT * FROM route_engagement"):
            item = _row_to_engagement(row)
            if item is not None:
                out[item.route_name] = item
        return out

    def save_engagement(
        self,
        route_name: str,
        *,
        profile_version: int,
        bin_m: int,
        sample_counts: Iterable[int],
        engaged_counts: Iterable[int],
        disengage_m: Iterable[float],
    ) -> None:
        """Insert or replace one route's profile. Other routes stay as stored."""
        self._conn.execute(
            """
            INSERT INTO route_engagement (
              route_name, profile_version, bin_m,
              sample_counts, engaged_counts, disengage_m, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_name) DO UPDATE SET
              profile_version = excluded.profile_version,
              bin_m = excluded.bin_m,
              sample_counts = excluded.sample_counts,
              engaged_counts = excluded.engaged_counts,
              disengage_m = excluded.disengage_m,
              updated_at = excluded.updated_at
            """,
            (
                route_name,
                int(profile_version),
                int(bin_m),
                json.dumps([int(value) for value in sample_counts]),
                json.dumps([int(value) for value in engaged_counts]),
                json.dumps([float(value) for value in disengage_m]),
                _now(),
            ),
        )

    def routes_clustered(self) -> bool:
        return self.get_meta("routes_clustered") == "1"

    def set_routes_clustered(self) -> None:
        self.set_meta("routes_clustered", "1")

    def get_trace(self, route_name: str) -> TraceRow | None:
        row = self._conn.execute(
            "SELECT * FROM drive_traces WHERE route_name = ?",
            (route_name,),
        ).fetchone()
        return None if row is None else _row_to_trace(row)

    def trace_map(self) -> dict[str, TraceRow]:
        out: dict[str, TraceRow] = {}
        for row in self._conn.execute("SELECT * FROM drive_traces"):
            item = _row_to_trace(row)
            if item is not None:
                out[item.route_name] = item
        return out

    def save_trace(
        self,
        route_name: str,
        *,
        trace_version: int,
        extract_key: str,
        coverage: float,
        distance_m: float,
        points: Iterable[tuple[float, float, float]],
    ) -> None:
        """Insert or update one trace. Other drives stay as stored."""
        payload = [
            [float(lat), float(lon), float(dist)]
            for lat, lon, dist in points
        ]
        self._conn.execute(
            """
            INSERT INTO drive_traces (
              route_name, trace_version, extract_key, coverage, distance_m,
              points, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_name) DO UPDATE SET
              trace_version = excluded.trace_version,
              extract_key = excluded.extract_key,
              coverage = excluded.coverage,
              distance_m = excluded.distance_m,
              points = excluded.points,
              updated_at = excluded.updated_at
            """,
            (
                route_name,
                int(trace_version),
                extract_key,
                float(coverage),
                float(distance_m),
                json.dumps(payload),
                _now(),
            ),
        )

    def place_map(self) -> dict[int, PlaceRow]:
        out: dict[int, PlaceRow] = {}
        for row in self._conn.execute("SELECT * FROM route_places"):
            item = PlaceRow(
                place_id=int(row["place_id"]),
                latitude=float(row["latitude"]),
                longitude=float(row["longitude"]),
                point_count=int(row["point_count"]),
            )
            out[item.place_id] = item
        return out

    def save_place(
        self,
        place_id: int,
        *,
        latitude: float,
        longitude: float,
        point_count: int,
    ) -> None:
        """Insert or update one place. Other places stay as stored."""
        self._conn.execute(
            """
            INSERT INTO route_places (
              place_id, latitude, longitude, point_count, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(place_id) DO UPDATE SET
              latitude = excluded.latitude,
              longitude = excluded.longitude,
              point_count = excluded.point_count,
              updated_at = excluded.updated_at
            """,
            (int(place_id), float(latitude), float(longitude), int(point_count), _now()),
        )

    def route_def_map(self) -> dict[int, RouteDef]:
        out: dict[int, RouteDef] = {}
        for row in self._conn.execute("SELECT * FROM route_defs"):
            raw_miles = row["typical_miles"]
            raw_pair = row["pair_route_id"]
            item = RouteDef(
                route_id=int(row["route_id"]),
                start_place=int(row["start_place"]),
                end_place=int(row["end_place"]),
                representative=str(row["representative"]),
                typical_miles=None if raw_miles is None else float(raw_miles),
                first_start_ms=int(row["first_start_ms"]),
                pair_route_id=None if raw_pair is None else int(raw_pair),
            )
            out[item.route_id] = item
        return out

    def save_route_def(
        self,
        route_id: int,
        *,
        start_place: int,
        end_place: int,
        representative: str,
        typical_miles: float | None,
        first_start_ms: int,
        pair_route_id: int | None,
    ) -> None:
        """Insert or update one numbered route. The route number stays."""
        self._conn.execute(
            """
            INSERT INTO route_defs (
              route_id, start_place, end_place, representative, typical_miles,
              first_start_ms, pair_route_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_id) DO UPDATE SET
              start_place = excluded.start_place,
              end_place = excluded.end_place,
              representative = excluded.representative,
              typical_miles = excluded.typical_miles,
              first_start_ms = excluded.first_start_ms,
              pair_route_id = excluded.pair_route_id,
              updated_at = excluded.updated_at
            """,
            (
                int(route_id),
                int(start_place),
                int(end_place),
                representative,
                typical_miles,
                int(first_start_ms),
                pair_route_id,
                _now(),
            ),
        )

    def assignment_map(self) -> dict[str, Assignment]:
        out: dict[str, Assignment] = {}
        for row in self._conn.execute("SELECT * FROM route_assignments"):
            raw_route = row["route_id"]
            raw_start = row["start_place"]
            raw_end = row["end_place"]
            item = Assignment(
                route_name=str(row["route_name"]),
                status=str(row["status"]),
                route_id=None if raw_route is None else int(raw_route),
                start_place=None if raw_start is None else int(raw_start),
                end_place=None if raw_end is None else int(raw_end),
                reason=str(row["reason"]),
            )
            out[item.route_name] = item
        return out

    def save_assignment(
        self,
        route_name: str,
        *,
        status: str,
        route_id: int | None,
        start_place: int | None,
        end_place: int | None,
        reason: str,
    ) -> None:
        """Insert or update one drive's route status. The drive row stays."""
        self._conn.execute(
            """
            INSERT INTO route_assignments (
              route_name, status, route_id, start_place, end_place, reason, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(route_name) DO UPDATE SET
              status = excluded.status,
              route_id = excluded.route_id,
              start_place = excluded.start_place,
              end_place = excluded.end_place,
              reason = excluded.reason,
              updated_at = excluded.updated_at
            """,
            (route_name, status, route_id, start_place, end_place, reason, _now()),
        )

    def commit(self) -> None:
        self._conn.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_DRIVE_INSERT_SQL = """
INSERT INTO drives (
  route_name, dongle_id, start_time_utc_ms, end_time_utc_ms,
  length_miles, total_drive_time_s, git_commit, git_branch, git_remote,
  maxqlog, engaged_time_s, engaged_source, not_in_park_time_s,
  weighted_engaged_time_s, steady_frac, parser_version, override_time_s,
  qlog_parsed, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# Last-known-good: blank incoming git_* does not clobber a cached value.
_KEEP_NONEMPTY = (
    "CASE WHEN excluded.{0} IS NOT NULL AND TRIM(excluded.{0}) != '' "
    "THEN excluded.{0} ELSE drives.{0} END"
)

_UPSERT_ROUTE_SQL = _DRIVE_INSERT_SQL + f"""
ON CONFLICT(route_name) DO UPDATE SET
  dongle_id = excluded.dongle_id,
  start_time_utc_ms = excluded.start_time_utc_ms,
  end_time_utc_ms = excluded.end_time_utc_ms,
  length_miles = CASE
    WHEN excluded.length_miles >= {MIN_MILES} THEN excluded.length_miles
    WHEN drives.length_miles >= {MIN_MILES} THEN drives.length_miles
    WHEN excluded.length_miles > 0 THEN excluded.length_miles
    ELSE drives.length_miles
  END,
  total_drive_time_s = excluded.total_drive_time_s,
  git_commit = {_KEEP_NONEMPTY.format("git_commit")},
  git_branch = {_KEEP_NONEMPTY.format("git_branch")},
  git_remote = {_KEEP_NONEMPTY.format("git_remote")},
  maxqlog = excluded.maxqlog,
  updated_at = excluded.updated_at
"""
# qlog_miles is not in the UPDATE. A metadata refresh must not replace a
# vEgo integral with comma distance.


def _drive_values(drive: DriveRow, qlog_parsed: int) -> tuple:
    return (
        drive.route_name,
        drive.dongle_id,
        drive.start_time_utc_ms,
        drive.end_time_utc_ms,
        drive.length_miles,
        drive.total_drive_time_s,
        drive.git_commit,
        drive.git_branch,
        drive.git_remote,
        drive.maxqlog,
        drive.engaged_time_s,
        drive.engaged_source,
        drive.not_in_park_time_s,
        drive.weighted_engaged_time_s,
        drive.steady_frac,
        drive.parser_version,
        drive.override_time_s,
        qlog_parsed,
        _now(),
    )


def _row_to_drive(row: sqlite3.Row) -> DriveRow:
    raw_park = row["not_in_park_time_s"]
    keys = row.keys()
    raw_weighted = row["weighted_engaged_time_s"] if "weighted_engaged_time_s" in keys else None
    raw_frac = row["steady_frac"] if "steady_frac" in keys else None
    raw_ver = row["parser_version"] if "parser_version" in keys else None
    raw_override = row["override_time_s"] if "override_time_s" in keys else None
    raw_qlog_miles = row["qlog_miles"] if "qlog_miles" in keys else None
    return DriveRow(
        route_name=row["route_name"],
        dongle_id=row["dongle_id"],
        start_time_utc_ms=int(row["start_time_utc_ms"]),
        end_time_utc_ms=int(row["end_time_utc_ms"]),
        length_miles=float(row["length_miles"]),
        total_drive_time_s=float(row["total_drive_time_s"]),
        git_commit=row["git_commit"] or "",
        git_branch=row["git_branch"] or "",
        git_remote=row["git_remote"] or "",
        maxqlog=row["maxqlog"],
        engaged_time_s=None if row["engaged_time_s"] is None else float(row["engaged_time_s"]),
        engaged_source=row["engaged_source"],
        qlog_parsed=bool(row["qlog_parsed"]),
        updated_at=row["updated_at"] or "",
        not_in_park_time_s=None if raw_park is None else float(raw_park),
        weighted_engaged_time_s=None if raw_weighted is None else float(raw_weighted),
        steady_frac=None if raw_frac is None else float(raw_frac),
        parser_version=None if raw_ver is None else int(raw_ver),
        override_time_s=None if raw_override is None else float(raw_override),
        qlog_miles=None if raw_qlog_miles is None else float(raw_qlog_miles),
    )


def _opt_float(value: object) -> float | None:
    if value is None:
        return None
    return float(value)  # sqlite REAL


def _loads_ints(raw: object) -> tuple[int, ...] | None:
    try:
        values = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list):
        return None
    try:
        return tuple(int(value) for value in values)
    except (TypeError, ValueError):
        return None


def _loads_floats(raw: object) -> tuple[float, ...] | None:
    try:
        values = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list):
        return None
    try:
        return tuple(float(value) for value in values)
    except (TypeError, ValueError):
        return None


def _row_to_engagement(row: sqlite3.Row) -> EngagementRow | None:
    samples = _loads_ints(row["sample_counts"])
    engaged = _loads_ints(row["engaged_counts"])
    disengage = _loads_floats(row["disengage_m"])
    if samples is None or engaged is None or disengage is None:
        return None
    return EngagementRow(
        route_name=row["route_name"],
        profile_version=int(row["profile_version"]),
        bin_m=int(row["bin_m"]),
        sample_counts=samples,
        engaged_counts=engaged,
        disengage_m=disengage,
    )


def _loads_points(raw: object) -> tuple[tuple[float, float, float], ...] | None:
    try:
        values = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    if not isinstance(values, list):
        return None
    points: list[tuple[float, float, float]] = []
    for item in values:
        if not isinstance(item, list) or len(item) < 3:
            return None
        try:
            lat = float(item[0])
            lon = float(item[1])
            dist = float(item[2])
        except (TypeError, ValueError):
            return None
        points.append((lat, lon, dist))
    return tuple(points)


def _row_to_trace(row: sqlite3.Row) -> TraceRow | None:
    points = _loads_points(row["points"])
    if points is None:
        return None
    return TraceRow(
        route_name=str(row["route_name"]),
        trace_version=int(row["trace_version"]),
        extract_key=str(row["extract_key"]),
        coverage=float(row["coverage"]),
        distance_m=float(row["distance_m"]),
        points=points,
    )


def _row_to_endpoints(row: sqlite3.Row) -> RouteEndpoints:
    keys = row.keys()
    raw_reader = row["reader_version"] if "reader_version" in keys else None
    return RouteEndpoints(
        route_name=row["route_name"],
        start_lat=_opt_float(row["start_lat"]),
        start_lon=_opt_float(row["start_lon"]),
        end_lat=_opt_float(row["end_lat"]),
        end_lon=_opt_float(row["end_lon"]),
        reader_version=None if raw_reader is None else int(raw_reader),
    )
