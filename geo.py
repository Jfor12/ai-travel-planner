"""
Checks the places a guide mentions against OpenStreetMap (Nominatim), so map
pins come from a geocoder instead of coordinates the language model guessed.

Nominatim's usage policy: at most one request per second, an identifying
User-Agent, and cache results. Guides are cached, so this runs rarely.
"""

import json
import math
import os
import threading
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GEOCODER_URL = os.getenv("GEOCODER_URL", "https://nominatim.openstreetmap.org/search")
USER_AGENT = "ai-travel-planner/1.1 (+https://github.com/Jfor12/ai-travel-planner)"
# A place further than this from the middle of the destination is a wrong match. The limit follows the
# destination's own size on the map (half its bounding box), kept between these two: a small town still
# gets its outskirts, and a sprawling municipality such as Rome doesn't let a namesake hamlet 30 km out
# pass for the old town (19 Dec 2026: it was a flat 60 km).
MIN_DISTANCE_KM = 10
MAX_DISTANCE_KM = 20
CANDIDATES = 5  # matches asked for per place; the nearest to the middle of the destination wins
# What counts as somewhere to travel to: cities, towns, regions, islands, lakes and coasts. A shop, a street
# or a bus stop that happens to match the text does not.
DESTINATION_CATEGORIES = {"boundary", "place", "natural"}

_lock = threading.Lock()
_last_request = 0.0
_cache = {}


class GeocoderUnavailable(Exception):
    pass


def _fetch(query, limit=1):
    """One Nominatim lookup, spaced at least a second from the previous one."""
    global _last_request
    with _lock:
        wait = 1.0 - (time.monotonic() - _last_request)
        if wait > 0:
            time.sleep(wait)
        url = f"{GEOCODER_URL}?{urlencode({'q': query, 'format': 'jsonv2', 'limit': limit})}"
        request = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
        try:
            with urlopen(request, timeout=8) as response:
                return json.load(response)
        except Exception as error:
            raise GeocoderUnavailable(str(error)) from error
        finally:
            _last_request = time.monotonic()


def _lookup(query, limit=1):
    """The geocoder's matches for a query, cached. Raises GeocoderUnavailable if it can't be reached."""
    key = (query.strip().lower(), limit)
    if key not in _cache:
        _cache[key] = _fetch(query, limit) or []
    return _cache[key]


def _point(result):
    return float(result["lat"]), float(result["lon"])


def distance_km(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def find_destination(destination):
    """Where a destination is: {"lat", "lon", "radius_km"}, or None if the map has no city, region or
    island by that name. Raises GeocoderUnavailable if the service can't be reached."""
    for result in _lookup(destination):
        if result.get("category", "place") not in DESTINATION_CATEGORIES:
            continue
        centre = _point(result)
        radius = MIN_DISTANCE_KM
        try:
            south, north, west, east = map(float, result["boundingbox"])
            radius = distance_km((south, west), (north, east)) / 2
        except (KeyError, TypeError, ValueError):
            pass
        return {"lat": centre[0], "lon": centre[1], "radius_km": min(max(radius, MIN_DISTANCE_KM), MAX_DISTANCE_KM)}
    return None


def verify_locations(destination, locations):
    """Coordinates for places, from the geocoder. Each location is {"name"} or {"name", "lat", "lon"}.

    Of the geocoder's matches for a place, the one nearest the middle of the destination is used. Places it
    can't find, or finds only far from the destination, are dropped: no pin is better than a wrong one. If
    the geocoder is down, the original coordinates are kept so the map still works.
    """
    if not locations:
        return locations
    guessed = [loc for loc in locations if loc.get("lat") is not None and loc.get("lon") is not None]
    try:
        found = find_destination(destination)
        if found is None:
            return []  # nowhere to measure from, so nothing can be checked
        centre = (found["lat"], found["lon"])
        verified = []
        for loc in locations:
            matches = [_point(result) for result in _lookup(f"{loc['name']}, {destination}", CANDIDATES)]
            if not matches:
                continue
            point = min(matches, key=lambda p: distance_km(centre, p))
            if distance_km(centre, point) <= found["radius_km"]:
                verified.append({"name": loc["name"], "lat": round(point[0], 5), "lon": round(point[1], 5)})
        return verified
    except GeocoderUnavailable:
        return guessed  # names without coordinates can't be pinned
