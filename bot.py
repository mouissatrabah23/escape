"""
Telegram bot interface for YaqadhaDZ - Dynamic Evacuation Engine.

All user-facing text is Arabic, written in a clear, authoritative tone
appropriate for emergency communication.

All messages use Telegram's HTML parse mode (see main.py), not legacy
Markdown: legacy Markdown's entity offsets can mismatch and reject the
whole message when Arabic text is mixed with non-BMP emoji, which is
exactly this bot's content — a dropped alert during a fire is not
acceptable. HTML only requires escaping &, <, > (see html.escape() below
for any interpolated external text, e.g. geocoded place names).
"""
from __future__ import annotations

import html
import logging
from datetime import timedelta

from aiogram import Dispatcher, F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from sqlalchemy import select

import config
import geocoding_client
import hazard_engine
import routing_engine
import weather_client
from models import EvacuationLog, FireSource, Incident, IncidentStatus, User, UserRole, async_session, utcnow

logger = logging.getLogger(__name__)

router = Router(name="yaqadha")

EVACUATE_TRIGGER_TEXT = "🚨طلب مسار إخلاء آمن"
SHARE_LOCATION_TEXT = "📍 مشاركة الموقع الحالي"

DISCLAIMER_TEXT = (
    "تنبيـه مهم: هذا النظام أداة مساعدة رقمية استرشادية تعتمد على بيانات الأقمار الصناعية، "
    "ولا يحل محل توجيهات سلك الحماية المدنية أو أرقام الطوارئ (1021 / 14). "
    "إخلال المسار يتم بناءً على آخر بؤرة حرارية مرصودة."
)

# --------------------------------------------------------------------------- #
# Keyboards
# --------------------------------------------------------------------------- #

def main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=SHARE_LOCATION_TEXT, request_location=True)],
            [KeyboardButton(text=EVACUATE_TRIGGER_TEXT)],
        ],
        resize_keyboard=True,
        input_field_placeholder="اختر إجراء...",
    )


def navigation_inline_keyboard(google_url: str, osm_url: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗺️ فتح المسار الآمن في خرائط Google", url=google_url)],
            [InlineKeyboardButton(text="🌍 فتح المسار في OpenStreetMap", url=osm_url)],
        ]
    )


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _is_within_algeria(lat: float, lon: float) -> bool:
    bbox = config.ALGERIA_BBOX
    return bbox["ymin"] <= lat <= bbox["ymax"] and bbox["xmin"] <= lon <= bbox["xmax"]


async def _get_or_create_user(telegram_id: int, phone_number: str | None = None) -> User:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is None:
            role = UserRole.ADMIN if telegram_id in config.ADMIN_TELEGRAM_IDS else UserRole.CITIZEN
            user = User(telegram_id=telegram_id, phone_number=phone_number, role=role)
            session.add(user)
            await session.commit()
            await session.refresh(user)
        return user


async def _update_user_location(
    telegram_id: int, lat: float, lon: float, wilaya: str | None = None, baladiya: str | None = None
) -> User:
    async with async_session() as session:
        result = await session.execute(select(User).where(User.telegram_id == telegram_id))
        user = result.scalar_one_or_none()
        if user is None:
            user = User(telegram_id=telegram_id)
            session.add(user)
        user.latitude = lat
        user.longitude = lon
        user.last_updated = utcnow()
        if wilaya is not None:
            user.wilaya = wilaya
        if baladiya is not None:
            user.baladiya = baladiya
        await session.commit()
        await session.refresh(user)
        return user


