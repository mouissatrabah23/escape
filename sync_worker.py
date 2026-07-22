"""
Background worker that polls NASA FIRMS (VIIRS 375m) for new active fire
hotspots over Algeria, registers verified ones as Incidents, and proactively
alerts nearby registered users.
"""
from __future__ import annotations

import csv
import io
import logging

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

import bot as bot_module
import config
import hazard_engine
from models import FireSource, Incident, IncidentStatus, User, async_session

logger = logging.getLogger(__name__)


def _build_firms_url() -> str:
    bbox = config.ALGERIA_BBOX
    area = f"{bbox['xmin']},{bbox['ymin']},{bbox['xmax']},{bbox['ymax']}"
    return f"{config.FIRMS_BASE_URL}/{config.NASA_FIRMS_KEY}/{config.FIRMS_SOURCE}/{area}/{config.FIRMS_DAY_RANGE}"


async def fetch_firms_hotspots() -> list[dict]:
    """Download and parse the latest VIIRS hotspot CSV for the Algeria bbox."""
    if not config.NASA_FIRMS_KEY:
        logger.warning("NASA_FIRMS_KEY is not configured — skipping FIRMS sync")
        return []

    url = _build_firms_url()
    try:
        async with httpx.AsyncClient(timeout=config.HTTP_TIMEOUT_SECONDS) as client:
            resp = await client.get(url)
            resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("NASA FIRMS request failed: %s", exc)
        return []

    text = resp.text.strip()
    if not text or text.lower().startswith("invalid"):
        logger.warning("NASA FIRMS returned an empty/invalid payload: %.100s", text)
        return []

    reader = csv.DictReader(io.StringIO(text))
    hotspots = []
    for row in reader:
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
        except (KeyError, ValueError):
            continue

        confidence_raw = str(row.get("confidence", "")).strip().lower()
        confidence_score = config.FIRMS_CONFIDENCE_MAP.get(confidence_raw)
        if confidence_score is None:
            # Some FIRMS products report numeric 0-100 confidence instead of l/n/h.
            try:
                confidence_score = float(confidence_raw) / 100.0
            except ValueError:
                confidence_score = 0.5

        if confidence_score < config.FIRMS_MIN_CONFIDENCE:
            continue

        hotspots.append({"lat": lat, "lon": lon, "confidence": confidence_score})

    return hotspots


async def _register_new_incidents(hotspots: list[dict]) -> list[Incident]:
    """Insert hotspots that aren't already covered by an active incident nearby."""
    new_incidents: list[Incident] = []
    async with async_session() as session:
        result = await session.execute(select(Incident).where(Incident.status == IncidentStatus.ACTIVE))
        active_incidents = result.scalars().all()

        for spot in hotspots:
            already_known = any(
                hazard_engine.distance_km(spot["lat"], spot["lon"], inc.latitude, inc.longitude)
                <= config.INCIDENT_DEDUP_RADIUS_KM
                for inc in active_incidents
            )
            if already_known:
                continue

            incident = Incident(
                latitude=spot["lat"],
                longitude=spot["lon"],
                confidence_score=spot["confidence"],
                fire_source=FireSource.NASA_FIRMS,
                status=IncidentStatus.ACTIVE,
            )
            session.add(incident)
            active_incidents.append(incident)  # prevent duplicate inserts within the same batch
            new_incidents.append(incident)

        if new_incidents:
            await session.commit()
            for incident in new_incidents:
                await session.refresh(incident)

    return new_incidents


async def _alert_nearby_users(bot, incident: Incident) -> None:
    async with async_session() as session:
        result = await session.execute(
            select(User).where(User.latitude.is_not(None), User.longitude.is_not(None))
        )
        users = result.scalars().all()

    nearby_users = [
        u for u in users
        if hazard_engine.distance_km(u.latitude, u.longitude, incident.latitude, incident.longitude)
        <= config.ALERT_RADIUS_KM
    ]

    for user in nearby_users:
        await bot_module.send_proactive_alert(bot, user, incident)

    if nearby_users:
        logger.info(
            "Alerted %d user(s) within %.0f km of incident #%s",
            len(nearby_users), config.ALERT_RADIUS_KM, incident.incident_id,
        )


async def sync_firms_hotspots(bot) -> None:
    """One full FIRMS sync pass: fetch, dedupe, register, alert."""
    logger.info("Starting NASA FIRMS sync pass")
    hotspots = await fetch_firms_hotspots()
    if not hotspots:
        logger.info("No qualifying hotspots returned this cycle")
        return

    new_incidents = await _register_new_incidents(hotspots)
    logger.info("Registered %d new incident(s) from %d hotspot(s)", len(new_incidents), len(hotspots))

    for incident in new_incidents:
        await _alert_nearby_users(bot, incident)


def start_scheduler(bot) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    scheduler.add_job(
        sync_firms_hotspots,
        trigger="interval",
        minutes=config.FIRMS_SYNC_INTERVAL_MINUTES,
        args=[bot],
        id="firms_sync",
        max_instances=1,
        coalesce=True,
    )
    scheduler.start()
    return scheduler
