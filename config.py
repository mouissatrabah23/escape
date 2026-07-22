"""
Central configuration for YaqadhaDZ - Dynamic Evacuation Engine.
All tunable constants and environment-derived secrets live here.
"""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------- #
# Secrets / environment
# --------------------------------------------------------------------------- #
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "")
NASA_FIRMS_KEY: str = os.getenv("NASA_FIRMS_KEY", "")
DATABASE_URL: str = os.getenv("DATABASE_URL", f"sqlite+aiosqlite:///{BASE_DIR / 'yaqadha.db'}")

# Comma separated Telegram numeric IDs allowed to run admin-only commands
# (e.g. /simulate_fire) regardless of their DB role.
ADMIN_TELEGRAM_IDS: set[int] = {
    int(x) for x in os.getenv("ADMIN_TELEGRAM_IDS", "").split(",") if x.strip().isdigit()
}

# --------------------------------------------------------------------------- #
# NASA FIRMS (VIIRS 375m thermal anomalies)
# --------------------------------------------------------------------------- #
FIRMS_BASE_URL = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
FIRMS_SOURCE = "VIIRS_SNPP_NRT"           # 375m active fire product
FIRMS_DAY_RANGE = 1                        # most recent day only

# Algeria bounding box: xmin(lon), ymin(lat), xmax(lon), ymax(lat)
ALGERIA_BBOX = {
    "xmin": -8.6,
    "ymin": 18.9,
    "xmax": 11.9,
    "ymax": 37.1,
}

# VIIRS textual confidence -> numeric score used for filtering/storage
FIRMS_CONFIDENCE_MAP = {"l": 0.3, "n": 0.6, "h": 0.9}
FIRMS_MIN_CONFIDENCE = 0.6   # floor to even track a detection (discards "low"/noise)

# Detections at or above this confidence auto-activate (citizen-facing,
# triggers proactive alerts) immediately, matching NASA's own guidance that
# "high" confidence has a low false-alarm rate. Anything between
# FIRMS_MIN_CONFIDENCE and this threshold ("nominal") is common for real
# fires AND for persistent false positives (urban/industrial heat sources,
# gas flares) alike — VIIRS confidence alone can't tell them apart — so
# those land in PENDING for admin review via /confirm_incident instead of
# being shown to citizens automatically.
FIRMS_AUTO_ACTIVATE_CONFIDENCE = 0.9

# Distance (km) below which two FIRMS detections are considered the same
# ongoing incident rather than a brand-new one.
INCIDENT_DEDUP_RADIUS_KM = 2.0

# How often the background sync worker polls NASA FIRMS.
FIRMS_SYNC_INTERVAL_MINUTES = 15

# Radius around a freshly detected/updated incident within which registered
# users are proactively pushed an evacuation alert.
ALERT_RADIUS_KM = 10.0

# A NASA_FIRMS-sourced incident not re-confirmed by a fresh hotspot detection
# within this many hours is auto-resolved. A real, still-burning fire keeps
# generating new detections across satellite passes; a single stale reading
# with no follow-up is far more likely to have been a transient false
# positive (urban/industrial heat source, sensor noise) than an active fire.
# Citizen-reported incidents are exempt — they aren't tied to satellite revisit.
INCIDENT_STALENESS_HOURS = 6.0

# --------------------------------------------------------------------------- #
# Open-Meteo (weather / wind)
# --------------------------------------------------------------------------- #
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"

# --------------------------------------------------------------------------- #
# OSRM public routing server
# --------------------------------------------------------------------------- #
OSRM_BASE_URL = "http://router.project-osrm.org/route/v1/driving"
OSRM_TIMEOUT_SECONDS = 3.0        # hard per-request timeout, per production SLA
OSRM_MAX_RETRIES = 3              # attempts per request before giving up on that candidate
OSRM_BACKOFF_BASE_SECONDS = 0.5   # exponential backoff: 0.5s, 1s, 2s, ...
MAX_OSRM_CANDIDATES = 4           # safe-hub candidates actually queried against OSRM per request

