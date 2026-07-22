"""
Async wrapper around OpenStreetMap Nominatim reverse geocoding.

Resolves a citizen's raw GPS fix into an Arabic Wilaya / Baladiya name so the
system is never limited to the static wilaya-capital registry in config.py
for knowing *where a person actually is*.

geopy's geocoders are synchronous, so calls are pushed to a worker thread via
asyncio.to_thread and bounded with asyncio.wait_for. A RateLimiter enforces
Nominatim's usage-policy floor of one request per second. Every failure mode
(timeout, service error, malformed response, offline) degrades to a generic
placeholder instead of raising — reverse geocoding must never break the
emergency flow.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from geopy.exc import GeocoderServiceError, GeocoderTimedOut
from geopy.extra.rate_limiter import RateLimiter
from geopy.geocoders import Nominatim

import config

logger = logging.getLogger(__name__)

_geolocator = Nominatim(user_agent=config.NOMINATIM_USER_AGENT, timeout=config.GEOCODE_TIMEOUT_SECONDS)
_rate_limited_reverse = RateLimiter(
    _geolocator.reverse,
    min_delay_seconds=config.GEOCODE_MIN_DELAY_SECONDS,
    max_retries=1,
    swallow_exceptions=False,
)


@dataclass(frozen=True)
class PlaceInfo:
    wilaya: str
    baladiya: str
    resolved: bool  # False when this is the generic fallback, not a real lookup


_FALLBACK = PlaceInfo(wilaya="غير محدد", baladiya="غير محدد", resolved=False)


def _sync_reverse_lookup(lat: float, lon: float) -> PlaceInfo:
    location = _rate_limited_reverse((lat, lon), language="ar", zoom=10, exactly_one=True)
    if location is None:
        return _FALLBACK

    address = location.raw.get("address", {})
    if not address:
        return _FALLBACK

    wilaya = address.get("state") or address.get("region") or address.get("county") or "غير محدد"
    baladiya = (
        address.get("municipality")
        or address.get("city")
        or address.get("town")
        or address.get("village")
        or address.get("suburb")
        or "غير محدد"
    )
    return PlaceInfo(wilaya=wilaya, baladiya=baladiya, resolved=True)


async def reverse_geocode(lat: float, lon: float) -> PlaceInfo:
    """Resolve GPS coordinates to (wilaya, baladiya) in Arabic. Never raises."""
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_sync_reverse_lookup, lat, lon),
            timeout=config.GEOCODE_TIMEOUT_SECONDS + 2.0,
        )
    except (GeocoderServiceError, GeocoderTimedOut, asyncio.TimeoutError) as exc:
        logger.warning("Reverse geocoding failed for (%s, %s): %s — using fallback place info", lat, lon, exc)
        return _FALLBACK
    except Exception:
        # Reverse geocoding is a convenience, not a safety-critical path —
        # any unexpected failure must degrade gracefully, never break /evacuate.
        logger.exception("Unexpected reverse geocoding failure for (%s, %s)", lat, lon)
        return _FALLBACK