async def _find_nearby_active_incident(lat: float, lon: float, radius_km: float) -> Incident | None:
    """
    Return the closest active incident within radius_km, or None.

    Defense in depth: a NASA_FIRMS-sourced incident not reconfirmed within
    INCIDENT_STALENESS_HOURS is ignored here even if the background sync
    worker hasn't gotten around to formally resolving it yet — a citizen
    must never be told to evacuate because of a stale, un-reconfirmed
    satellite reading.
    """
    # SQLite drops tzinfo on read-back (values are UTC, just unlabeled), so the
    # cutoff must be naive too or this comparison raises/mis-sorts silently.
    staleness_cutoff = (utcnow() - timedelta(hours=config.INCIDENT_STALENESS_HOURS)).replace(tzinfo=None)
    async with async_session() as session:
        result = await session.execute(select(Incident).where(Incident.status == IncidentStatus.ACTIVE))
        incidents = result.scalars().all()

    nearest: Incident | None = None
    nearest_dist = float("inf")
    for incident in incidents:
        if incident.fire_source == FireSource.NASA_FIRMS and incident.updated_at < staleness_cutoff:
            continue
        dist = hazard_engine.distance_km(lat, lon, incident.latitude, incident.longitude)
        if dist <= radius_km and dist < nearest_dist:
            nearest = incident
            nearest_dist = dist
    return nearest


async def _log_evacuation(user: User, incident: Incident | None, route: routing_engine.SafeRoute) -> None:
    async with async_session() as session:
        log = EvacuationLog(
            user_id=user.id,
            incident_id=incident.incident_id if incident else None,
            safe_route_geojson=route.geojson,
        )
        session.add(log)
        await session.commit()


def _format_evacuation_message(route: routing_engine.SafeRoute, incident: Incident) -> str:
    # Panic-readable layout: the single most important instruction (direction
    # + distance) leads the message on its own line, before any context or
    # explanation — a citizen scanning for 2 seconds must get the action.
    if route.is_fallback:
        return (
            f"🚨 <b>اتجه فوراً نحو: {route.escape_direction_text}</b>\n"
            f"📏 <b>استمر {route.distance_km:.0f} كم على الأقل بهذا الاتجاه</b>\n\n"
            "⚠️ تعذر الاتصال بخدمة المسارات — لا يوجد طريق محدد، اعتمد على هذا الاتجاه فقط.\n\n"
            "🔥 حريق نشط بالقرب منك:\n"
            "- ابتعد عن اتجاه الريح والدخان.\n"
            "- تجنب الغطاء النباتي الجاف والوديان الضيقة.\n"
            "- إن وجدت طريقاً رئيسياً بهذا الاتجاه، اسلكه فوراً."
        )

    return (
        f"🚨 <b>توجه إلى: {route.destination_name}</b>\n"
        f"📏 {route.distance_km:.0f} كم — ⏱️ {route.duration_min:.0f} دقيقة — 🧭 {route.escape_direction_text}\n\n"
        "🔥 حريق نشط بالقرب منك. غادر الآن:\n"
        "- لا تتأخر، اترك أغراضك غير الضرورية.\n"
        "- أغلق النوافذ والأبواب إن أمكن دون تأخير.\n"
        "- لا تسلك طرقاً باتجاه الدخان أو الريح.\n"
        "- سيراً على الأقدام؟ ابتعد عن الغطاء النباتي الجاف."
    )


def _format_emergency_contacts() -> str:
    lines = ["\n📞 <b>أرقام الطوارئ:</b>"]
    for name, number in config.EMERGENCY_CONTACTS.items():
        lines.append(f"- {name}: <code>{number}</code>")
    return "\n".join(lines)


def _format_disclaimer() -> str:
    return f"\n\nℹ️ <i>{DISCLAIMER_TEXT}</i>"


async def build_evacuation_payload(user: User, incident: Incident) -> tuple[str, InlineKeyboardMarkup]:
    """Compute the route + format the alert for a user/incident pair. Logs the evacuation."""
    wind = await weather_client.get_current_wind(incident.latitude, incident.longitude)
    wind_speed = incident.wind_speed_kmh if incident.wind_speed_kmh is not None else wind.speed_kmh
    wind_deg = incident.wind_deg if incident.wind_deg is not None else wind.direction_deg

    hazard = hazard_engine.build_hazard_zone(
        fire_lat=incident.latitude,
        fire_lon=incident.longitude,
        wind_deg=wind_deg,
        wind_speed_kmh=wind_speed,
    )

    route = await routing_engine.get_safe_route(user.latitude, user.longitude, hazard)
    await _log_evacuation(user, incident, route)

    text = _format_evacuation_message(route, incident) + _format_emergency_contacts() + _format_disclaimer()
    return text, navigation_inline_keyboard(route.google_maps_url, route.osm_url)


