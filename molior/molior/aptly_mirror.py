"""
Mirrors on aptly: create, update and publish a mirror, continue mirrors after a restart, create the
build environments of a base mirror, delete a mirror.
"""
import asyncio
import aiohttp
import operator
import re
import time
from datetime import datetime, timezone
from urllib.parse import quote
from dataclasses import dataclass
from sqlalchemy import func, or_

from ..logger import logger
from ..tools import db2array
from ..ops import DeleteBuildEnv
from ..aptly import AptlyApi, TaskState, get_aptly_connection
from ..aptly.errors import AptlyError, NotFoundError
from .notifier import Subject, Event, notify
from .aptly_build import finish_build
from .aptly_queue import AptlyTask
from .queues import buildlog
from .scheduler import scheduler
from .rerelease import auto_rerelease_after_mirror

from ..model.database import Session
from ..model.build import Build, mark_outdated_builds
from ..model.project import Project
from ..model.projectversion import ProjectVersion
from ..model.chroot import Chroot
from ..model.mirror import Mirror, MirrorVersion, get_mirrorversion
from ..model.mirrorkey import MirrorKey


# startup_mirror: aptly may start after molior
STARTUP_APTLY_ATTEMPTS = 6


STARTUP_APTLY_WAIT = 10

# finalize_mirror: seconds between the lines while aptly has no download totals yet
WAIT_LOG_INTERVAL = 60


def mirror_components(mirror):
    '''Return the components of a mirror as a list, an empty list for flat mirrors.
    NOTE: `"".split(",")` returns `[""]`, which aptly takes as a component named "".
    '''
    # FIXME: should be array in db
    return mirror.mirror_components.split(",") if mirror.mirror_components else []


def mirror_architectures(mirror):
    '''Return the mirror architectures to use on aptly for a given mirror.
    Add "source" as architecture when updating mirror on aptly to trigger source downloading/snapshotting/publishing.
    '''
    mirror_architectures = db2array(mirror.mirror_architectures)
    if mirror.mirror_with_sources:
        mirror_architectures.append('source')
    return mirror_architectures


def mirror_aptly_names(base_mirror, base_mirror_version, mirror, version, components):
    '''Return the aptly names of a mirror: one per component ("trixie-13.8-main"), or one for a flat mirror.
    The aptly mirrors and their snapshots have these names.
    '''
    name, _ = AptlyApi.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)
    components = [c for c in components if c]
    if not components:
        return [name]
    return [f"{name}-{component}" for component in components]


async def create_aptly_mirror(aptly, mirror):
    '''Create the aptly mirrors (one per component) of a mirror from its settings in the DB.
    The ones that exist already on aptly are kept (not changed).

    Returns:
        tuple: (names of the aptly mirrors created, names of the ones that existed already)
    '''
    components = mirror_components(mirror)
    base_mirror = mirror.basemirror.project.name if mirror.basemirror else ""
    base_mirror_version = mirror.basemirror.name if mirror.basemirror else ""
    created = await aptly.mirror_create(
        mirror.project.name,
        mirror.name,
        base_mirror,
        base_mirror_version,
        mirror.mirror_url,
        mirror.mirror_distribution,
        components,
        db2array(mirror.mirror_architectures),
        mirror.mirror_filter,
        download_sources=mirror.mirror_with_sources,
        download_udebs=mirror.mirror_with_installer,
        download_installer=mirror.mirror_with_installer,
        filter_with_deps=bool(mirror.mirror_filter_with_deps),
        skip_existing=True,
    )
    names = mirror_aptly_names(base_mirror, base_mirror_version, mirror.project.name, mirror.name, components)
    return created, [name for name in names if name not in created]


def is_mirror_publish_task(task_name, names):
    '''Is the aptly task the publish of the snapshots `names` (one per component, as mirror_publish() creates them)?

    aptly 1.6 names it 'Publish snapshot repository <prefix>/<distribution> with components "main", "contrib"
    and sources "<mirror>-main", "<mirror>-contrib"'. The sources part names the snapshots, which have the names
    of the aptly mirrors. "Publish snapshot: <names>" is also accepted (older format).
    '''
    if task_name == "Publish snapshot: " + ", ".join(names):
        return True
    sources = " and sources " + ", ".join(f'"{name}"' for name in names)
    return task_name.startswith("Publish snapshot repository ") and task_name.endswith(sources)


def mirror_resume_state(tasks, names):
    '''Decide how to continue a mirror after a molior restart, from the aptly task list.

    Args:
        tasks (list): aptly tasks (GET /api/tasks), dicts with "ID", "Name" and "State".
        names (list): aptly names of the mirror, see mirror_aptly_names().

    Returns:
        ("updating", ids): the update tasks of the latest update run, one per component, in any state.
            finalize_mirror() follows all of them and then snapshots and publishes.
        ("publishing", [id]): the latest publish task, if it is newer than the update tasks.
        (None, []): no task of this mirror on aptly.
    '''
    updates = {}
    for task in tasks:
        for name in names:
            if task["Name"] == f"Update mirror {name}":
                # a mirror updated twice: keep the latest task per component
                if name not in updates or task["ID"] > updates[name]["ID"]:
                    updates[name] = task

    publishes = [task for task in tasks if is_mirror_publish_task(task["Name"], names)]

    last_update = max([t["ID"] for t in updates.values()], default=-1)
    if publishes:
        publish = max(publishes, key=operator.itemgetter("ID"))
        if publish["ID"] > last_update:
            return "publishing", [publish["ID"]]

    if updates:
        return "updating", sorted(t["ID"] for t in updates.values())

    return None, []


def format_size(size):
    """Returns a byte count as a readable text, e.g. 14.94 GiB."""
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024.0 or unit == "GiB":
            return "{} B".format(int(size)) if unit == "B" else "{:.2f} {}".format(size, unit)
        size /= 1024.0


def release_file_urls(mirror_url, mirror_dist):
    """
    The URLs of the release files of a mirror, InRelease first (as apt and aptly check them): <url>/dists/<dist>/ for
    a distribution, <url>/<dist>/ for a flat repository (distribution './' or './sub/').
    """
    base = mirror_url.rstrip("/")
    if mirror_dist.startswith("."):
        path = mirror_dist[1:].strip("/")
        base = "{}/{}".format(base, path) if path else base
    else:
        base = "{}/dists/{}".format(base, mirror_dist.strip("/"))
    return [base + "/InRelease", base + "/Release"]


