"""
The weekly cleanup job: started at server start and started again when the settings change (PUT /api2/cleanup).
"""
import asyncio

from ..cron import WEEKDAYS, parse_time, run_weekly
from ..logger import logger
from ..model.database import Session
from ..model.metadata import MetaData
from .queues import enqueue_aptly

_task = None


def schedule_cleanup():
    """
    Starts the weekly cleanup job with the settings cleanup_active, cleanup_weekdays and cleanup_time, or stops it
    if the cleanup is not active. A running job is replaced. Needs a running event loop.

    Returns:
        True if the job is scheduled
    """
    stop_cleanup()
    with Session() as session:
        settings = {row.name: row.value for row in session.query(MetaData).filter(
            MetaData.name.in_(["cleanup_active", "cleanup_weekdays", "cleanup_time"]))}
    if not settings.get("cleanup_weekdays") or not settings.get("cleanup_time"):
        logger.error("cleanup job metadata not set")
        return False
    if (settings.get("cleanup_active") or "").lower() != "true":
        logger.info("cleanup job disabled")
        return False

    weekdays = set()
    for weekday in settings["cleanup_weekdays"].split(","):
        if weekday.strip() in WEEKDAYS:
            weekdays.add(WEEKDAYS[weekday.strip()])
        else:
            logger.error("cleanup job: unknown weekday '%s'", weekday)
    try:
        at = parse_time(settings["cleanup_time"])
    except ValueError as exc:
        logger.error("cleanup job: %s", exc)
        return False
    if not weekdays:
        return False

    global _task
    logger.info("cleanup job: every %s at %s", settings["cleanup_weekdays"], settings["cleanup_time"])
    _task = asyncio.ensure_future(run_weekly(weekdays, at, lambda: asyncio.ensure_future(enqueue_aptly({"cleanup": []}))))
    return True


def stop_cleanup():
    """Stops the weekly cleanup job, if it runs."""
    global _task
    if _task:
        _task.cancel()
        _task = None
