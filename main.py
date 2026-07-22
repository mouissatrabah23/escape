"""
Application entry point for YaqadhaDZ - Dynamic Evacuation Engine.

Wires together the database, the Telegram bot, and the background NASA
FIRMS sync worker, then starts long-polling.
"""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

import config
from bot import build_dispatcher
from models import init_db
from sync_worker import start_scheduler, sync_firms_hotspots

logging.basicConfig(
    level=config.LOG_LEVEL,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger(__name__)


async def main() -> None:
    if not config.BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is not set. Copy .env.example to .env and fill it in.")

    logger.info("Initializing database...")
    await init_db()

    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dispatcher = build_dispatcher()

    scheduler = start_scheduler(bot)
    # Kick off an immediate first sync so newly deployed instances don't wait
    # a full interval before seeing existing hotspots.
    asyncio.create_task(sync_firms_hotspots(bot))

    try:
        logger.info("YaqadhaDZ bot starting (long polling)...")
        await bot.delete_webhook(drop_pending_updates=True)
        await dispatcher.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("YaqadhaDZ shutting down.")
