"""
Thin async client around the Open-Meteo forecast API for live wind data.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

import config

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WindReading:
    speed_kmh: float
    direction_deg: float


# Sane fallback used only if Open-Meteo is unreachable — keeps the hazard
# engine from crashing when the citizen's safety cannot wait on a retry.
_DEFAULT_WIND = WindReading(speed_kmh=15.0, direction_deg=0.0)


async def get_current_wind(lat: float, lon: float) -> WindReading:
    """Fetch current wind speed (km/h) and direction (deg) for a coordinate."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "wind_speed_10m,wind_direction_10m",
        "wind_speed_unit": "kmh",
        "timezone": "auto",
    }
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(config.OPEN_METEO_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
        current = data["current"]
        return WindReading(
            speed_kmh=float(current["wind_speed_10m"]),
            direction_deg=float(current["wind_direction_10m"]),
        )
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        logger.warning("Open-Meteo wind fetch failed for (%s, %s): %s — using fallback wind", lat, lon, exc)
        return _DEFAULT_WIND