# Hard ceiling on total time spent searching for a road route before we give
# up and hand the citizen the pure vector-escape fallback. Bounds worst-case
# latency for a life-safety chat interaction regardless of retry/candidate math.
EVACUATION_ROUTE_DEADLINE_SECONDS = 15.0

# --------------------------------------------------------------------------- #
# Reverse geocoding (OpenStreetMap Nominatim)
# --------------------------------------------------------------------------- #
NOMINATIM_USER_AGENT = "yaqadha-dz-evacuation-bot"
GEOCODE_TIMEOUT_SECONDS = 5.0
GEOCODE_MIN_DELAY_SECONDS = 1.0   # Nominatim usage policy: max 1 request/second

# --------------------------------------------------------------------------- #
# Hazard geometry
# --------------------------------------------------------------------------- #
INNER_SAFETY_BUFFER_KM = 1.5     # fire-core exclusion radius
PLUME_MIN_LENGTH_KM = 3.0        # minimum downwind plume length
PLUME_WIND_FACTOR = 0.25         # plume length = max(3.0, wind_speed_kmh * 0.25)
PLUME_HALF_ANGLE_DEG = 22.5      # cone half-angle -> ~45 deg total opening

# Safe hubs are also rejected if they sit within this multiple of the plume
# length along the downwind bearing, even if just outside the drawn polygon —
# smoke drift routinely outruns the modeled cone edge.
DOWNWIND_HUB_EXCLUSION_FACTOR = 1.5

# --------------------------------------------------------------------------- #
# Evacuation logic
# --------------------------------------------------------------------------- #
FIRE_SEARCH_RADIUS_KM = 25.0     # how far we look for active fires around a citizen
ESCAPE_FALLBACK_DISTANCE_KM = 10.0  # length of the pure-vector escape arrow when OSRM fails

# --------------------------------------------------------------------------- #
# Emergency contacts (Algeria)
# --------------------------------------------------------------------------- #
EMERGENCY_CONTACTS = {
    "الحماية المدنية": "1021",
    "سامو (الإسعاف)": "14",
    "الدرك الوطني": "1055",
}