async def _run_evacuation_flow(message: Message, user: User, incident: Incident | None) -> None:
    if incident is None:
        await message.answer(
            "✅ <b>لا يوجد حريق نشط بالقرب من موقعك حالياً.</b>\n\n"
            "موقعك الحالي آمن ضمن نطاق 25 كم. تابع التعليمات الوقائية التالية:\n"
            "- تجنب إشعال النار في الغابات أو بالقرب منها.\n"
            "- أبلغ عن أي دخان أو حريق فور ملاحظته عبر الرقم 1021.\n"
            "- تابع تحديثات هذا البوت بشكل دوري خلال موسم الحرائق."
            + _format_emergency_contacts()
            + _format_disclaimer(),
        )
        return

    text, keyboard = await build_evacuation_payload(user, incident)
    await message.answer(text, reply_markup=keyboard)


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #

@router.message(CommandStart())
async def handle_start(message: Message) -> None:
    await _get_or_create_user(message.from_user.id)
    await message.answer(
        "🇩🇿 <b>مرحباً بك في يقظة - محرك الإخلاء الديناميكي</b>\n\n"
        "هذا البوت يوفر لك مساراً آمناً للإخلاء في حال اندلاع حرائق غابات بالقرب من موقعك، "
        "بالاعتماد على بيانات الأقمار الصناعية واتجاه الرياح الحية.\n\n"
        "للبدء، شارك موقعك الحالي باستخدام الزر أدناه، ثم استخدم زر "
        f'"{EVACUATE_TRIGGER_TEXT}" في أي وقت تشعر فيه بالخطر.'
        + _format_disclaimer(),
        reply_markup=main_keyboard(),
    )


@router.message(F.location)
async def handle_location(message: Message) -> None:
    loc = message.location

    if not _is_within_algeria(loc.latitude, loc.longitude):
        await message.answer(
            "⚠️ <b>الموقع المستلم يقع خارج حدود الجزائر.</b>\n"
            "تأكد من تفعيل GPS بشكل صحيح ثم أعد مشاركة موقعك الحالي.",
            reply_markup=main_keyboard(),
        )
        return

    place = await geocoding_client.reverse_geocode(loc.latitude, loc.longitude)
    user = await _update_user_location(
        message.from_user.id, loc.latitude, loc.longitude, place.wilaya, place.baladiya
    )

    if place.resolved:
        # Nominatim-sourced text — escape before it lands inside an HTML-parsed message.
        location_line = f"📍 الولاية: {html.escape(user.wilaya)} — البلدية: {html.escape(user.baladiya)}\n"
    else:
        location_line = ""

    await message.answer(
        "✅ تم تسجيل موقعك بنجاح.\n"
        f"{location_line}"
        "سيُستخدم هذا الموقع لتوليد مسارات الإخلاء وتنبيهك فور اقتراب أي حريق.",
        reply_markup=main_keyboard(),
    )


@router.message(Command("evacuate"))
@router.message(F.text == EVACUATE_TRIGGER_TEXT)
async def handle_evacuate(message: Message) -> None:
    user = await _get_or_create_user(message.from_user.id)

    if not user.has_location():
        await message.answer(
            "⚠️ لم يتم تسجيل موقعك بعد. الرجاء مشاركة موقعك الحالي أولاً باستخدام الزر أدناه."
            + _format_disclaimer(),
            reply_markup=main_keyboard(),
        )
        return

    await message.answer("🔎 جاري التحقق من وجود حرائق نشطة بالقرب منك...")

    incident = await _find_nearby_active_incident(user.latitude, user.longitude, config.FIRE_SEARCH_RADIUS_KM)
    await _run_evacuation_flow(message, user, incident)


