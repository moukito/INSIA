"""Periodic scan of new emails for course changes.

Enabled when ``SCHEDULE_WATCH_INTERVAL_MINUTES`` > 0 (default 15), an OpenAI key
and IMAP credentials are configured. ``AGENT_OWNER_ID`` (default
``NEXT_PUBLIC_OWNER_ID`` or 1) is the account whose planning is updated.
"""

from __future__ import annotations

import asyncio
import logging
import os

from app.config import Settings

logger = logging.getLogger(__name__)


def _interval_minutes() -> float:
    try:
        return float(os.getenv("SCHEDULE_WATCH_INTERVAL_MINUTES", "15") or 0)
    except ValueError:
        return 0


async def _scan_once(owner_id: int) -> None:
    from app.repositories.event_repository import PostgresEventRepository
    from app.services import CalendarService

    from .service import mail_reader_from_environment, schedule_analyzer_from_settings, student_profile_from_environment
    from .schedule_changes import ScheduleWatcher
    from .store import AgentStore

    settings = Settings.from_environment()
    watcher = ScheduleWatcher(
        AgentStore(settings.database_url),
        mail_reader_from_environment(),
        CalendarService(PostgresEventRepository(settings.database_url)),
        schedule_analyzer_from_settings(settings),
        settings.timezone,
        profile=student_profile_from_environment(),
    )
    try:
        result = await watcher.scan(owner_id)
        logger.info("Schedule watch: %s", {k: result.get(k) for k in ("emails_examined", "by_status", "errors", "error")})
    except Exception:
        logger.exception("Schedule watch failed")

    from .email_tasks import EmailTaskWatcher
    from .service import task_analyzer_from_settings

    tasks = EmailTaskWatcher(
        watcher.store, watcher.mail, task_analyzer_from_settings(settings), settings.timezone,
        profile=student_profile_from_environment(),
    )
    result = await tasks.scan(owner_id)
    logger.info("Task watch: %s", {k: result.get(k) for k in ("emails_examined", "by_status", "errors", "error")})


async def watch_forever() -> None:
    interval = _interval_minutes()
    settings = Settings.from_environment()
    configured = settings.openai_api_key and os.getenv("IMAP_HOST") and os.getenv("IMAP_PASSWORD")
    if interval <= 0 or not configured:
        logger.info("Schedule watch disabled (interval=%s, configured=%s)", interval, bool(configured))
        return
    owner_id = int(os.getenv("AGENT_OWNER_ID") or os.getenv("NEXT_PUBLIC_OWNER_ID") or 1)
    await asyncio.sleep(20)  # let the database start
    while True:
        try:
            await _scan_once(owner_id)
        except Exception:
            logger.exception("Schedule watch iteration failed")
        await asyncio.sleep(interval * 60)