# --------------------------------------------------------------------------- #
# Safe assembly points — all 58 Wilaya administrative capitals (official
# wilaya codes 1-58, including the 10 southern wilayas created in the 2021
# split). Used as safe-destination candidates for evacuation routing.
# Coordinates are best-effort city-center references — refine with
# authoritative GIS/cadastral data before relying on this list for real
# dispatch; they are not survey-grade.
# --------------------------------------------------------------------------- #
SAFE_ASSEMBLY_POINTS: list[dict] = [
    {"code": 1, "name": "أدرار", "lat": 27.8744, "lon": -0.2939},
    {"code": 2, "name": "الشلف", "lat": 36.1650, "lon": 1.3347},
    {"code": 3, "name": "الأغواط", "lat": 33.8000, "lon": 2.8646},
    {"code": 4, "name": "أم البواقي", "lat": 35.8773, "lon": 7.1135},
    {"code": 5, "name": "باتنة", "lat": 35.5559, "lon": 6.1741},
    {"code": 6, "name": "بجاية", "lat": 36.7509, "lon": 5.0567},
    {"code": 7, "name": "بسكرة", "lat": 34.8481, "lon": 5.7283},
    {"code": 8, "name": "بشار", "lat": 31.6167, "lon": -2.2167},
    {"code": 9, "name": "البليدة", "lat": 36.4700, "lon": 2.8300},
    {"code": 10, "name": "البويرة", "lat": 36.3737, "lon": 3.9020},
    {"code": 11, "name": "تمنراست", "lat": 22.7850, "lon": 5.5228},
    {"code": 12, "name": "تبسة", "lat": 35.4042, "lon": 8.1242},
    {"code": 13, "name": "تلمسان", "lat": 34.8780, "lon": -1.3150},
    {"code": 14, "name": "تيارت", "lat": 35.3700, "lon": 1.3167},
    {"code": 15, "name": "تيزي وزو", "lat": 36.7169, "lon": 4.0497},
    {"code": 16, "name": "الجزائر العاصمة", "lat": 36.7538, "lon": 3.0588},
    {"code": 17, "name": "الجلفة", "lat": 34.6667, "lon": 3.2500},
    {"code": 18, "name": "جيجل", "lat": 36.8206, "lon": 5.7712},
    {"code": 19, "name": "سطيف", "lat": 36.1898, "lon": 5.4108},
    {"code": 20, "name": "سعيدة", "lat": 34.8300, "lon": 0.1517},
    {"code": 21, "name": "سكيكدة", "lat": 36.8761, "lon": 6.9094},
    {"code": 22, "name": "سيدي بلعباس", "lat": 35.1878, "lon": -0.6306},
    {"code": 23, "name": "عنابة", "lat": 36.9000, "lon": 7.7667},
    {"code": 24, "name": "قالمة", "lat": 36.4611, "lon": 7.4258},
    {"code": 25, "name": "قسنطينة", "lat": 36.3650, "lon": 6.6147},
    {"code": 26, "name": "المدية", "lat": 36.2675, "lon": 2.7539},
    {"code": 27, "name": "مستغانم", "lat": 35.9333, "lon": 0.0889},
    {"code": 28, "name": "المسيلة", "lat": 35.7058, "lon": 4.5417},
    {"code": 29, "name": "معسكر", "lat": 35.3968, "lon": 0.1394},
    {"code": 30, "name": "ورقلة", "lat": 31.9500, "lon": 5.3167},
    {"code": 31, "name": "وهران", "lat": 35.6969, "lon": -0.6331},
    {"code": 32, "name": "البيض", "lat": 33.6828, "lon": 1.0206},
    {"code": 33, "name": "إليزي", "lat": 26.4833, "lon": 8.4667},
    {"code": 34, "name": "برج بوعريريج", "lat": 36.0730, "lon": 4.7608},
    {"code": 35, "name": "بومرداس", "lat": 36.7669, "lon": 3.4772},
    {"code": 36, "name": "الطارف", "lat": 36.7672, "lon": 8.3136},
    {"code": 37, "name": "تندوف", "lat": 27.6742, "lon": -8.1478},
    {"code": 38, "name": "تيسمسيلت", "lat": 35.6072, "lon": 1.8111},
    {"code": 39, "name": "الوادي", "lat": 33.3683, "lon": 6.8672},
    {"code": 40, "name": "خنشلة", "lat": 35.4358, "lon": 7.1431},
    {"code": 41, "name": "سوق أهراس", "lat": 36.2864, "lon": 7.9511},
    {"code": 42, "name": "تيبازة", "lat": 36.5891, "lon": 2.4472},
    {"code": 43, "name": "ميلة", "lat": 36.4503, "lon": 6.2642},
    {"code": 44, "name": "عين الدفلى", "lat": 36.2642, "lon": 1.9672},
    {"code": 45, "name": "النعامة", "lat": 33.2667, "lon": -0.3167},
    {"code": 46, "name": "عين تموشنت", "lat": 35.2972, "lon": -1.1417},
    {"code": 47, "name": "غرداية", "lat": 32.4839, "lon": 3.6738},
    {"code": 48, "name": "غليزان", "lat": 35.7373, "lon": 0.5558},
    {"code": 49, "name": "تيميمون", "lat": 29.2639, "lon": 0.2408},
    {"code": 50, "name": "برج باجي مختار", "lat": 21.3315, "lon": 0.9550},
    {"code": 51, "name": "أولاد جلال", "lat": 34.4172, "lon": 5.0692},
    {"code": 52, "name": "بني عباس", "lat": 30.1306, "lon": -2.1633},
    {"code": 53, "name": "عين صالح", "lat": 27.1941, "lon": 2.4784},
    {"code": 54, "name": "عين قزام", "lat": 19.5675, "lon": 5.7719},
    {"code": 55, "name": "تقرت", "lat": 33.1064, "lon": 6.0619},
    {"code": 56, "name": "جانت", "lat": 24.5539, "lon": 9.4844},
    {"code": 57, "name": "المغير", "lat": 33.9500, "lon": 5.9167},
    {"code": 58, "name": "المنيعة", "lat": 30.5833, "lon": 2.8833},
]

# --------------------------------------------------------------------------- #
# Misc
# --------------------------------------------------------------------------- #
HTTP_TIMEOUT_SECONDS = 10.0
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
