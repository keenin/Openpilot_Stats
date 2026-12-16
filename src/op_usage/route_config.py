"""Thresholds for traces, places, and routes.

The file is ``~/.config/op-usage/routes.json``. Override with
``OP_USAGE_ROUTES``. A missing file uses the built-in numbers.
The file holds thresholds only. It has no coordinates.

Labels are ``~/.config/op-usage/route_labels.json``. Override with
``OP_USAGE_ROUTE_LABELS``. A missing file leaves the generated names.
The file maps a route number to a short name. It has no coordinates.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)

_ROUTES_NAME = "~/.config/op-usage/routes.json"
_LABELS_NAME = "~/.config/op-usage/route_labels.json"


@dataclass(frozen=True)
class RouteConfig:
    """Built-in thresholds. A routes file replaces any key it sets."""

    # Drop a fix when horizontal accuracy is above this. 0 means unknown.
    accuracy_m: float = 50.0
    # Start and end fixes within this distance share a place.
    place_radius_m: float = 250.0
    # An endpoint this close to configured home or work counts as that
    # place before the 250 m cluster step. Non-commute places stay at
    # place_radius_m. 0 turns the zone off.
    commute_zone_m: float = 2000.0
    # A drive matches a route when it stays inside this distance.
    match_m: float = 300.0
    # Share of the drive trace that must lie on the route.
    overlap: float = 0.70
    # qlog miles must sit within the larger of these two.
    length_frac: float = 0.10
    length_min_mi: float = 0.3
    # Drives under either cut get no route. Distance is checked first.
    min_miles: float = 1.0
    min_engaged_s: float = 60.0
    # Stored trace keeps about one point per this many meters.
    trace_step_m: float = 100.0
    # A clean-fix gap longer than this is not covered distance.
    cover_gap_m: float = 250.0
    # GPS step is a jump when it exceeds wheel_m * ratio + slack.
    jump_ratio: float = 2.0
    jump_slack_m: float = 50.0
    # Below this coverage a drive may join a route but does not shape it.
    shape_coverage: float = 0.70
    # Report band for a drive that just misses a route.
    near_miss_m: float = 450.0
    near_miss_overlap: float = 0.55
    # Fallback profile match. Mean absolute engaged-fraction gap.
    profile_max_diff: float = 0.20
    profile_margin: float = 0.10
    profile_overlap: float = 0.70
    # A path match wins over the next one when its mean deviation is
    # this fraction lower, or this many meters lower.
    dev_margin_frac: float = 0.25
    dev_margin_m: float = 50.0
    # Best branch needs at least this many drives on the route.
    best_min_drives: float = 3.0


def default_routes_path() -> Path:
    raw = (os.environ.get("OP_USAGE_ROUTES") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(_ROUTES_NAME).expanduser().resolve()


def default_route_labels_path() -> Path:
    raw = (os.environ.get("OP_USAGE_ROUTE_LABELS") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path(_LABELS_NAME).expanduser().resolve()


def load_route_config(path: Path | None = None) -> RouteConfig:
    """Read thresholds. A missing or bad file returns the built-in values."""
    chosen = default_routes_path() if path is None else path
    if not chosen.is_file():
        return RouteConfig()
    try:
        raw = json.loads(chosen.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        log.warning("routes file %s could not be read; using built-in thresholds", chosen)
        return RouteConfig()
    if not isinstance(raw, dict):
        log.warning("routes file %s is not an object; using built-in thresholds", chosen)
        return RouteConfig()
    values: dict[str, float] = {}
    known = {item.name for item in fields(RouteConfig)}
    for name in known:
        if name not in raw:
            continue
        number = _as_float(raw.get(name))
        if number is None or number < 0:
            log.warning("routes file key %s is not a positive number; using the default", name)
            continue
        values[name] = number
    return RouteConfig(**values)


def load_route_labels(path: Path | None = None) -> dict[int, str]:
    """Map route number to a private label. Missing file returns an empty map.

    The map is not logged. Keys that are not route numbers are ignored.
    """
    chosen = default_route_labels_path() if path is None else path
    if not chosen.is_file():
        return {}
    try:
        raw = json.loads(chosen.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        log.warning("route label file %s could not be read; generated names stay", chosen)
        return {}
    if not isinstance(raw, dict):
        log.warning("route label file %s is not an object; generated names stay", chosen)
        return {}
    labels: dict[int, str] = {}
    for key, value in raw.items():
        try:
            number = int(str(key).strip())
        except (TypeError, ValueError):
            continue
        if number < 1 or isinstance(value, bool) or not isinstance(value, str):
            continue
        text = value.strip()
        if text:
            labels[number] = text
    return labels


def _as_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number