@router.message(Command("simulate_fire"))
async def handle_simulate_fire(message: Message, command: CommandObject) -> None:
    user = await _get_or_create_user(message.from_user.id)
    if not _is_admin(user, message.from_user.id):
        await message.answer("⛔ هذا الأمر مخصص للمشرفين فقط.")
        return

    if not command.args:
        await message.answer(
            "الاستخدام: <code>/simulate_fire lat long wind_speed wind_deg</code>\n"
            "مثال: <code>/simulate_fire 36.72 4.05 30 270</code>",
        )
        return

    parts = command.args.split()
    if len(parts) != 4:
        await message.answer(
            "⚠️ عدد المعاملات غير صحيح. الاستخدام: <code>/simulate_fire lat long wind_speed wind_deg</code>"
        )
        return

    try:
        lat, lon, wind_speed, wind_deg = (float(p) for p in parts)
    except ValueError:
        await message.answer("⚠️ يجب أن تكون جميع المعاملات أرقاماً صحيحة أو عشرية.")
        return

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        await message.answer("⚠️ إحداثيات غير صالحة.")
        return
    if not _is_within_algeria(lat, lon):
        await message.answer("⚠️ الإحداثيات تقع خارج حدود الجزائر. الرجاء إدخال إحداثيات ضمن النطاق الجغرافي الوطني.")
        return
    if wind_speed < 0 or not (0 <= wind_deg < 360):
        await message.answer("⚠️ سرعة الرياح يجب أن تكون موجبة واتجاهها بين 0 و 360 درجة.")
        return

    async with async_session() as session:
        incident = Incident(
            latitude=lat,
            longitude=lon,
            confidence_score=1.0,
            fire_source=FireSource.CITIZEN,
            status=IncidentStatus.ACTIVE,
            wind_speed_kmh=wind_speed,
            wind_deg=wind_deg,
        )
        session.add(incident)
        await session.commit()
        await session.refresh(incident)

    await message.answer(
        f"✅ تم إنشاء حريق تجريبي رقم <code>{incident.incident_id}</code> عند ({lat}, {lon}) "
        f"بسرعة رياح {wind_speed} كم/سا واتجاه {wind_deg}°.",
    )

    if not user.has_location():
        await message.answer("ℹ️ شارك موقعك ثم استخدم زر الإخلاء لاختبار المسار الناتج عن هذا الحريق.")
        return

    await _run_evacuation_flow(message, user, incident)


def _is_admin(user: User, telegram_id: int) -> bool:
    return user.role == UserRole.ADMIN or telegram_id in config.ADMIN_TELEGRAM_IDS


@router.message(Command("pending_fires"))
async def handle_pending_fires(message: Message) -> None:
    user = await _get_or_create_user(message.from_user.id)
    if not _is_admin(user, message.from_user.id):
        await message.answer("⛔ هذا الأمر مخصص للمشرفين فقط.")
        return

    async with async_session() as session:
        result = await session.execute(
            select(Incident)
            .where(Incident.status == IncidentStatus.PENDING)
            .order_by(Incident.confidence_score.desc())
            .limit(20)
        )
        pending = result.scalars().all()

    if not pending:
        await message.answer("✅ لا توجد بؤر حرارية بانتظار المراجعة حالياً.")
        return

    lines = [f"<b>بؤر حرارية بانتظار التأكيد ({len(pending)}):</b>"]
    for inc in pending:
        lines.append(
            f"- #<code>{inc.incident_id}</code> ({inc.latitude:.3f}, {inc.longitude:.3f}) "
            f"ثقة {inc.confidence_score:.0%} — آخر رصد: {inc.updated_at:%H:%M}"
        )
    lines.append(
        "\nاستخدم <code>/confirm_incident ID</code> لتفعيل الإنذار، أو "
        "<code>/dismiss_incident ID</code> لرفضه كإنذار كاذب."
    )
    await message.answer("\n".join(lines))


