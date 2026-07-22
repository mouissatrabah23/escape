"""
Smoke Hazard Polygon Engine.

Builds a geodesically-accurate "danger zone" around an active fire: an inner
safety-buffer circle around the fire core, unioned with an asymmetric
downwind smoke-plume cone whose length scales with wind speed.

All geometry is produced in WGS84 (lon, lat) — the convention Shapely and
GeoJSON both expect — using `pyproj.Geod` forward-geodesic solving so that
distances stay correct in kilometres regardless of latitude.

Wind direction convention (matches Open-Meteo's `wind_direction_10m`):
the angle is METEOROLOGICAL, i.e. the direction the wind is blowing *FROM*.
A wind_deg of 0 therefore means a northerly wind blowing FROM the north
TOWARD the south, so smoke drifts in the (wind_deg + 180) % 360 direction.
"""
from __future__ import annotations

from dataclasses import dataclass

from pyproj import Geod
from shapely.geometry import Polygon
from shapely.ops import unary_union

import config

_GEOD = Geod(ellps="WGS84")

_COMPASS_AR = [
    (0.0, "شمال"),
    (45.0, "شمال شرقي"),
    (90.0, "شرق"),
    (135.0, "جنوب شرقي"),
    (180.0, "جنوب"),
    (225.0, "جنوب غربي"),
    (270.0, "غرب"),
    (315.0, "شمال غربي"),
]


@dataclass(frozen=True)
class HazardZone:
    polygon: Polygon
    fire_lat: float
    fire_lon: float
    downwind_bearing_deg: float   # direction smoke/fire is travelling toward
    escape_bearing_deg: float     # recommended flee direction (upwind)
    plume_length_km: float


def compass_direction_ar(bearing_deg: float) -> str:
    """Nearest 8-point compass label, in Arabic, for a bearing in degrees."""
    bearing_deg %= 360.0
    best = min(_COMPASS_AR, key=lambda pair: min(abs(bearing_deg - pair[0]), 360 - abs(bearing_deg - pair[0])))
    return best[1]


def _geodesic_circle(lat: float, lon: float, radius_km: float, num_points: int = 36) -> Polygon:
    """Build a geodesically-correct circle polygon around (lat, lon)."""
    points = []
    step = 360.0 / num_points
    for i in range(num_points):
        azimuth = i * step
        lon2, lat2, _ = _GEOD.fwd(lon, lat, azimuth, radius_km * 1000.0)
        points.append((lon2, lat2))
    return Polygon(points)


def _geodesic_cone(
    lat: float,
    lon: float,
    center_bearing_deg: float,
    half_angle_deg: float,
    length_km: float,
    num_arc_points: int = 24,
) -> Polygon:
    """Build a pie-slice (cone) polygon with its apex at (lat, lon)."""
    start_bearing = center_bearing_deg - half_angle_deg
    end_bearing = center_bearing_deg + half_angle_deg
    arc_points = []
    for i in range(num_arc_points + 1):
        azimuth = start_bearing + (end_bearing - start_bearing) * (i / num_arc_points)
        lon2, lat2, _ = _GEOD.fwd(lon, lat, azimuth % 360.0, length_km * 1000.0)
        arc_points.append((lon2, lat2))
    return Polygon([(lon, lat), *arc_points, (lon, lat)])


def compute_plume_length_km(wind_speed_kmh: float) -> float:
    return max(config.PLUME_MIN_LENGTH_KM, wind_speed_kmh * config.PLUME_WIND_FACTOR)


def build_hazard_zone(
    fire_lat: float,
    fire_lon: float,
    wind_deg: float,
    wind_speed_kmh: float,
) -> HazardZone:
    """
    Construct the full smoke/fire hazard polygon for a single incident.

    Args:
        fire_lat, fire_lon: fire origin coordinates.
        wind_deg: meteorological wind direction (direction wind blows FROM), degrees.
        wind_speed_kmh: wind speed in km/h.

    Returns:
        HazardZone with the unioned Shapely polygon plus the bearings needed
        to drive routing/escape guidance.
    """
    downwind_bearing = (wind_deg + 180.0) % 360.0
    escape_bearing = wind_deg % 360.0  # opposite of downwind == upwind == origin of wind

    inner_buffer = _geodesic_circle(fire_lat, fire_lon, config.INNER_SAFETY_BUFFER_KM)

    plume_length_km = compute_plume_length_km(wind_speed_kmh)
    plume_cone = _geodesic_cone(
        fire_lat,
        fire_lon,
        center_bearing_deg=downwind_bearing,
        half_angle_deg=config.PLUME_HALF_ANGLE_DEG,
        length_km=plume_length_km,
    )

    hazard_polygon = unary_union([inner_buffer, plume_cone])
    if hazard_polygon.geom_type != "Polygon":
        # unary_union can yield a MultiPolygon in edge cases; take the convex
        # hull so downstream intersection/routing logic always sees one ring.
        hazard_polygon = hazard_polygon.convex_hull

    return HazardZone(
        polygon=hazard_polygon,
        fire_lat=fire_lat,
        fire_lon=fire_lon,
        downwind_bearing_deg=downwind_bearing,
        escape_bearing_deg=escape_bearing,
        plume_length_km=plume_length_km,
    )


def project_point(lat: float, lon: float, bearing_deg: float, distance_km: float) -> tuple[float, float]:
    """Geodesic forward projection. Returns (lat, lon) of the destination point."""
    lon2, lat2, _ = _GEOD.fwd(lon, lat, bearing_deg % 360.0, distance_km * 1000.0)
    return lat2, lon2


def distance_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    _, _, dist_m = _GEOD.inv(lon1, lat1, lon2, lat2)
    return dist_m / 1000.0


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Forward geodesic azimuth from point 1 to point 2, in degrees [0, 360)."""
    az12, _, _ = _GEOD.inv(lon1, lat1, lon2, lat2)
    return az12 % 360.0


def midpoint(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """Geodesic midpoint between two points. Returns (lat, lon)."""
    az12, _, dist_m = _GEOD.inv(lon1, lat1, lon2, lat2)
    lon_m, lat_m, _ = _GEOD.fwd(lon1, lat1, az12, dist_m / 2.0)
    return lat_m, lon_m
