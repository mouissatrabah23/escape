"""
Dynamic Evacuation & OSRM Avoidance engine.

Given a citizen's location and an active hazard polygon, this module:
  1. Ranks candidate safe assembly points across all 58 wilaya-capital hubs
     (outside the hazard AND outside an extended downwind exclusion zone,
     biased toward the upwind escape bearing).
  2. Queries the public OSRM server for driving routes to those candidates,
     with exponential-backoff retries against transient failures.
  3. Rejects/detours any route geometry that intersects the hazard polygon.
  4. Falls back to a pure vector compass heading if OSRM is unreachable or
     the whole search exceeds its time budget — this path never raises.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import httpx
from shapely.geometry import LineString, Point, mapping

import config
import hazard_engine
from hazard_engine import HazardZone

logger = logging.getLogger(__name__)


@dataclass
class SafeRoute:
    coordinates: list[tuple[float, float]]   # ordered (lat, lon) path points
    distance_km: float
    duration_min: float
    destination_name: str
    google_maps_url: str
    osm_url: str
    escape_direction_text: str
    is_fallback: bool
    geojson: str = field(repr=False)


def _angular_diff(a: float, b: float) -> float:
    d = abs(a - b) % 360.0
    return d if d <= 180.0 else 360.0 - d


def _is_hub_unsafe(hazard: HazardZone, lat: float, lon: float) -> bool:
    """
    True if a candidate hub sits inside the hazard polygon, or far enough
    into the downwind cone's angular sector that drifting smoke is likely to
    reach it before the modeled plume length does.
    """
    point = Point(lon, lat)
    if hazard.polygon.intersects(point):
        return True

    dist_km = hazard_engine.distance_km(hazard.fire_lat, hazard.fire_lon, lat, lon)
    bearing_from_fire = hazard_engine.bearing_deg(hazard.fire_lat, hazard.fire_lon, lat, lon)
    angular_diff = _angular_diff(bearing_from_fire, hazard.downwind_bearing_deg)
    extended_range_km = hazard.plume_length_km * config.DOWNWIND_HUB_EXCLUSION_FACTOR

    return angular_diff <= config.PLUME_HALF_ANGLE_DEG and dist_km <= extended_range_km


def _rank_safe_destinations(
    user_lat: float, user_lon: float, hazard: HazardZone, top_n: int = config.MAX_OSRM_CANDIDATES
) -> list[dict]:
    """
    Score every wilaya-capital hub (all 58) by distance + alignment with the
    upwind escape bearing, after excluding any hub inside or downwind of the
    hazard. Returns the top_n best candidates to actually query against OSRM.
    """
    scored = []
    for point in config.SAFE_ASSEMBLY_POINTS:
        if _is_hub_unsafe(hazard, point["lat"], point["lon"]):
            continue  # never send anyone toward a hub inside or downwind of the danger zone
        dist_km = hazard_engine.distance_km(user_lat, user_lon, point["lat"], point["lon"])
        bearing = hazard_engine.bearing_deg(user_lat, user_lon, point["lat"], point["lon"])
        alignment_penalty = _angular_diff(bearing, hazard.escape_bearing_deg) / 180.0  # 0..1
        score = dist_km * (1.0 + alignment_penalty)
        scored.append({**point, "distance_km": dist_km, "score": score})
    scored.sort(key=lambda p: p["score"])
    return scored[:top_n]


def _detour_waypoint(user_lat: float, user_lon: float, dest_lat: float, dest_lon: float, hazard: HazardZone) -> tuple[float, float]:
    """Pick a lateral waypoint that steers an OSRM route around the hazard polygon."""
    az12 = hazard_engine.bearing_deg(user_lat, user_lon, dest_lat, dest_lon)
    mid_lat, mid_lon = hazard_engine.midpoint(user_lat, user_lon, dest_lat, dest_lon)
    offset_km = hazard.plume_length_km + config.INNER_SAFETY_BUFFER_KM + 1.0

    best = None
    for perp in (az12 + 90.0, az12 - 90.0):
        wp_lat, wp_lon = hazard_engine.project_point(mid_lat, mid_lon, perp, offset_km)
        wp_point = Point(wp_lon, wp_lat)
        dist_from_fire = wp_point.distance(Point(hazard.fire_lon, hazard.fire_lat))
        outside = not hazard.polygon.contains(wp_point)
        candidate = (outside, dist_from_fire, (wp_lat, wp_lon))
        if best is None or candidate > best:
            best = candidate
    return best[2]


async def _osrm_request(waypoints: list[tuple[float, float]]) -> dict | None:
    """
    waypoints: ordered list of (lat, lon). Returns parsed OSRM JSON or None.

    Retries transient failures (timeouts, connection errors, 5xx) with
    exponential backoff up to config.OSRM_MAX_RETRIES attempts. The final
    failure is re-raised as httpx.HTTPError for the caller to catch and move
    on to the next candidate / fallback — this function never hangs
    indefinitely or crashes the bot.
    """
    coord_str = ";".join(f"{lon:.6f},{lat:.6f}" for lat, lon in waypoints)
    url = f"{config.OSRM_BASE_URL}/{coord_str}"
    params = {"overview": "full", "geometries": "geojson", "alternatives": "true", "steps": "false"}

    last_exc: httpx.HTTPError | None = None
    for attempt in range(config.OSRM_MAX_RETRIES):
        try:
            async with httpx.AsyncClient(timeout=config.OSRM_TIMEOUT_SECONDS) as client:
                resp = await client.get(url, params=params)
                resp.raise_for_status()
                data = resp.json()
            if data.get("code") != "Ok" or not data.get("routes"):
                return None
            return data
        except httpx.HTTPError as exc:
            last_exc = exc
            if attempt < config.OSRM_MAX_RETRIES - 1:
                backoff = config.OSRM_BACKOFF_BASE_SECONDS * (2 ** attempt)
                logger.warning(
                    "OSRM attempt %d/%d failed (%s) — retrying in %.1fs",
                    attempt + 1, config.OSRM_MAX_RETRIES, exc, backoff,
                )
                await asyncio.sleep(backoff)

    raise last_exc


def _route_to_safe_route(
    route: dict,
    hazard: HazardZone,
    user_lat: float,
    user_lon: float,
    destination: dict,
) -> SafeRoute:
    line_coords = route["geometry"]["coordinates"]  # [lon, lat] pairs
    latlon_coords = [(lat, lon) for lon, lat in line_coords]
    geojson_str = json.dumps({"type": "Feature", "geometry": route["geometry"], "properties": {}})
    return SafeRoute(
        coordinates=latlon_coords,
        distance_km=round(route["distance"] / 1000.0, 2),
        duration_min=round(route["duration"] / 60.0, 1),
        destination_name=destination["name"],
        google_maps_url=build_google_maps_url(user_lat, user_lon, destination["lat"], destination["lon"]),
        osm_url=build_osm_url(user_lat, user_lon, destination["lat"], destination["lon"]),
        escape_direction_text=hazard_engine.compass_direction_ar(hazard.escape_bearing_deg),
        is_fallback=False,
        geojson=geojson_str,
    )


def build_google_maps_url(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    return (
        "https://www.google.com/maps/dir/?api=1"
        f"&origin={lat1:.6f},{lon1:.6f}&destination={lat2:.6f},{lon2:.6f}&travelmode=driving"
    )


def build_osm_url(lat1: float, lon1: float, lat2: float, lon2: float) -> str:
    return (
        "https://www.openstreetmap.org/directions?engine=fossgis_osrm_car"
        f"&route={lat1:.6f},{lon1:.6f};{lat2:.6f},{lon2:.6f}"
    )


def _fallback_vector_route(user_lat: float, user_lon: float, hazard: HazardZone) -> SafeRoute:
    """Pure vector escape used when OSRM is unreachable: a compass heading, no road data."""
    escape_lat, escape_lon = hazard_engine.project_point(
        user_lat, user_lon, hazard.escape_bearing_deg, config.ESCAPE_FALLBACK_DISTANCE_KM
    )
    direction_text = hazard_engine.compass_direction_ar(hazard.escape_bearing_deg)
    line = LineString([(user_lon, user_lat), (escape_lon, escape_lat)])
    geojson_str = json.dumps(mapping(line))

    return SafeRoute(
        coordinates=[(user_lat, user_lon), (escape_lat, escape_lon)],
        distance_km=config.ESCAPE_FALLBACK_DISTANCE_KM,
        duration_min=round(config.ESCAPE_FALLBACK_DISTANCE_KM / 40.0 * 60.0, 1),  # assume ~40 km/h off-route
        destination_name=f"اتجاه الهروب: {direction_text}",
        google_maps_url=build_google_maps_url(user_lat, user_lon, escape_lat, escape_lon),
        osm_url=build_osm_url(user_lat, user_lon, escape_lat, escape_lon),
        escape_direction_text=direction_text,
        is_fallback=True,
        geojson=geojson_str,
    )


async def get_safe_route(user_lat: float, user_lon: float, hazard: HazardZone) -> SafeRoute:
    """
    Compute the best available evacuation route for a citizen given the
    active hazard polygon. Always returns a SafeRoute — worst case is the
    pure-vector fallback, never an exception bubbled up to the bot handler.

    Bounded by EVACUATION_ROUTE_DEADLINE_SECONDS: if OSRM retries/candidates
    are taking too long, we cut our losses and hand back the vector fallback
    rather than leaving a citizen mid-panic staring at a "typing..." bubble.
    """
    try:
        return await asyncio.wait_for(
            _search_safe_route(user_lat, user_lon, hazard),
            timeout=config.EVACUATION_ROUTE_DEADLINE_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Route search exceeded %.0fs deadline — using vector fallback",
            config.EVACUATION_ROUTE_DEADLINE_SECONDS,
        )
        return _fallback_vector_route(user_lat, user_lon, hazard)


async def _search_safe_route(user_lat: float, user_lon: float, hazard: HazardZone) -> SafeRoute:
    candidates = _rank_safe_destinations(user_lat, user_lon, hazard)
    if not candidates:
        logger.warning("No safe assembly point found outside hazard zone — using vector fallback")
        return _fallback_vector_route(user_lat, user_lon, hazard)

    osrm_reachable = False
    best_intersecting: SafeRoute | None = None

    for destination in candidates:
        try:
            data = await _osrm_request([(user_lat, user_lon), (destination["lat"], destination["lon"])])
            osrm_reachable = True
        except httpx.HTTPError as exc:
            logger.warning("OSRM request failed: %s", exc)
            continue

        if data is None:
            continue

        for route in data["routes"]:
            line = LineString(route["geometry"]["coordinates"])
            if not line.intersects(hazard.polygon):
                return _route_to_safe_route(route, hazard, user_lat, user_lon, destination)
            if best_intersecting is None:
                best_intersecting = _route_to_safe_route(route, hazard, user_lat, user_lon, destination)

        # Every direct alternative crossed the hazard — try a lateral detour waypoint.
        try:
            wp_lat, wp_lon = _detour_waypoint(user_lat, user_lon, destination["lat"], destination["lon"], hazard)
            detour_data = await _osrm_request(
                [(user_lat, user_lon), (wp_lat, wp_lon), (destination["lat"], destination["lon"])]
            )
        except httpx.HTTPError as exc:
            logger.warning("OSRM detour request failed: %s", exc)
            continue

        if detour_data is None:
            continue

        for route in detour_data["routes"]:
            line = LineString(route["geometry"]["coordinates"])
            if not line.intersects(hazard.polygon):
                return _route_to_safe_route(route, hazard, user_lat, user_lon, destination)

    if osrm_reachable and best_intersecting is not None:
        # OSRM works but every candidate still grazes the hazard polygon —
        # better to hand the citizen the least-bad road route than nothing.
        logger.warning("All OSRM routes intersect hazard polygon; returning least-bad route")
        return best_intersecting

    logger.warning("OSRM unreachable for all candidates — using vector fallback")
    return _fallback_vector_route(user_lat, user_lon, hazard)