@router.message(Command("confirm_incident"))
async def handle_confirm_incident(message: Message, command: CommandObject) -> None:
    user = await _get_or_create_user(message.from_user.id)
    if not _is_admin(user, message.from_user.id):
        await message.answer("⛔ هذا الأمر مخصص للمشرفين فقط.")
        return

    if not command.args or not command.args.strip().isdigit():
        await message.answer("الاستخدام: <code>/confirm_incident ID</code>")
        return

    incident_id = int(command.args.strip())
    async with async_session() as session:
        result = await session.execute(select(Incident).where(Incident.incident_id == incident_id))
        incident = result.scalar_one_or_none()
        if incident is None or incident.status != IncidentStatus.PENDING:
            await message.answer("⚠️ لا توجد حادثة بهذا الرقم بانتظار المراجعة.")
            return
        incident.status = IncidentStatus.ACTIVE
        await session.commit()
        await session.refresh(incident)

    await message.answer(f"✅ تم تأكيد الحادثة #<code>{incident.incident_id}</code> — سيتم تنبيه المواطنين القريبين الآن.")

    from sync_worker import _alert_nearby_users  # local import avoids a circular import at module load time
    bot_instance = message.bot
    await _alert_nearby_users(bot_instance, incident)


@router.message(Command("dismiss_incident"))
async def handle_dismiss_incident(message: Message, command: CommandObject) -> None:
    user = await _get_or_create_user(message.from_user.id)
    if not _is_admin(user, message.from_user.id):
        await message.answer("⛔ هذا الأمر مخصص للمشرفين فقط.")
        return

    if not command.args or not command.args.strip().isdigit():
        await message.answer("الاستخدام: <code>/dismiss_incident ID</code>")
        return

    incident_id = int(command.args.strip())
    async with async_session() as session:
        result = await session.execute(select(Incident).where(Incident.incident_id == incident_id))
        incident = result.scalar_one_or_none()
        if incident is None or incident.status != IncidentStatus.PENDING:
            await message.answer("⚠️ لا توجد حادثة بهذا الرقم بانتظار المراجعة.")
            return
        incident.status = IncidentStatus.RESOLVED
        await session.commit()

    await message.answer(f"🗑️ تم رفض الحادثة #<code>{incident_id}</code> كإنذار كاذب.")


@router.message(Command("help"))
async def handle_help(message: Message) -> None:
    await message.answer(
        "<b>الأوامر المتاحة:</b>\n"
        "/start - بدء استخدام البوت\n"
        f'"{SHARE_LOCATION_TEXT}" - تسجيل موقعك الحالي\n'
        f'/evacuate أو "{EVACUATE_TRIGGER_TEXT}" - طلب مسار إخلاء آمن فوري\n'
        "/simulate_fire lat long wind_speed wind_deg - محاكاة حريق (للمشرفين فقط)\n"
        "/pending_fires - عرض البؤر الحرارية بانتظار المراجعة (للمشرفين فقط)\n"
        "/confirm_incident ID - تأكيد حادثة وتفعيل الإنذار (للمشرفين فقط)\n"
        "/dismiss_incident ID - رفض حادثة كإنذار كاذب (للمشرفين فقط)"
        + _format_emergency_contacts(),
    )


async def send_proactive_alert(bot, user: User, incident: Incident) -> None:
    """Push an unsolicited evacuation alert to a user near a newly detected/updated incident."""
    try:
        text, keyboard = await build_evacuation_payload(user, incident)
        header = "🚨 <b>تنبيه عاجل: تم رصد حريق نشط بالقرب من موقعك المسجل!</b>\n\n"
        await bot.send_message(user.telegram_id, header + text, reply_markup=keyboard)
    except Exception:
        logger.exception("Failed to send proactive alert to telegram_id=%s", user.telegram_id)


def build_dispatcher() -> Dispatcher:
    dp = Dispatcher()
    dp.include_router(router)
    return dp