def parse_release_date(text):
    """The Date field of a Release or InRelease file, None if missing or not readable."""
    m = re.search(r'^Date:\s*(.+)$', text, re.MULTILINE)
    if not m:
        return None
    date_str = m.group(1).strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S GMT"):
        try:
            return datetime.strptime(date_str, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    # 'UTC' is not taken by %z
    try:
        return datetime.strptime(date_str.replace(" UTC", " +0000"), "%a, %d %b %Y %H:%M:%S %z").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return None


async def fetch_mirror_release_date(mirror_url, mirror_dist):
    """The Date of the mirror's InRelease file, or of its Release file; None if neither can be read."""
    async with aiohttp.ClientSession() as session:
        for url in release_file_urls(mirror_url, mirror_dist):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
                    if r.status != 200:
                        continue
                    date = parse_release_date(await r.text())
                    if date:
                        return date
            except Exception as exc:
                logger.warning("could not fetch the release date from %s: %s", url, exc)
    return None


def get_mirror_build(session, mirror_id, build_id=None):
    '''The mirror build of a mirror task: the given build, or the latest mirror build of the mirror
    (a task without build id: a retry, or queued by an older molior).'''
    query = session.query(Build).filter(Build.buildtype == "mirror", Build.projectversion_id == mirror_id)
    if build_id:
        return query.filter(Build.id == build_id).first()
    return query.order_by(Build.id.desc()).first()


def mirror_switch_names(sources, names):
    '''Snapshot names for the update of a published mirror (rolling mirror).

    The published snapshots cannot be deleted, so the new download gets a snapshot under the other name
    ("<name>-tmp", or "<name>" if "<name>-tmp" is published, e.g. after an interrupted update), the publish
    point is switched to it, then the old snapshot is deleted and the new one renamed to "<name>".

    Args:
        sources (list): sources of the publish point, [{"Component": ..., "Name": <snapshot>}, ...].
        names (list): aptly mirror names, see mirror_aptly_names().

    Returns:
        list of (component, aptly mirror, published snapshot, new snapshot), None if a published snapshot
        does not belong to the mirror.
    '''
    result = []
    for source in sources:
        published = source["Name"]
        base = published[:-len("-tmp")] if published.endswith("-tmp") else published
        if base not in names:
            return None
        new = base if published != base else f"{base}-tmp"
        result.append((source["Component"], base, published, new))
    return result


def mirror_pending_tasks(tasks, names):
    '''Return the ids of aptly tasks still queued or running on the mirror (e.g. a snapshot or delete queued
    before a molior restart). aptly runs tasks on the same mirror one after the other.
    '''
    pending = (TaskState.INIT.value, TaskState.RUNNING.value)
    return sorted(task["ID"] for task in tasks
                  if task.get("State") in pending and any(task["Name"].endswith(f" {name}") for name in names))


async def startup_mirror():
    """
    Continues the mirrors after a molior restart: starts a finalize_mirror task for each mirror (state updating,
    publishing or error) whose update or publish tasks are still on aptly (aptly keeps running when molior restarts).

    Mirror builds left in building or publishing without tasks on aptly are failed here (cleanup_builds()
    skips mirror builds, so that a running mirror is not failed at startup). Mirror builds left in new were queued
    before the restart (the aptly queue is in memory), they are failed too: else the mirror would stay busy for the
    mirror watchdog. Mirror builds created after the start (the API runs while this waits for aptly) are kept.

    Returns {mirror id: finalize_mirror task}, the aptly worker keeps the mirror busy until it ends.
    """
    loop = asyncio.get_event_loop()
    aptly = get_aptly_connection()
    with Session() as session:
        started = session.query(func.now()).scalar()

    tasks = None
    for attempt in range(STARTUP_APTLY_ATTEMPTS):
        try:
            tasks = await aptly.get_tasks() or []
            break
        except Exception as exc:
            logger.warning("startup mirror: aptly tasks not available (%s), attempt %d/%d",
                           exc, attempt + 1, STARTUP_APTLY_ATTEMPTS)
            await asyncio.sleep(STARTUP_APTLY_WAIT)
    if tasks is None:
        logger.error("startup mirror: aptly not available, running mirrors are not continued")
        tasks = []

    pending = (TaskState.INIT.value, TaskState.RUNNING.value)
    continued = []
    finalizing = {}
    with Session() as session:
        query = session.query(ProjectVersion)
        query = query.join(Project, Project.id == ProjectVersion.project_id)
        query = query.filter(Project.is_mirror.is_(True))
        query = query.filter(or_(ProjectVersion.mirror_state == "updating",
                                 ProjectVersion.mirror_state == "publishing",
                                 ProjectVersion.mirror_state == "error"))
        mirrors = query.all()

        for mirror in mirrors:
            base_mirror = ""
            base_mirror_version = ""
            if not mirror.is_basemirror:
                base_mirror = mirror.basemirror.project.name
                base_mirror_version = mirror.basemirror.name
            components = mirror_components(mirror)
            mirrorname = "{}-{}".format(mirror.project.name, mirror.name)

            names = mirror_aptly_names(base_mirror, base_mirror_version, mirror.project.name, mirror.name, components)
            mirror_state, task_ids = mirror_resume_state(tasks, names)

            if not mirror_state:
                # No task on aptly found
                if mirror.mirror_state != "error":
                    logger.info("no mirroring tasks found on aptly for %s", mirrorname)
                    await mirror.set_mirror_state("error")
                    session.commit()
                continue

            if mirror.mirror_state == "error" and not any(
                    task["ID"] in task_ids and task.get("State") in pending for task in tasks):
                # the error is final: its tasks ended (e.g. published, then a build environment failed).
                # Continuing it would publish again; a retry or an update by the admin starts it again
                continue

            build = get_mirror_build(session, mirror.id)
            if not build:
                logger.info("no build found for mirror %s", mirrorname)
                await mirror.set_mirror_state("error")
                session.commit()
                continue

            logger.info("mirror %s: continuing %s, aptly tasks %s", mirrorname, mirror_state, task_ids)

            # FIXME: do not allow db cleanup while mirroring

            await mirror.set_mirror_state(mirror_state)
            if mirror_state == "updating":
                await build.set_building()
            else:
                await build.set_publishing()
            session.commit()
            continued.append(build.id)

            await build.log("W: continuing active mirroring\n")

            finalizing[mirror.id] = loop.create_task(
                finalize_mirror(
                    build.id,
                    base_mirror,
                    base_mirror_version,
                    mirror.project.name,
                    mirror.name,
                    components,
                    mirror_architectures(mirror),
                    task_ids,
                )
            )

        # mirror builds interrupted by the restart, with nothing left on aptly, and queued ones
        builds = session.query(Build).filter(
            Build.buildtype == "mirror",
            or_(Build.buildstate.in_(["building", "publishing"]),
                (Build.buildstate == "new") & (Build.createdstamp < started))).all()
        for build in builds:
            if build.id in continued:
                continue
            logger.warning("startup mirror: build %d was %s, no aptly task left", build.id, build.buildstate)
            await build.log("E: mirroring interrupted by a molior restart, no task left on aptly\n" if build.buildstate != "new"
                            else "E: mirroring queued before a molior restart, not started\n")
            if build.buildstate == "publishing":
                await build.set_publish_failed()
            else:
                await build.set_failed()
            await build.logdone()
            session.commit()

    return finalizing


async def update_mirror(build_id, base_mirror, base_mirror_version, mirror, version, components, architectures):
    """
    Creates an update task in the asyncio event loop.

    Args:
        mirror (str): The mirror's name (project name).
        version (str): The mirror's version.
        base_distribution (str): The mirror's base dist (mirror_distribution).
        components (list): The mirror's components

    Returns:
        the finalize_mirror task if the update was started, None if already up to date and skipped.
    """

    aptly = get_aptly_connection()

    # the snapshots of a published (rolling) mirror stay, finalize_mirror() switches the publish point
    published = set()
    with Session() as session:
        query = session.query(ProjectVersion).join(Project).filter(Project.is_mirror.is_(True))
        query = query.filter(func.lower(Project.name) == mirror.lower())
        pv = query.filter(func.lower(ProjectVersion.name) == version.lower()).first()
        if pv:
            try:
                sources = await aptly.mirror_publish_sources(base_mirror, base_mirror_version, mirror, version,
                                                             pv.mirror_distribution, pv.mirror_slash_workaround)
                published = {source["Name"] for source in sources or []}
            except Exception as exc:
                logger.warning("mirror update: could not look up the publish point of %s-%s: %s", mirror, version, exc)

    # snapshots left from an earlier (failed) run would hide the new download, finalize_mirror() reuses existing ones
    for name in mirror_aptly_names(base_mirror, base_mirror_version, mirror, version, components):
        if name in published:
            continue
        try:
            if await aptly.snapshot_exists(name):
                task = await aptly.DELETE(f"/snapshots/{quote(name, safe='')}")
                await aptly.wait_task(task["ID"])
        except Exception as exc:
            logger.warning("mirror update: could not delete old snapshot %s: %s", name, exc)

    # Fetch Release date and check if mirror is already up to date. last_update is set by finalize_mirror() once the
    # mirror is published, so that a failed or interrupted update does not count as done
    release_date = None
    with Session() as session:
        pv = session.query(ProjectVersion).join(Project).filter(
            Project.is_mirror.is_(True),
            func.lower(Project.name) == mirror.lower(),
            func.lower(ProjectVersion.name) == version.lower(),
        ).first()
        if pv and pv.mirror_url:
            release_date = await fetch_mirror_release_date(pv.mirror_url, pv.mirror_distribution)
            mv = get_mirrorversion(session, pv)
            build = session.query(Build).filter(Build.id == build_id).first()
            await build.log("I: last update: {}, mirror date (Release file): {}\n".format(
                mv.last_update.isoformat() if mv.last_update else "never",
                release_date.isoformat() if release_date else "not found"))
            if release_date:
                if (mv.last_update and mv.last_update == release_date
                        and pv.mirror_state == "ready"):
                    logger.info("mirror %s/%s already up to date (last_update=%s), skipping update",
                                mirror, version, release_date)
                    await build.log("I: already up to date, skipping update\n")
                    logger.info("update_mirror early return: setting build successful + mirror ready")
                    await build.set_successful()
                    logger.info("update_mirror: build.set_successful() done")
                    await pv.set_mirror_state("ready")
                    logger.info("update_mirror: mirror set to ready")
                    session.commit()
                    logger.info("update_mirror: committed in early return path, returning None")
                    return None

            # a published mirror: a dry run first, nothing to download means nothing changed: no update (no publish,
            # no outdated builds), only last_update is stored
            if published and mv.last_update and pv.mirror_state == "ready":
                packages, size = await aptly.mirror_dry_run(base_mirror, base_mirror_version, mirror, version,
                                                            components)
                await build.log(f"I: dry run: {packages} package(s) to download ({format_size(size)})\n")
                logger.info("mirror %s/%s: dry run: %d package(s) to download", mirror, version, packages)
                if packages == 0:
                    if release_date:
                        mv.last_update = release_date
                    await build.log("I: no new packages, not updating the mirror\n")
                    await build.set_nothing_done()
                    await pv.set_mirror_state("ready")
                    session.commit()
                    return None

    # FIXME: do not allow db cleanup while mirroring
    task_ids = await aptly.mirror_update(base_mirror, base_mirror_version, mirror, version, components)

    logger.debug("start update progress: aptly tasks %s", str(task_ids))
    loop = asyncio.get_event_loop()
    return loop.create_task(finalize_mirror(build_id, base_mirror, base_mirror_version,
                                            mirror, version, components, architectures, task_ids, release_date))


async def finalize_mirror(build_id, base_mirror, base_mirror_version,
                          mirror_project, mirror_version, components, architectures, task_ids, release_date=None):
    """
    Follows the aptly tasks of a mirror update until the mirror is published (snapshot, publish or switch).
    release_date: the Date of the Release file of the update, stored as mirrorversion.last_update once the mirror is
    published. None when continued after a molior restart (not known): last_update is kept, the next update runs
    again. At the end (published or failed) the automatic re-release runs (rerelease.auto_rerelease).
    """
    try:
        await _finalize_mirror(build_id, base_mirror, base_mirror_version, mirror_project, mirror_version,
                               components, architectures, task_ids, release_date)
    finally:
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            mirror_id = build.projectversion_id if build else None
        if mirror_id:
            await auto_rerelease_after_mirror(mirror_id)


async def _finalize_mirror(build_id, base_mirror, base_mirror_version,
                           mirror_project, mirror_version, components, architectures, task_ids, release_date=None):
    """finalize_mirror without the automatic re-release."""
    published = False  # the mirror is published: a later error (outdated flags, cleanup) does not fail the mirror
    try:
        mirrorname = "{}-{}".format(mirror_project, mirror_version)
        logger.debug("finalizing mirror %s tasks %s, build_%d", mirrorname, str(task_ids), build_id)

        with Session() as session:

            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: mirror build with id %d not found", build_id)
                return

            # FIXME: get mirror from build.projectversion_id
            query = session.query(ProjectVersion)
            query = query.join(Project, Project.id == ProjectVersion.project_id)
            query = query.filter(Project.is_mirror.is_(True))
            query = query.filter(func.lower(ProjectVersion.name) == mirror_version.lower())
            mirror = query.filter(func.lower(Project.name) == mirror_project.lower()).first()

            if not mirror:
                logger.error("finalize mirror: mirror '%s' not found", mirrorname)
                await build.log("E: error mirror not found\n")
                return

            aptly = get_aptly_connection()

            progress = {}
            for task_id in task_ids:
                progress[task_id] = {}
                progress[task_id]["State"] = 1  # set running

            fields = ["TotalNumberOfPackages", "RemainingNumberOfPackages",
                      "TotalDownloadSize", "RemainingDownloadSize"]

            # The download can take many hours, the publish too: do not keep a transaction (and its connection)
            # open while waiting for aptly. A connection would be lost when postgres restarts, and an open
            # transaction holds back vacuum. After a commit the objects are loaded again on the next access,
            # with a new connection from the pool (pool_pre_ping).
            mirror_id = mirror.id
            mirror_state = mirror.mirror_state
            # a rolling (not locked) mirror published before (continued after a restart: no switch list known)
            mirrorversion = session.query(MirrorVersion).filter(MirrorVersion.projectversion_id == mirror_id).first()
            rolling = not mirror.is_locked
            published_before = bool(mirrorversion and mirrorversion.last_update)
            session.commit()
            published_sources = None  # set when a published (rolling) mirror is switched to new snapshots
            switch = []
            totals_logged = False
            # aptly tasks without totals yet: logged once when they end, and every WAIT_LOG_INTERVAL while running
            waiting_logged = None
            tasks_ended = set()

            if mirror_state == "updating":
                while True:
                    # 0: init (queued on aptly), 1: running, 2: success, 3: failed
                    # after a restart some tasks may be done already, others still queued: poll until done
                    pending = (TaskState.INIT.value, TaskState.RUNNING.value)
                    for task_id in task_ids:
                        if progress[task_id]["State"] in pending:
                            upd_progress = await aptly.mirror_get_progress(task_id)
                            if upd_progress:
                                progress[task_id].update(upd_progress)
                            else:
                                progress[task_id]["State"] = 3  # mark failed

                    # before the totals: one line per finished component (a component with all packages in the
                    # pool has nothing to download, its totals stay 0)
                    if not totals_logged:
                        for task_id in task_ids:
                            if task_id not in tasks_ended and progress[task_id]["State"] not in pending:
                                tasks_ended.add(task_id)
                                await build.log("I: {}: {}\n".format(
                                    progress[task_id].get("Name", "aptly task %d" % task_id),
                                    "done" if progress[task_id]["State"] == TaskState.SUCCESSFUL.value else "failed"))

                    # aptly has the totals of a task once it knows what to download (the detail is empty before)
                    if not totals_logged and all(progress[task_id]["State"] not in pending
                                                 or progress[task_id].get("TotalNumberOfPackages", 0) > 0
                                                 for task_id in task_ids):
                        totals_logged = True
                        packages = sum(progress[task_id].get("TotalNumberOfPackages", 0) for task_id in task_ids)
                        if packages:
                            await build.log("I: calculated download: {} packages ({})\n".format(
                                packages, format_size(sum(progress[task_id].get("TotalDownloadSize", 0)
                                                          for task_id in task_ids))))
                        else:
                            await build.log("I: calculated download: nothing to download, all packages are in the "
                                            "aptly pool already\n")

                    # check if at least 1 is queued or running
                    running = False
                    failed = False
                    for task_id in task_ids:
                        if progress[task_id]["State"] in pending:
                            running = True
                        if progress[task_id]["State"] == 3:
                            failed = True

                    if not running and failed:
                        logger.error("Error updating mirror %s", mirrorname)
                        await build.log("E: error updating mirror\n")
                        await mirror.set_mirror_state("error")
                        await build.set_failed()
                        await build.logdone()
                        session.commit()
                        # FIXME: delete all tasks
                        # await aptly.delete_task(task_id)
                        return

                    if not running and not failed:
                        break

                    total_progress = {}
                    for field in fields:
                        total_progress[field] = 0

                    if running:
                        for task_id in task_ids:
                            for field in fields:
                                if field in progress[task_id]:
                                    total_progress[field] += progress[task_id][field]

                    # aptly has no totals while it downloads and imports the package indexes (the detail is empty):
                    # not 100 %; a component without anything to download only ends after the import
                    if running and not totals_logged:
                        now = time.monotonic()
                        if waiting_logged is None or now - waiting_logged >= WAIT_LOG_INTERVAL:
                            names = [progress[task_id].get("Name", "aptly task %d" % task_id)
                                     for task_id in task_ids if progress[task_id]["State"] in pending]
                            if waiting_logged is None:
                                await build.log("I: aptly is downloading and importing the package indexes, the "
                                                "download size is known after that\n")
                            else:
                                await build.log("I: still running on aptly: {}\n".format(", ".join(names)))
                            logger.info("mirror %s: aptly is downloading and importing the package indexes: %s",
                                        mirrorname, ", ".join(names))
                            waiting_logged = now
                    elif running:
                        if total_progress["TotalNumberOfPackages"] > 0:
                            total_progress["PercentPackages"] = (
                                (total_progress["TotalNumberOfPackages"] - total_progress["RemainingNumberOfPackages"])
                                / total_progress["TotalNumberOfPackages"] * 100.0)
                        else:
                            total_progress["PercentPackages"] = 100.0

                        if "TotalDownloadSize" in total_progress and total_progress["TotalDownloadSize"] > 0:
                            total_progress["PercentSize"] = (
                                (total_progress["TotalDownloadSize"] - total_progress["RemainingDownloadSize"])
                                / total_progress["TotalDownloadSize"] * 100.0)
                        elif "TotalDownloadSize" in total_progress:
                            total_progress["PercentSize"] = 100.0
                        else:
                            total_progress["PercentSize"] = 0.0

                        logger.info("mirrored %d/%d files (%.02f%%), %.02f/%.02fGB (%.02f%%)",
                                    total_progress["TotalNumberOfPackages"] - total_progress["RemainingNumberOfPackages"],
                                    total_progress["TotalNumberOfPackages"], total_progress["PercentPackages"],
                                    (total_progress["TotalDownloadSize"] - total_progress["RemainingDownloadSize"])
                                    / 1024.0 / 1024.0 / 1024.0,
                                    total_progress["TotalDownloadSize"] / 1024.0 / 1024.0 / 1024.0,
                                    total_progress["PercentSize"],
                                    )

                        await notify(Subject.build.value, Event.changed.value,
                                     {"id": build_id, "progress": total_progress["PercentSize"]})
                        await notify(Subject.mirror.value, Event.changed.value,
                                     {"id": mirror_id, "progress": total_progress["PercentSize"]})
                    await asyncio.sleep(5)

                await build.log("I: creating snapshot\n")

                await build.set_publishing()
                session.commit()

                # snapshot after initial download
                logger.debug("creating snapshot for: %s", mirrorname)
                names = mirror_aptly_names(base_mirror, base_mirror_version, mirror_project, mirror_version, components)
                try:
                    # tasks queued on this mirror before a molior restart (e.g. a snapshot) run first on aptly
                    while mirror_pending_tasks(await aptly.get_tasks() or [], names):
                        await asyncio.sleep(5)

                    published_sources = await aptly.mirror_publish_sources(
                        base_mirror, base_mirror_version, mirror_project, mirror_version,
                        mirror.mirror_distribution, mirror.mirror_slash_workaround)
                    if published_sources:
                        # a published (rolling) mirror: new snapshots, the publish point is switched to them below
                        switch = mirror_switch_names(published_sources, names)
                        if switch is None:
                            raise AptlyError(f"published snapshots {published_sources} are not of the mirror {names}", "")
                        task_ids = []
                        for _, aptly_mirror, _, new in switch:
                            if await aptly.snapshot_exists(new):  # left from an interrupted update
                                await aptly.wait_task((await aptly.DELETE(f"/snapshots/{quote(new, safe='')}"))["ID"])
                            task_ids.append(await aptly.mirror_snapshot_as(aptly_mirror, new))
                    else:
                        # a snapshot made after the download (e.g. queued before a restart) is used as is
                        # a flat mirror has no components and one aptly mirror (component None)
                        missing = [component for component, name in zip(components or [None], names)
                                   if not await aptly.snapshot_exists(name)]
                        if missing:
                            task_ids = await aptly.mirror_snapshot(base_mirror, base_mirror_version,
                                                                   mirror_project, mirror_version, missing)
                        else:
                            task_ids = []
                except Exception as exc:  # AptlyError, or the exception of a failed POST
                    logger.error("error creating mirror %s snapshot: %s", mirrorname, exc)
                    await build.log("E: error creating mirror snapshot: {}\n".format(exc))
                    await mirror.set_mirror_state("error")
                    await build.set_publish_failed()
                    session.commit()
                    return

                while True:
                    running = False
                    failed = False
                    for task_id in task_ids:
                        try:
                            task_state = await aptly.get_task_state(task_id)
                        except Exception:
                            failed = True
                            continue

                        # 0: init (queued on aptly), 1: running, 2: success, 3: failed
                        if task_state["State"] in (TaskState.INIT.value, TaskState.RUNNING.value):
                            running = True
                        if task_state["State"] == 3:
                            failed = True

                    if not running and failed:
                        logger.error("creating mirror %s snapshot failed", mirrorname)
                        await mirror.set_mirror_state("error")
                        await build.set_publish_failed()
                        session.commit()
                        return
                    if not running and not failed:
                        break

                    await asyncio.sleep(2)

                # FIXME: delete all tasksk
                # await aptly.delete_task(task_id)

                await mirror.set_mirror_state("publishing")
                session.commit()

                # publish new snapshot
                await build.log("I: publishing mirror\n")
                logger.debug("publishing snapshot: %s", mirrorname)
                try:
                    if published_sources:
                        await build.log("I: switching the published mirror to the new snapshots\n")
                        task_id = await aptly.mirror_publish_switch(
                            base_mirror, base_mirror_version, mirror_project, mirror_version,
                            mirror.mirror_distribution,
                            [{"Component": component, "Name": new} for component, _, _, new in switch],
                            mirror.mirror_slash_workaround)
                    else:
                        task_id = await aptly.mirror_publish(base_mirror, base_mirror_version, mirror_project,
                                                             mirror_version, mirror.mirror_distribution, components,
                                                             architectures, mirror.mirror_slash_workaround)
                except Exception as exc:
                    # keep the aptly mirror and its snapshots: the download may be hundreds of GB
                    logger.error("error publishing mirror %s snapshot: %s", mirrorname, str(exc))
                    await build.log("E: error publishing mirror: {}\n".format(exc))
                    await mirror.set_mirror_state("error")
                    await build.set_publish_failed()
                    await build.logdone()
                    session.commit()
                    return

                mirror_state = "publishing"
                session.commit()  # no transaction open while waiting for the publish

            elif mirror_state == "publishing":
                task_id = task_ids[0]  # continued after a restart: the publish task found by startup_mirror

            if mirror_state == "publishing":
                totals_logged = False
                while True:
                    upd_progress = None
                    try:
                        upd_progress = await aptly.mirror_get_progress(task_id)
                    except Exception as exc:
                        logger.error("error publishing mirror %s: %s", mirrorname, str(exc))

                        await build.log("E: error publishing mirror: {}\n".format(exc))
                        await mirror.set_mirror_state("error")
                        await build.set_publish_failed()
                        await build.logdone()
                        session.commit()
                        # keep the snapshots: they may be published already (aptly refuses to drop those)
                        return

                    if not totals_logged and upd_progress.get("TotalNumberOfPackages", 0) > 0:
                        totals_logged = True
                        await build.log("I: publishing {} packages\n".format(upd_progress["TotalNumberOfPackages"]))

                    # States:
                    # 0: init, 1: running, 2: success, 3: failed
                    if upd_progress["State"] == 2:
                        break
                    if upd_progress["State"] == 3:
                        logger.error("error publishing mirror %s snapshot", mirrorname)
                        await build.log("E: error publishing mirror (aptly task %d failed)\n" % task_id)
                        await mirror.set_mirror_state("error")
                        await build.set_publish_failed()
                        await build.logdone()
                        session.commit()
                        # keep the snapshots: they may be published already (aptly refuses to drop those)
                        return

                    # Sanitize PercentPackages
                    total_pkgs = upd_progress["TotalNumberOfPackages"]
                    remaining_pkgs = upd_progress["RemainingNumberOfPackages"]
                    if total_pkgs > 0:
                        upd_progress["PercentPackages"] = (
                            (total_pkgs - remaining_pkgs) / total_pkgs * 100.0)
                    else:
                        upd_progress["PercentPackages"] = 100.0

                    # Sanitize PercentSize
                    if "TotalDownloadSize" in upd_progress and upd_progress["TotalDownloadSize"] > 0:
                        upd_progress["PercentSize"] = (
                            (upd_progress["TotalDownloadSize"] - upd_progress["RemainingDownloadSize"])
                            / upd_progress["TotalDownloadSize"] * 100.0)
                    elif "TotalDownloadSize" in upd_progress:
                        upd_progress["PercentSize"] = 100.0
                    else:
                        upd_progress["PercentSize"] = 0.0

                    pct = upd_progress["PercentPackages"]
                    if total_pkgs > 0:  # no totals yet: not 100 %
                        logger.info("published %d/%d packages (%.02f%%)", total_pkgs - remaining_pkgs, total_pkgs, pct)
                        await notify(Subject.build.value, Event.changed.value,
                                     {"id": build_id, "progress": pct})
                        await notify(Subject.mirror.value, Event.changed.value,
                                     {"id": mirror_id, "progress": pct})
                    await asyncio.sleep(5)

            published = True

            # an update of a published rolling mirror changes the APT sources of the builds using it: the deb
            # builds which started before (or run, publish) are outdated, the ones starting from now are not
            if rolling and (switch or published_before):
                outdated = mark_outdated_builds(session, mirror_id)
                session.commit()
                if outdated:
                    await build.log(f"I: {len(outdated)} deb build(s) using this mirror are outdated now\n")
                    logger.info("mirror %s: %d deb build(s) marked outdated", mirrorname, len(outdated))
                for outdated_id in outdated:
                    await notify(Subject.build.value, Event.changed.value, {"id": outdated_id, "outdated": True})

            # after a switch: the old snapshots are free now, the new ones get the mirror names
            for _, _, old, new in switch:
                try:
                    if not await aptly.wait_task((await aptly.DELETE(f"/snapshots/{quote(old, safe='')}"))["ID"]):
                        raise AptlyError("delete task failed", "")
                    if new.endswith("-tmp"):
                        if not await aptly.wait_task(await aptly.snapshot_rename(new, old)):
                            raise AptlyError("rename task failed", "")
                except Exception as exc:
                    # the publish is done, the next update takes the published snapshot from aptly
                    logger.warning("mirror %s: cleanup of snapshot %s failed: %s", mirrorname, old, exc)

            # the content of the mirror is updated (a base mirror builds its environments next)
            if release_date:
                get_mirrorversion(session, mirror).last_update = release_date
                session.commit()

            # a rolling base mirror keeps its build environments on an update, "Rebuild Environments" renews them
            if mirror.is_basemirror and not switch:
                await create_chroots(mirror, build, mirror_project, mirror_version, session)
            else:
                await build.set_successful()
                await mirror.set_mirror_state("ready")
                session.commit()

            await build.log("\n")
            await build.logtitle("Done", no_footer_newline=True)
            await build.logdone()
            logger.debug("mirror %s succesfully created", mirrorname)

    except Exception as exc:
        logger.exception(exc)
        await _finalize_failed(build_id, published, exc)


async def _finalize_failed(build_id, published, exc):
    """
    An unexpected error in finalize_mirror: ends the mirror build and the mirror state, so that the mirror can be
    updated again and its projectversions are not waiting for it (auto re-release). Before the publish the mirror
    is in error and the build failed; after the publish the mirror is ready (it is published), the build failed.
    In its own session: the one of finalize_mirror may be broken.
    """
    try:
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build or build.buildstate not in ("building", "publishing"):
                return  # ended already (or a build environment runs)
            mirror = session.query(ProjectVersion).filter(ProjectVersion.id == build.projectversion_id).first()
            if published:
                await build.log("E: unexpected error after the publish (the mirror is published): %s\n" % exc)
                if mirror and mirror.mirror_state in ("updating", "publishing"):
                    await mirror.set_mirror_state("ready")
                await build.set_failed()
            else:
                await build.log("E: unexpected error: %s\n" % exc)
                if mirror and mirror.mirror_state in ("updating", "publishing"):
                    await mirror.set_mirror_state("error")
                if build.buildstate == "publishing":
                    await build.set_publish_failed()
                else:
                    await build.set_failed()
            await build.logdone()
            session.commit()
    except Exception as error:
        logger.exception(error)


async def create_chroots(mirror, build, mirror_project, mirror_version, session):
    """
    Creates a chroot build (build environment) per architecture of a base mirror below the given mirror build.
    A base mirror has one chroot entry per architecture: an existing one is used for the new chroot build (further
    entries are removed), it is not ready until the build environment is built, the builds of the base mirror wait.
    """
    archs = db2array(mirror.mirror_architectures)
    await build.log(f"I: build environments of {mirror_project}/{mirror_version}: distribution "
                    f"{mirror.mirror_distribution}, components {mirror.mirror_components}, "
                    f"architectures {', '.join(archs)}\n")
    for arch_name in archs:
        chroot_build = Build(
            version=mirror_version,
            git_ref=None,
            ci_branch=None,
            is_ci=None,
            sourcename=mirror_project,
            buildstate="new",
            buildtype="chroot",
            title="Build Environment " + arch_name,
            projectversion_id=build.projectversion_id,
            parent_id=build.id,
            sourcerepository=None,
            maintainer_id=build.maintainer_id,  # the user who started the mirror build
            architecture=arch_name
        )

        session.add(chroot_build)
        session.commit()
        chroot_build.log_state("created")
        await chroot_build.build_added()

        await chroot_build.set_needs_build()
        session.commit()

        await chroot_build.set_scheduled()
        session.commit()

        chroots = session.query(Chroot).filter(Chroot.basemirror_id == mirror.id,
                                               Chroot.architecture == arch_name).order_by(Chroot.id).all()
        if chroots:
            chroot = chroots[0]
            for duplicate in chroots[1:]:
                session.delete(duplicate)
            chroot.build_id = chroot_build.id
            chroot.ready = False
        else:
            chroot = Chroot(basemirror_id=mirror.id, architecture=arch_name, build_id=chroot_build.id, ready=False)
            session.add(chroot)
        session.commit()

        await build.log(f"I: {arch_name}: build #{chroot_build.id} scheduled\n")
        if len(chroots) > 1:
            await build.log(f"W: {arch_name}: {len(chroots) - 1} more build environment entries removed\n")

    await build.log(f"I: {len(archs)} build environments scheduled, the builds of {mirror_project}/{mirror_version} "
                    "wait until they are built\n")
    await scheduler.pickup()  # starts them while fewer than max_parallel_chroots are building


@dataclass
class InitMirrorTask(AptlyTask):
    """Creates a mirror on aptly (GPG keys, the aptly mirrors), then queues its update."""

    mirror_id: int
    build_id: int = None  # the mirror build, default: the last one

    def find_keys(self):
        return {self.mirror_id}

    async def run(self):
        with Session() as session:
            mirror = session.query(ProjectVersion).filter(ProjectVersion.id == self.mirror_id).first()
            if not mirror:
                logger.error("aptly worker: mirror with id %d not found", self.mirror_id)
                return False

            build = get_mirror_build(session, self.mirror_id, self.build_id)
            if not build:
                logger.error("aptly worker: no build found for mirror with id %d", self.mirror_id)
                return False
            build_id = build.id

            await build.set_building()
            session.commit()

            mirrorkey = session.query(MirrorKey).filter(MirrorKey.projectversion_id == mirror.id).first()
            if mirrorkey:
                key_url = mirrorkey.keyurl
                keyids = db2array(mirrorkey.keyids)
                keyserver = mirrorkey.keyserver

            if not mirror.external_repo:
                aptly = get_aptly_connection()
                if key_url:
                    await build.log("I: adding GPG keys from {}\n".format(key_url))
                    ret = False
                    try:
                        ret, msg = await aptly.gpg_add_key(key_url=key_url)
                    except Exception as exc:
                        pass
                        msg = exc

                    if not ret:
                        await build.log(f"E: Error adding gpg keys: {msg}\n")
                        await build.set_failed()
                        await build.logdone()
                        await mirror.set_mirror_state("init_error")
                        session.commit()
                        return False
                    await build.log(f"  {msg}\n")
                elif keyserver and keyids:
                    await build.log("I: adding GPG keys {} from {}\n".format(keyids, keyserver))
                    ret, msg = await aptly.gpg_add_key(key_server=keyserver, keys=keyids)
                    if not ret:
                        await build.log(f"E: Error adding gpg keys\n{msg}\n")
                        await build.set_failed()
                        await build.logdone()
                        await mirror.set_mirror_state("init_error")
                        session.commit()
                        return False
                    await build.log(f"  {msg}\n")

                await build.log("I: creating mirror\n")
                if mirror.mirror_filter:
                    await build.log("I: using filter %s%s\n" % (mirror.mirror_filter,
                                    " (with dependencies)" if mirror.mirror_filter_with_deps else ""))
                try:
                    # skip existing: a retry after an init that created only some of the components
                    _, existing = await create_aptly_mirror(aptly, mirror)
                    if existing:
                        await build.log("I: mirror exists already on aptly: %s\n" % ", ".join(existing))

                except NotFoundError as exc:
                    await build.log("E: aptly seems to be not available: %s\n" % str(exc))
                    logger.error("aptly seems to be not available: %s", str(exc))
                    await build.set_failed()
                    await build.logdone()
                    await mirror.set_mirror_state("init_error")
                    session.commit()
                    return False

                except Exception as exc:
                    # a timeout has an empty message
                    msg = str(exc) or type(exc).__name__
                    await build.log("E: failed to create mirror on aptly: %s\n" % msg)
                    logger.error("failed to create mirror on aptly: %s", msg)
                    await build.set_failed()
                    await build.logdone()
                    await mirror.set_mirror_state("init_error")
                    session.commit()
                    return False

            await mirror.set_mirror_state("created")
            session.commit()

        await scheduler.update_mirror(self.mirror_id, build_id)
        return True


@dataclass
class UpdateMirrorTask(AptlyTask):
    """
    Starts the update of a mirror. Returns the finalize_mirror task if the download was started: the mirror stays busy
    in the aptly queue until it is published.
    """

    mirror_id: int
    build_id: int = None  # the mirror build, default: the last one

    def find_keys(self):
        return {self.mirror_id}

    async def run(self):
        finalizing = None
        try:
            finalizing = await self._run()
            return finalizing
        finally:
            # skipped (already up to date) or failed: the update ends here; else finalize_mirror runs the hook
            if finalizing is None:
                await auto_rerelease_after_mirror(self.mirror_id)

    async def _run(self):
        with Session() as session:

            build = get_mirror_build(session, self.mirror_id, self.build_id)
            if not build:
                logger.error("aptly worker: no build found for mirror with id %d", self.mirror_id)
                return

            mirror = session.query(ProjectVersion).filter(ProjectVersion.id == self.mirror_id).first()
            if not mirror:
                await build.log("E: aptly worker: mirror with id %d not found\n" % self.mirror_id)
                logger.error("aptly worker: mirror with id %d not found", self.mirror_id)
                return

            # Determine whether this is a new mirror creation or an update.
            prior = session.query(Build).filter(
                Build.buildtype == "mirror",
                Build.projectversion_id == mirror.id,
                Build.id != build.id,
            ).first()
            if prior:
                # the title "Update Mirror" is set by start_mirror_update
                build.sourcename = "Update Mirror {}/{}".format(mirror.project.name, mirror.name)
            # a new mirror: InitMirrorTask logged "creating mirror" on this build already
            await build.log("I: {} mirror\n".format("downloading" if not prior else "updating"))

            if not mirror.external_repo:
                await build.set_building()
                session.commit()

                mirror_name = "{}/{}".format(mirror.project.name, mirror.name)
                try:
                    # an aptly mirror can be missing, e.g. deleted after a failed update: create it again
                    missing, _ = await create_aptly_mirror(get_aptly_connection(), mirror)
                    if missing:
                        await build.log("I: mirror missing on aptly, created again: %s\n" % ", ".join(missing))
                        logger.warning("update mirror %s: created missing aptly mirrors %s", mirror_name, missing)
                except Exception as exc:
                    await build.log("E: failed to create missing mirror %s on aptly: %s\n" % (mirror_name, str(exc)))
                    logger.error("failed to create missing mirror %s on aptly: %s", mirror_name, str(exc))
                    await mirror.set_mirror_state("error")
                    await build.set_failed()
                    await build.logdone()
                    session.commit()
                    return

                finalizing = None
                try:
                    finalizing = await update_mirror(
                        build.id,
                        mirror.basemirror.project.name if mirror.basemirror else "",
                        mirror.basemirror.name if mirror.basemirror else "",
                        mirror.project.name,
                        mirror.name,
                        mirror_components(mirror),
                        mirror_architectures(mirror)
                    )
                except NotFoundError as exc:
                    await build.log("E: aptly seems to be not available: %s\n" % str(exc))
                    logger.error("aptly seems to be not available: %s", str(exc))
                    # FIXME: remove from db
                    await build.set_failed()
                    await build.logdone()
                    session.commit()
                    return
                except AptlyError as exc:
                    await build.log("E: failed to update mirror %s on aptly: %s\n" % (mirror_name, str(exc)))
                    logger.error("failed to update mirror %s on aptly: %s", mirror_name, str(exc))
                    # FIXME: remove from db
                    await build.set_failed()
                    await build.logdone()
                    session.commit()
                    return

                if finalizing:
                    logger.info("setting mirror state to updating")
                    await mirror.set_mirror_state("updating")
                    session.commit()
                else:
                    logger.info("mirror already up to date — setting ready + successful")
                    await mirror.set_mirror_state("ready")
                    logger.info("mirror state set to ready")
                    # nothing to download (dry run, set by update_mirror in its own session): stays nothing_done
                    session.refresh(build)
                    if build.buildstate != "nothing_done":
                        await build.set_successful()
                    logger.info("build set to %s", build.buildstate)
                    session.commit()
                    logger.info("session committed with ready/successful")
                    await build.log("\n")
                    await build.logtitle("Done", no_footer_newline=True)
                    await build.logdone()
                    logger.info("logdone called — build should be complete")
                return finalizing

            else:  # external repo
                if mirror.is_basemirror:
                    await create_chroots(mirror, build, mirror.project.name, mirror.name, session)
                else:
                    await mirror.set_mirror_state("ready")
                    await build.set_successful()
                    session.commit()

                await build.log("\n")
                await build.logtitle("Done", no_footer_newline=True)
                await build.logdone()


@dataclass
class DeleteMirrorTask(AptlyTask):
    """Deletes a mirror: on aptly, its build environments, the database entries. build_id: the build "Delete Mirror"."""

    mirror_id: int
    build_id: int = None

    def find_keys(self):
        return {self.mirror_id}

    async def run(self):
        aptly = get_aptly_connection()

        async def log(msg):
            if self.build_id:
                await buildlog(self.build_id, msg)

        try:
            await self.delete(aptly, log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the mirror failed: %s\n" % (str(exc) or type(exc).__name__))
            await finish_build(self.build_id, False)
            return
        await finish_build(self.build_id, True)

    async def delete(self, aptly, log):
        base_mirror = ""
        base_mirror_version = ""
        is_basemirror = False
        with Session() as session:
            mirror = session.query(ProjectVersion).join(Project).filter(ProjectVersion.id == self.mirror_id,
                                                                        Project.is_mirror.is_(True)).first()
            if not mirror:
                raise Exception("mirror with id %d not found" % self.mirror_id)

            if not mirror.is_basemirror:
                base_mirror = mirror.basemirror.project.name
                base_mirror_version = mirror.basemirror.name

            is_basemirror = mirror.is_basemirror
            mirror_name = mirror.project.name
            mirror_version = mirror.name
            mirror_architectures = mirror.mirror_architectures
            mirror_distribution = mirror.mirror_distribution
            mirror_slash_workaround = mirror.mirror_slash_workaround
            components = mirror_components(mirror)

        await log("I: deleting %s mirror %s/%s\n" % ("base" if is_basemirror else "the", mirror_name, mirror_version))
        await log("I: removing the publish point, snapshots and mirror from aptly\n")
        try:
            # FIXME: use altpy queue !
            await aptly.mirror_delete(base_mirror, base_mirror_version, mirror_name,
                                      mirror_version, mirror_distribution, components, mirror_slash_workaround,
                                      log=log)
        except Exception as exc:
            # mirror did not exist
            # FIXME: handle mirror has snapshots and cannot be deleted?
            logger.exception(exc)
            await log("W: removing the mirror from aptly failed: %s\n" % (str(exc) or type(exc).__name__))

        if is_basemirror:
            archs = db2array(mirror_architectures)
            for arch in archs:
                await log("I: removing the build environment for %s\n" % arch)
                try:
                    if not await DeleteBuildEnv(mirror_distribution, mirror_name, mirror_version, arch):
                        await log("W: removing the build environment for %s failed\n" % arch)
                except Exception as exc:
                    logger.exception(exc)
                    await log("W: removing the build environment for %s failed: %s\n" % (arch, exc))

        with Session() as session:
            mirror = session.query(ProjectVersion).join(Project).filter(ProjectVersion.id == self.mirror_id,
                                                                        Project.is_mirror.is_(True)).first()
            if not mirror:
                raise Exception("mirror with id %d not found" % self.mirror_id)

            # remember for later
            project = mirror.project

            if is_basemirror:
                chroots = session.query(Chroot).filter(Chroot.basemirror_id == mirror.id).all()
                for chroot in chroots:
                    session.delete(chroot)
                await log("I: deleted %d build environment entries\n" % len(chroots))

            # FIXME: should this be Build.basemirror_id ?
            builds = session.query(Build) .filter(Build.projectversion_id == mirror.id).all()
            for build in builds:
                # FIXME: remove buildout dir
                session.delete(build)
            await log("I: deleted %d builds of the mirror\n" % len(builds))

            mirrorkey = session.query(MirrorKey).filter(MirrorKey.projectversion_id == mirror.id).first()
            if mirrorkey:
                session.delete(mirrorkey)
            # the foreign keys cascade too, deleted here so it does not depend on the database
            session.query(MirrorVersion).filter(MirrorVersion.projectversion_id == mirror.id).delete()
            session.commit()

            session.delete(mirror)
            session.commit()
            await log("I: deleted mirror %s/%s\n" % (mirror_name, mirror_version))

            # delete parent project if no mirror versions left
            if not project.projectversions:
                session.query(Mirror).filter(Mirror.project_id == project.id).delete()
                session.delete(project)
                await log("I: deleted mirror project %s (no version left)\n" % mirror_name)

            session.commit()
