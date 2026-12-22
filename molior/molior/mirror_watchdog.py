"""
Mirror watchdog: starts the update of the mirrors that are updated automatically (mirrorversion.autoupdate).

Every mirror is checked at its update interval (mirrorversion.update_interval, minutes): 30 and 60 minutes after the
previous check (the first check one interval after molior started or after the mirror was set to update
automatically), daily (1440) at 03:00 local time. A check reads the Date of the InRelease (or Release) file of the
mirror source, as the update does, and starts a mirror update build if it differs from the last update.

Only a mirror without a queued or running mirror build is checked. A ready rolling mirror (not locked) is updated
when its source has a new release. A failed mirror (state new, init_error or error) gets a new mirror build at each
check, without comparing the release date (last_update is the time of the last successful update), so that a failing
mirror does not stop silently: each attempt is in the build list. An external repository is not updated
automatically. In maintenance mode the watchdog only sleeps (no mirror query, no check, no log); after it every mirror
starts a new interval.

Every tick (outside maintenance mode) it also ends the re-release rounds whose top builds have ended
(rerelease.finish_rounds), which start the next round.
"""
import asyncio

from datetime import datetime, timedelta

from ..logger import logger
from ..model.database import Session
from ..model.build import Build
from ..model.metadata import maintenance_active
from ..model.mirror import MIRROR_RETRY_STATES, MirrorVersion, mirror_can_update
from ..model.projectversion import ProjectVersion
from .mirror_update import start_mirror_update
from .aptly_mirror import fetch_mirror_release_date
from .rerelease import finish_rounds

# update intervals in minutes offered in the web UI; DAILY is checked once a day at DAILY_AT
UPDATE_INTERVALS = (30, 60, 1440)
UPDATE_INTERVAL_DEFAULT = 1440
DAILY = 1440
DAILY_AT = (3, 0)  # 03:00 local time, hardcoded for now

# how often the watchdog looks for mirrors that are due (seconds)
TICK = 60


def next_check(now, interval):
    """The time of the next check of a mirror with the given interval (minutes), after now (naive local time)."""
    if interval == DAILY:
        run = now.replace(hour=DAILY_AT[0], minute=DAILY_AT[1], second=0, microsecond=0)
        return run if run > now else run + timedelta(days=1)
    return now + timedelta(minutes=interval)


def mirror_busy(session, mirror_id):
    """A mirror build of the mirror is queued or running (e.g. an update waiting in the aptly queue)."""
    return session.query(Build.id).filter(
        Build.buildtype == "mirror", Build.projectversion_id == mirror_id,
        Build.buildstate.in_(("new", "scheduled", "building", "needs_publish", "publishing"))).first() is not None


def autoupdate_mirrors(session):
    """
    dict mirror id -> update interval (minutes) of the mirrors that are updated automatically. External repositories
    are not mirrored (nothing to update), they are ignored.
    """
    rows = session.query(MirrorVersion.projectversion_id, MirrorVersion.update_interval).join(
        ProjectVersion, ProjectVersion.id == MirrorVersion.projectversion_id).filter(
        MirrorVersion.autoupdate.is_(True), ProjectVersion.external_repo.isnot(True)).all()
    return {mirror_id: interval if interval in UPDATE_INTERVALS else UPDATE_INTERVAL_DEFAULT
            for mirror_id, interval in rows}


async def check_mirror(mirror_id):
    """
    Starts the update of the mirror if its source has a new release, or a new init or update of a failed mirror.
    Returns True if an update was started.
    """
    with Session() as session:
        mirror = session.query(ProjectVersion).filter(ProjectVersion.id == mirror_id).first()
        if not mirror or not mirror.mirror_url or mirror.is_deleted or mirror.external_repo:
            return False
        name = "{}/{}".format(mirror.project.name, mirror.name)
        if not mirror_can_update(mirror) or mirror_busy(session, mirror_id):
            logger.info("mirror watchdog: %s not checked (state %s%s)", name, mirror.mirror_state,
                        ", locked" if mirror.is_locked else "")
            return False
        if mirror.mirror_state in MIRROR_RETRY_STATES:
            logger.info("mirror watchdog: %s is in state %s, starting it again", name, mirror.mirror_state)
            await start_mirror_update(session, mirror)
            return True
        url, dist = mirror.mirror_url, mirror.mirror_distribution

    release_date = await fetch_mirror_release_date(url, dist)
    if not release_date:
        logger.warning("mirror watchdog: %s: no release date found at %s (%s), not updated", name, url, dist)
        return False

    with Session() as session:
        mirror = session.query(ProjectVersion).filter(ProjectVersion.id == mirror_id).first()
        mirrorversion = session.query(MirrorVersion).filter(MirrorVersion.projectversion_id == mirror_id).first()
        if not mirror or not mirrorversion or not mirrorversion.autoupdate:
            return False
        if mirror.is_locked or mirror.mirror_state != "ready" or mirror_busy(session, mirror_id):
            return False
        if mirrorversion.last_update == release_date:
            logger.info("mirror watchdog: %s is up to date (%s)", name, release_date.isoformat())
            return False
        logger.info("mirror watchdog: %s has a new release (%s, last update %s), starting the update", name,
                    release_date.isoformat(),
                    mirrorversion.last_update.isoformat() if mirrorversion.last_update else "none")
        await start_mirror_update(session, mirror)
        return True


async def run_mirror_watchdog(now=datetime.now, tick=TICK):
    """Checks the mirrors that are updated automatically at their interval; runs until cancelled."""
    logger.info("mirror watchdog: started")
    due = {}  # mirror id -> (interval, time of the next check)
    while True:
        try:
            with Session() as session:
                if maintenance_active(session):
                    mirrors = None
                else:
                    mirrors = autoupdate_mirrors(session)
            if mirrors is None:
                # maintenance mode: sleep, no mirror is checked; after it every mirror starts a new interval
                due.clear()
                await asyncio.sleep(tick)
                continue
            current = now()
            for mirror_id in list(due):
                if mirror_id not in mirrors:
                    del due[mirror_id]
            for mirror_id, interval in mirrors.items():
                if mirror_id not in due or due[mirror_id][0] != interval:
                    due[mirror_id] = (interval, next_check(current, interval))
            # the re-release rounds whose top builds have ended (not mirror related, the same tick)
            await finish_rounds()
            for mirror_id, (interval, at) in sorted(due.items(), key=lambda item: item[1][1]):
                if at > current:
                    continue
                due[mirror_id] = (interval, next_check(max(now(), at), interval))
                try:
                    await check_mirror(mirror_id)
                except Exception as exc:
                    logger.exception("mirror watchdog: checking mirror %d failed: %s", mirror_id, exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("mirror watchdog: %s", exc)
        await asyncio.sleep(tick)
