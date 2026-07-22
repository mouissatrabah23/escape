"""
Background worker that polls NASA FIRMS (VIIRS 375m) for new active fire
hotspots over Algeria, registers verified ones as Incidents, and proactively
alerts nearby registered users.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import timedelta

import httpx
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import select

import bot as bot_module
import config
import hazard_engine
from models import FireSource, Incident, IncidentStatus, User, async_session, utcnow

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
    """
    Insert hotspots that aren't already tracked (ACTIVE or PENDING) nearby.
    A hotspot matching an existing tracked incident reconfirms it (refreshes
    updated_at, raises confidence if the new reading is stronger) instead of
    being silently dropped — reconfirmation is what keeps a genuinely
    still-burning fire from being auto-expired by the staleness check.

    New detections are two-tiered on arrival:
      - confidence >= FIRMS_AUTO_ACTIVATE_CONFIDENCE ("high"): ACTIVE
        immediately — citizen-facing, triggers proactive alerts.
      - otherwise ("nominal"): PENDING — stored and tracked, but invisible
        to citizens and silent until an admin confirms it via
        /confirm_incident. Nominal confidence is common for both real fires
        and persistent false positives (urban/industrial heat sources), and
        VIIRS confidence alone can't tell them apart.

    A PENDING incident reconfirmed on a later pass at high confidence is
    auto-promoted to ACTIVE right here — a nominal detection that later
    reads "high" is a real, worsening signal, not something that should sit
    waiting on an admin who might not be watching /pending_fires.

    Returns the incidents that ended up ACTIVE this pass — newly created
    ones and PENDING ones just auto-promoted — i.e. everything that needs
    a proactive alert sent out.
    """
    newly_active: list[Incident] = []
    newly_pending_count = 0
    async with async_session() as session:
        result = await session.execute(
            select(Incident).where(Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.PENDING]))
        )
        tracked_incidents = result.scalars().all()

        for spot in hotspots:
            match = next(
                (
                    inc for inc in tracked_incidents
                    if hazard_engine.distance_km(spot["lat"], spot["lon"], inc.latitude, inc.longitude)
                    <= config.INCIDENT_DEDUP_RADIUS_KM
                ),
                None,
            )
            if match is not None:
                match.updated_at = utcnow()
                match.confidence_score = max(match.confidence_score, spot["confidence"])
                if match.status == IncidentStatus.PENDING and match.confidence_score >= config.FIRMS_AUTO_ACTIVATE_CONFIDENCE:
                    match.status = IncidentStatus.ACTIVE
                    newly_active.append(match)
                    logger.info("Auto-promoted incident #%s PENDING -> ACTIVE on reconfirmed high confidence", match.incident_id)
                continue

            status = (
                IncidentStatus.ACTIVE
                if spot["confidence"] >= config.FIRMS_AUTO_ACTIVATE_CONFIDENCE
                else IncidentStatus.PENDING
            )
            incident = Incident(
                latitude=spot["lat"],
                longitude=spot["lon"],
                confidence_score=spot["confidence"],
                fire_source=FireSource.NASA_FIRMS,
                status=status,
            )
            session.add(incident)
            tracked_incidents.append(incident)  # prevent duplicate inserts within the same batch
            if status == IncidentStatus.ACTIVE:
                newly_active.append(incident)
            else:
                newly_pending_count += 1

        await session.commit()
        for incident in newly_active:
            await session.refresh(incident)

    if newly_pending_count:
        logger.info(
            "%d detection(s) held as PENDING (nominal confidence) awaiting admin confirmation",
            newly_pending_count,
        )
    return newly_active


async def _expire_stale_incidents() -> int:
    """
    Auto-resolve NASA_FIRMS-sourced ACTIVE/PENDING incidents that haven't
    been reconfirmed by a fresh hotspot detection within
    INCIDENT_STALENESS_HOURS. Citizen-reported incidents are left untouched —
    they don't depend on satellite revisit and stay under human/admin control.
    """
    # SQLite drops tzinfo on read-back (values are UTC, just unlabeled); an
    # aware cutoff bound into the WHERE clause would serialize with a
    # different ISO format and silently mis-compare against stored rows.
    cutoff = (utcnow() - timedelta(hours=config.INCIDENT_STALENESS_HOURS)).replace(tzinfo=None)
    async with async_session() as session:
        result = await session.execute(
            select(Incident).where(
                Incident.status.in_([IncidentStatus.ACTIVE, IncidentStatus.PENDING]),
                Incident.fire_source == FireSource.NASA_FIRMS,
                Incident.updated_at < cutoff,
            )
        )
        stale = result.scalars().all()
        for incident in stale:
            incident.status = IncidentStatus.RESOLVED
        if stale:
            await session.commit()
    return len(stale)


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
    """One full FIRMS sync pass: fetch, dedupe/reconfirm, expire stale, register, alert."""
    logger.info("Starting NASA FIRMS sync pass")
    hotspots = await fetch_firms_hotspots()

    new_incidents: list[Incident] = []
    if hotspots:
        new_incidents = await _register_new_incidents(hotspots)
        logger.info("Registered %d new incident(s) from %d hotspot(s)", len(new_incidents), len(hotspots))
    else:
        logger.info("No qualifying hotspots returned this cycle")

    expired_count = await _expire_stale_incidents()
    if expired_count:
        logger.info(
            "Auto-resolved %d incident(s) not reconfirmed within %.0fh",
            expired_count, config.INCIDENT_STALENESS_HOURS,
        )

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
