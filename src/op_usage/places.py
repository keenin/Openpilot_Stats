"""Home and work centers for GPS commute detection.

The file lives outside git. Default path is ``~/.config/op-usage/places.json``.
Override with ``OP_USAGE_PLACES``. A path that ends in ``.toml`` is TOML.
Anything else is JSON.

Coordinates are never logged. A missing file, a bad file, or a file that
group or other users can read is not used.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)

HOME_RADIUS_M = 150.0
WORK_RADIUS_M = 500.0
EARTH_RADIUS_M = 6_371_000.0

_OTHER_BITS = 0o077


@dataclass(frozen=True)
class Place:
    latitude: float
    longitude: float
    radius_m: float


@dataclass(frozen=True)
class Places:
    home: Place
    work: Place


@dataclass(frozen=True)
class PlacesLoad:
    """``places`` is set only when the file was read and kept."""

    places: Places | None
    reason: str  # ok, missing, insecure, invalid


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


# Float error on an exact radius is a fraction of a millimeter.
_RADIUS_SLOP_M = 1e-4


def within(lat: float, lon: float, place: Place) -> bool:
    """True when the point is inside the place, including the radius edge."""
    return distance_m(lat, lon, place.latitude, place.longitude) <= place.radius_m + _RADIUS_SLOP_M


def is_commute_endpoints(
    start_lat: float,
    start_lon: float,
    end_lat: float,
    end_lon: float,
    places: Places,
) -> bool:
    """Home→work or work→home. Each place uses its own radius at either end."""
    start_home = within(start_lat, start_lon, places.home)
    start_work = within(start_lat, start_lon, places.work)
    end_home = within(end_lat, end_lon, places.home)
    end_work = within(end_lat, end_lon, places.work)
    return (start_home and end_work) or (start_work and end_home)


def load_places(path: Path) -> PlacesLoad:
    """Read places, or a reason not to use them. Never logs coordinates."""
    if not path.is_file():
        log.warning(
            "places file missing (%s); commute falls back to the route-id list",
            path,
        )
        return PlacesLoad(None, "missing")
    try:
        mode = path.stat().st_mode
    except OSError:
        log.warning(
            "places file %s could not be read; commute falls back to the route-id list",
            path,
        )
        return PlacesLoad(None, "invalid")
    if mode & _OTHER_BITS:
        log.warning(
            "places file %s is readable by group or others; refusing to use it. "
            "chmod 600 the file. Commute falls back to the route-id list",
            path,
        )
        return PlacesLoad(None, "insecure")
    try:
        places = _parse_places(path)
    except (OSError, ValueError, json.JSONDecodeError, tomllib.TOMLDecodeError):
        log.warning(
            "places file %s could not be read; commute falls back to the route-id list",
            path,
        )
        return PlacesLoad(None, "invalid")
    return PlacesLoad(places, "ok")


def places_from_path(path: Path | None) -> Places | None:
    """Settings helper. ``None`` path stays quiet (tests). A real path may warn."""
    if path is None:
        return None
    loaded = load_places(path)
    if loaded.places is None:
        return None
    log.info("commute places file %s", path)
    return loaded.places


def write_places_file(path: Path, places: Places) -> None:
    """Write JSON and force mode 0600. The directory is created if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "home": _place_dict(places.home),
        "work": _place_dict(places.work),
    }
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(path, 0o600)


def _place_dict(place: Place) -> dict[str, float]:
    return {
        "latitude": place.latitude,
        "longitude": place.longitude,
        "radius_m": place.radius_m,
    }


def _parse_places(path: Path) -> Places:
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".toml":
        raw = tomllib.loads(text)
    else:
        raw = json.loads(text)
    if not isinstance(raw, dict):
        raise ValueError("root")
    home = _place_from_obj(raw.get("home"), HOME_RADIUS_M)
    work = _place_from_obj(raw.get("work"), WORK_RADIUS_M)
    return Places(home=home, work=work)


def _place_from_obj(obj: object, default_radius: float) -> Place:
    if not isinstance(obj, dict):
        raise ValueError("place")
    lat = _as_float(_first(obj, "latitude", "lat"))
    lon = _as_float(_first(obj, "longitude", "lon"))
    if "radius_m" in obj:
        radius = _as_float(obj.get("radius_m"))
    else:
        radius = default_radius
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise ValueError("coordinate")
    if radius < 0:
        raise ValueError("radius")
    return Place(latitude=lat, longitude=lon, radius_m=radius)


def _first(obj: dict, *keys: str) -> object:
    for key in keys:
        if key in obj:
            return obj[key]
    raise ValueError("field")


def _as_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("number")
    return number
