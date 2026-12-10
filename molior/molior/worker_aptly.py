import asyncio
import aiohttp
import operator
import re
import time
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from os import mkdir
from shutil import rmtree
from shutil import copy2
from concurrent.futures import ThreadPoolExecutor
from sqlalchemy import func, or_, desc, text

from ..logger import logger
from ..tools import db2array, array2db
from ..ops import DebSrcPublish, DebPublish, DeleteBuildEnv
from ..aptly import AptlyApi, TaskState, get_aptly_connection, get_snapshot_name
from ..aptly.errors import AptlyError, NotFoundError
from .debianrepository import DebianRepository
from .notifier import Subject, Event, notify
from .aptly_dispatcher import AptlyTask, AptlyDispatcher, MAX_PARALLEL_DEFAULT
from ..molior.queues import dequeue_aptly, buildlog, buildlogtitle, buildlogdone
from ..molior.scheduler import scheduler
from ..molior.configuration import Configuration

from ..model.database import Session
from ..model.build import Build
from ..model.project import Project
from ..model.projectversion import ProjectVersion, get_projectversion_byid
from ..model.chroot import Chroot
from ..model.mirror import Mirror, MirrorVersion, get_mirrorversion
from ..model.mirrorkey import MirrorKey
from ..model.buildtask import BuildTask
from ..model.sourepprover import SouRepProVer
from ..model.metadata import MetaData, maintenance_active


# build logs closed during the current publish; every aptly task runs in its own asyncio task with its own value
logs_done_var = ContextVar("logs_done", default=None)

# startup_mirror: aptly may start after molior
STARTUP_APTLY_ATTEMPTS = 6
STARTUP_APTLY_WAIT = 10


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
    skips mirror builds, so that a running mirror is not failed at startup).

    Returns {mirror id: finalize_mirror task}, the aptly worker keeps the mirror busy until it ends.
    """
    loop = asyncio.get_event_loop()
    aptly = get_aptly_connection()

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

        # mirror builds interrupted by the restart, with nothing left on aptly
        builds = session.query(Build).filter(Build.buildtype == "mirror",
                                             Build.buildstate.in_(["building", "publishing"])).all()
        for build in builds:
            if build.id in continued:
                continue
            logger.warning("startup mirror: build %d was %s, no aptly task left", build.id, build.buildstate)
            await build.log("E: mirroring interrupted by a molior restart, no task left on aptly\n")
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

    # Fetch Release date and check if mirror is already up to date
    with Session() as session:
        pv = session.query(ProjectVersion).join(Project).filter(
            Project.is_mirror.is_(True),
            func.lower(Project.name) == mirror.lower(),
            func.lower(ProjectVersion.name) == version.lower(),
        ).first()
        if pv and pv.mirror_url:
            release_date = await fetch_mirror_release_date(pv.mirror_url, pv.mirror_distribution)
            if release_date:
                mv = get_mirrorversion(session, pv)
                build = session.query(Build).filter(Build.id == build_id).first()
                if (mv.last_update and mv.last_update == release_date
                        and pv.mirror_state == "ready"):
                    logger.info("mirror %s/%s already up to date (last_update=%s), skipping update",
                                mirror, version, release_date)
                    await build.log("I: already up to date ({}), skipping update\n".format(release_date.isoformat()))
                    logger.info("update_mirror early return: setting build successful + mirror ready")
                    await build.set_successful()
                    logger.info("update_mirror: build.set_successful() done")
                    await pv.set_mirror_state("ready")
                    logger.info("update_mirror: mirror set to ready")
                    session.commit()
                    logger.info("update_mirror: committed in early return path, returning None")
                    return None
                mv.last_update = release_date
                session.commit()
                await build.log("I: mirror date from Release file: {}\n".format(release_date.isoformat()))

    # FIXME: do not allow db cleanup while mirroring
    task_ids = await aptly.mirror_update(base_mirror, base_mirror_version, mirror, version, components)

    logger.debug("start update progress: aptly tasks %s", str(task_ids))
    loop = asyncio.get_event_loop()
    return loop.create_task(finalize_mirror(build_id, base_mirror, base_mirror_version,
                                            mirror, version, components, architectures, task_ids))


async def finalize_mirror(build_id, base_mirror, base_mirror_version,
                          mirror_project, mirror_version, components, architectures, task_ids):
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
            session.commit()
            published_sources = None  # set when a published (rolling) mirror is switched to new snapshots
            switch = []
            totals_logged = False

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

                    # aptly has the totals of a task once it knows what to download (the detail is empty before)
                    if not totals_logged and all(progress[task_id]["State"] not in pending
                                                 or progress[task_id].get("TotalNumberOfPackages", 0) > 0
                                                 for task_id in task_ids):
                        totals_logged = True
                        await build.log("I: downloading {} packages ({})\n".format(
                            sum(progress[task_id].get("TotalNumberOfPackages", 0) for task_id in task_ids),
                            format_size(sum(progress[task_id].get("TotalDownloadSize", 0) for task_id in task_ids))))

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
                    logger.info("published %d/%d packages (%.02f%%)", total_pkgs - remaining_pkgs, total_pkgs, pct)
                    await notify(Subject.build.value, Event.changed.value,
                                 {"id": build_id, "progress": pct})
                    await notify(Subject.mirror.value, Event.changed.value,
                                 {"id": mirror_id, "progress": pct})
                    await asyncio.sleep(5)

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

        # create chroot build envs
        await scheduler.buildenv(
                chroot.id,
                chroot_build.id,
                mirror.mirror_distribution,
                mirror.project.name,
                mirror.name,
                arch_name,
                mirror.mirror_components,
                chroot.get_mirror_url(),
                chroot.get_mirror_keys())

    await build.log(f"I: {len(archs)} build environments scheduled, the builds of {mirror_project}/{mirror_version} "
                    "wait until they are built\n")


# deb build states that are not final yet
DEB_PENDING = ("new", "needs_build", "scheduled", "building", "needs_publish", "publishing")
DEB_FAILED = ("build_failed", "publish_failed")
RETENTION_MAX_VERSIONS = 10


def retention_old_versions(versions, keep):
    """
    Selects the old versions of a source in one projectversion.

    A version is successful if all its deb builds (all architectures) are successful. The newest `keep` successful
    versions are kept, and the versions newer than the oldest kept one. Of the older versions, a version with a deb
    build that is not finished is skipped.

    Args:
        versions: dict version -> deb builds of the version, newest version first
        keep: number of successful versions to keep

    Returns:
        list of the old versions, newest first
    """
    successful = 0
    old = []
    for version, debs in versions.items():
        if successful < keep:
            if all(deb.buildstate == "successful" for deb in debs):
                successful += 1
            continue
        if any(deb.buildstate in DEB_PENDING for deb in debs):
            continue
        old.append(version)
    return old


def group_versions(debbuilds):
    """dict version -> deb builds, in the order of debbuilds (newest first)"""
    versions = {}
    for deb in debbuilds:
        versions.setdefault(deb.version, []).append(deb)
    return versions


def retention_delete(debs):
    """
    Selects what to delete with the given deb builds.

    - The deb builds and their packages in the repository of their projectversion.
    - The source package from the repository of a projectversion, if no successful deb build of its source build is
      left in that projectversion. It stays published in the other projectversions.
    - The source build and its top build, if none of their children is left (a source build is shared by the
      projectversions it was built for).

    Returns:
        (build ids, packages): build ids in the order debs, sources, top builds (foreign key parent_id);
        packages: dict projectversion id -> [(name, version, suffix)]
    """
    remove_build_ids = []
    packages = {}
    sources = []
    for deb in debs:
        remove_build_ids.append(deb.id)
        for f in deb.debianpackages:
            packages.setdefault(deb.projectversion_id, []).append((f.name, deb.version, f.suffix))
        if deb.parent and deb.parent not in sources:
            sources.append(deb.parent)

    deleted = set(remove_build_ids)
    tops = []
    for src in sources:
        for pv_id in {deb.projectversion_id for deb in debs if deb.parent is src}:
            if not any(c.projectversion_id == pv_id and c.buildstate == "successful" and c.id not in deleted
                       for c in src.children):
                for f in src.debianpackages:
                    packages.setdefault(pv_id, []).append((f.name, src.version, "source"))
        if all(c.id in deleted for c in src.children):
            remove_build_ids.append(src.id)
            deleted.add(src.id)
            if src.parent and src.parent not in tops:
                tops.append(src.parent)
    for top in tops:
        if all(c.id in deleted for c in top.children):
            remove_build_ids.append(top.id)
    return remove_build_ids, packages


# versions deleted per cleanup run if the setting cleanup_max (admin page) is not set
CLEANUP_MAX_DEFAULT = 100


def cleanup_plan(session, now, cleanup_max):
    """
    Computes what a cleanup run deletes. The dry run logs this plan, a run executes it; both use the same object.

    Returns:
        dict:
            build_ids: the builds to delete (deb, source, top builds) of retention_delete
            packages: dict projectversion id -> [(name, version, suffix)] to remove from its repository
            deb_pvs: dict deb build id -> projectversion id
            lines: the plan for the build log: per projectversion the source versions with the source and binary
                   packages removed from the repository and the builds deleted, every build id once
    """
    units = weekly_cleanup_selection(session, now, cleanup_max)
    debs = [deb for unit in units for deb in unit[3]]
    build_ids, packages = retention_delete(debs)
    delete = set(build_ids)

    lines = ["I: %d version(s) to delete (at most %d per run)\n" % (len(units), cleanup_max)]
    shown = set()
    by_pv = {}
    for pv, sourcename, version, vdebs in units:
        by_pv.setdefault(pv.id, (pv, []))[1].append((sourcename, version, vdebs))
    for pv_id, (pv, entries) in sorted(by_pv.items(), key=lambda item: (item[1][0].project.name, item[1][0].name)):
        lines.append("%s/%s: %d version(s)\n" % (pv.project.name, pv.name, len(entries)))
        pkgs = set(packages.get(pv_id, []))
        for sourcename, version, vdebs in sorted(entries, key=lambda entry: (entry[0], entry[1])):
            ids = []
            for deb in vdebs:
                ids.append(deb.id)
                for parent in (deb.parent, deb.parent.parent if deb.parent else None):
                    if parent and parent.id in delete and parent.id not in shown and parent.id not in ids:
                        ids.append(parent.id)
            shown.update(ids)
            # only the packages of the builds of this line: sources with the same version in the projectversion
            # must not show each other's packages
            source, binaries = set(), set()
            for deb in vdebs:
                for f in deb.debianpackages:
                    (source if f.suffix == "source" else binaries).add(f.name)
                if deb.parent:
                    # the source package stays published while other deb builds of the source build are left
                    source.update(f.name for f in deb.parent.debianpackages
                                  if (f.name, deb.parent.version, "source") in pkgs)
            lines.append("  %s %s: source %s, binary %s, %s %s\n" % (
                sourcename, version, ", ".join(sorted(source)) or "-", ", ".join(sorted(binaries)) or "-",
                "build" if len(ids) == 1 else "builds", ", ".join("#%d" % build_id for build_id in sorted(ids))))
    return {"build_ids": build_ids, "packages": packages, "lines": lines,
            "deb_pvs": {deb.id: deb.projectversion_id for deb in debs}}


async def retention_cleanup(session, build):
    """
    Keeps the newest retention_successful_builds successful versions of the source of a deb build in its
    projectversion and selects the successful deb builds of the older versions for deletion. Failed deb builds are
    left to the weekly cleanup (retention_failed_builds).

    Runs in the publish of each non-CI deb build. The current version counts as successful only if all its deb builds
    in the projectversion are successful, so the publish of the last architecture does the cleanup.

    Returns:
        (build ids, packages of the projectversion) to delete, see retention_delete
    """
    keep = build.projectversion.retention_successful_builds
    if not keep:
        return [], []

    siblings = [b for b in build.parent.children if b.projectversion_id == build.projectversion_id and b.id != build.id]
    if any(b.buildstate != "successful" for b in siblings):
        return [], []

    past_debbuilds = session.query(Build).filter(
        Build.buildtype == "deb",
        Build.version != build.version,
        Build.is_ci.is_(False),
        Build.sourcename == build.sourcename,
        # different source repositories can build the same source name (None: uploaded builds)
        Build.sourcerepository_id == build.sourcerepository_id,
        Build.projectversion_id == build.projectversion_id).order_by(desc(Build.id)).all()

    versions = group_versions(past_debbuilds)
    old = retention_old_versions(versions, keep - 1)  # the current version is the newest successful one
    if len(old) > RETENTION_MAX_VERSIONS:
        logger.warning("retention: deleting %d of %d old versions", RETENTION_MAX_VERSIONS, len(old))
        old = old[-RETENTION_MAX_VERSIONS:]  # the oldest
    debs = [deb for version in old for deb in versions[version] if deb.buildstate == "successful"]
    if not debs:
        return [], []

    await buildlog(build.parent.parent.id, "I: retention: deleting %d old version(s): %s\n"
                   % (len(old), ", ".join(reversed(old))))
    build_ids, packages = retention_delete(debs)
    return build_ids, packages.get(build.projectversion_id, [])


def _ended_days_ago(build, now):
    end = build.endstamp
    if end is None:
        return None
    if end.tzinfo is None:  # SQLite returns naive datetimes
        end = end.replace(tzinfo=timezone.utc)
    return (now - end).total_seconds() / 86400


def weekly_cleanup_selection(session, now, cleanup_max):
    """
    Selects the deb builds the weekly cleanup deletes, in the unlocked projectversions that are not mirrors.

    - Successful deb builds of the versions older than the newest retention_successful_builds successful versions of
      each source (retention_old_versions). Only release builds; CI packages are removed by packages_ttl.
    - Failed deb builds that ended more than retention_failed_builds days ago, if no successful or unfinished deb build
      of their version is left (so that a version that failed in one architecture does not become successful).

    0 or empty retention settings delete nothing.

    Returns:
        list of (projectversion, sourcename, version, [deb builds]), the oldest versions first, at most cleanup_max
    """
    units = []
    projectversions = session.query(ProjectVersion).join(Project).filter(
        Project.is_mirror.is_(False), ProjectVersion.is_locked.is_(False)).all()
    for pv in projectversions:
        debbuilds = session.query(Build).filter(Build.buildtype == "deb", Build.projectversion_id == pv.id
                                                ).order_by(desc(Build.id)).all()
        sources = {}
        for deb in debbuilds:
            sources.setdefault((deb.sourcerepository_id, deb.sourcename, bool(deb.is_ci)), []).append(deb)
        for (_, sourcename, is_ci), debs in sources.items():
            versions = group_versions(debs)
            old = set()
            if not is_ci and pv.retention_successful_builds:
                old = set(retention_old_versions(versions, pv.retention_successful_builds))
            for version, vdebs in versions.items():
                delete = [d for d in vdebs if version in old and d.buildstate == "successful"]
                left = [d for d in vdebs if d not in delete and (d.buildstate == "successful" or d.buildstate in DEB_PENDING)]
                if not left and pv.retention_failed_builds:
                    for d in vdebs:
                        days = _ended_days_ago(d, now)
                        if d.buildstate in DEB_FAILED and days is not None and days > pv.retention_failed_builds:
                            delete.append(d)
                if delete:
                    units.append((vdebs[0].id, pv, sourcename, version, delete))
    units.sort(key=lambda u: u[0])
    return [u[1:] for u in units[:cleanup_max]]


class AptlyWorker:
    """
    Aptly worker thread

    """

    def __init__(self):
        self.threadexc = ThreadPoolExecutor(max_workers=5)

    async def _log_done(self, build_id, no_header_newline):
        """
        Writes the "Done" footer and closes the build log. The footer is written only once
        per publish, but the log is always closed (a message written to a closed log opens a new writer).
        """
        logs_done = logs_done_var.get()
        if logs_done is None:
            logs_done = set()
            logs_done_var.set(logs_done)
        if build_id not in logs_done:
            logs_done.add(build_id)
            await buildlogtitle(build_id, "Done", no_footer_newline=True, no_header_newline=no_header_newline)
        await buildlogdone(build_id)

    async def _init_mirror(self, args):
        # [mirror id] or [mirror id, build id]
        mirror_id = args[0]
        build_id = args[1] if len(args) > 1 else None

        with Session() as session:
            mirror = session.query(ProjectVersion).filter(ProjectVersion.id == mirror_id).first()
            if not mirror:
                logger.error("aptly worker: mirror with id %d not found", mirror_id)
                return False

            build = get_mirror_build(session, mirror_id, build_id)
            if not build:
                logger.error("aptly worker: no build found for mirror with id %d", mirror_id)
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
                        await build.log("E: Error adding gpg keys\n{msg}\n")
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

        await scheduler.update_mirror(mirror_id, build_id)
        return True

    async def _update_mirror(self, args):
        # [mirror id] or [mirror id, build id]
        mirror_id = args[0]
        build_id = args[1] if len(args) > 1 else None

        finalizing = await self._start_update_mirror(mirror_id, build_id)
        if finalizing:
            # the task ends when the mirror is published, the next task of the mirror waits until then
            await finalizing

    async def _start_update_mirror(self, mirror_id, build_id):
        """Starts the update, returns the finalize_mirror task if the download was started."""
        with Session() as session:

            build = get_mirror_build(session, mirror_id, build_id)
            if not build:
                logger.error("aptly worker: no build found for mirror with id %d", mirror_id)
                return

            mirror = session.query(ProjectVersion).filter(ProjectVersion.id == mirror_id).first()
            if not mirror:
                await build.log("E: aptly worker: mirror with id %d not found\n" % mirror_id)
                logger.error("aptly worker: mirror with id %d not found", mirror_id)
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
            # a new mirror: _init_mirror() logged "creating mirror" on this build already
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
                    await build.set_successful()
                    logger.info("build set to successful")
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

    async def _publish_error(self, build_id, exc):
        """
        Called when an exception escaped from _publish or _src_publish.
        Without it the build would stay in "publishing" (or "needs_publish") and all
        builds depending on it would wait for it until the next start of molior.
        """
        try:
            with Session() as session:
                build = session.query(Build).filter(Build.id == build_id).first()
                if not build:
                    return
                if build.buildstate not in ["needs_publish", "publishing"]:
                    return  # the build was already finished or aborted

                buildtype = build.buildtype
                parent_id = build.parent_id
                await buildlog(build_id, "E: internal error while publishing: %s\n" % repr(exc))
                await build.set_publish_failed()  # sets the top build to failed
                session.commit()

            await self._log_done(build_id, no_header_newline=(buildtype == "source"))
            if buildtype == "source":
                await self._log_done(parent_id, no_header_newline=True)
            else:
                await scheduler.schedule()
        except Exception as exc2:
            logger.exception(exc2)

    async def _src_publish(self, args):
        logs_done_var.set(set())
        try:
            await self._do_src_publish(args)
        except Exception as exc:
            logger.exception(exc)
            await self._publish_error(args[0], exc)

    async def _do_src_publish(self, args):
        build_id = args[0]

        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: build with id %d not found", build_id)
                return False

            if build.buildstate in ["build_failed", "publish_failed"]:
                logger.info("aptly worker: build %d was aborted, not publishing", build_id)
                return False

            await build.set_publishing()
            session.commit()
            repo_id = build.sourcerepository_id
            sourcename = build.sourcename
            version = build.version
            projectversions = build.projectversions
            is_ci = build.is_ci
            parent_id = build.parent_id

        ret = False
        try:
            ret = await DebSrcPublish(build_id, repo_id, sourcename, version, projectversions, is_ci)
        except Exception as exc:
            logger.exception(exc)

        if not ret:  # src publish failed, no more logs for parent
            await self._log_done(parent_id, no_header_newline=True)

        await self._log_done(build_id, no_header_newline=True)

        found_childs = False
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: build with id %d not found", build_id)
                return False
            if not ret:
                await build.set_publish_failed()
                session.commit()
                return False

            # publish succeded
            await build.set_successful()
            session.commit()

            # schedule child builds
            childs = session.query(Build).filter(Build.parent_id == build.id).all()
            if not childs:
                logger.error("publishsrc_succeeded no build childs found for %d", build_id)
                await build.parent.set_failed()
                session.commit()

            for child in childs:
                found_childs = True
                await child.set_needs_build()
                session.commit()

        if not found_childs:
            await buildlog(parent_id, "E: no deb builds found\n")
            await self._log_done(parent_id, no_header_newline=True)
            return False

        # Schedule builds
        await scheduler.schedule()
        return True

    async def _publish(self, args):
        logs_done_var.set(set())
        try:
            await self._do_publish(args)
        except Exception as exc:
            logger.exception(exc)
            await self._publish_error(args[0], exc)

    async def _do_publish(self, args):
        build_id = args[0]

        # builds to delete from db and remove buildlogs
        builds_to_delete = []
        # remove src and deb packages from aptly
        remove_packages = []
        retention_error = None
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: build with id %d not found", build_id)
                return

            if build.buildstate in ["build_failed", "publish_failed"]:
                logger.info("aptly worker: build %d was aborted, not publishing", build_id)
                return

            await build.set_publishing()
            session.commit()

            basemirror_name = build.projectversion.basemirror.project.name
            basemirror_version = build.projectversion.basemirror.name
            project_name = build.projectversion.project.name
            project_version = build.projectversion.name
            archs = db2array(build.projectversion.mirror_architectures)
            parent_parent_id = build.parent.parent.id
            buildtype = build.buildtype
            sourcename = build.sourcename
            version = build.version
            architecture = build.architecture
            is_ci = build.is_ci
            publish_s3 = None
            if build.projectversion and build.projectversion.publish_s3:
                s3_endpoint = build.projectversion.s3_endpoint
                s3_path = build.projectversion.s3_path
                publish_s3 = f"{s3_endpoint}:{s3_path.replace('/', '_')}"  # on aptly, directory separatos is _ for publishing

            if not is_ci:
                # Retention is housekeeping: an error must not fail the publish. Log it and
                # publish without removing anything, the next publish does the cleanup.
                try:
                    builds_to_delete, remove_packages = await retention_cleanup(session, build)
                except Exception as exc:
                    logger.exception(exc)
                    builds_to_delete, remove_packages = [], []
                    retention_error = repr(exc)

        if retention_error:
            await buildlog(build_id, "E: retention cleanup failed, obsolete packages are not removed: %s\n"
                           % retention_error)
        await buildlog(parent_parent_id, "I: publishing debian packages for %s\n" % architecture)

        ret = False
        try:
            ret = await DebPublish(build_id, buildtype, sourcename, version, architecture, is_ci,
                                   basemirror_name, basemirror_version, project_name, project_version,
                                   archs, remove_packages, publish_s3=publish_s3)
        except Exception as exc:
            logger.exception(exc)

        if not ret:
            await buildlog(parent_parent_id, "E: publishing build %d failed\n" % build_id)
            await buildlog(build_id, "E: publishing build failed\n")

        await self._log_done(build_id, no_header_newline=False)

        with Session() as session:
            # set current buildstate
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: build with id %d not found", build_id)
                return
            if ret:
                # remove buildout of obsolete builds
                def remove_buildout():
                    for del_id in builds_to_delete:
                        buildout = "/var/lib/molior/buildout/%d" % del_id
                        try:
                            rmtree(buildout)
                        except Exception:
                            pass
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(self.threadexc, remove_buildout)

                # remove obsolete builds from db
                for del_id in builds_to_delete:
                    del_build = session.query(Build).filter(Build.id == del_id).first()
                    if not del_build:
                        logger.warning("aptly worker: build with id %d not found", del_id)
                        continue
                    del_build.debianpackages = []
                    if del_build.buildtask:
                        session.delete(del_build.buildtask)
                    session.delete(del_build)

                await build.set_successful()
            else:
                await build.set_publish_failed()
            session.commit()

        # Schedule builds
        await scheduler.schedule()

    async def _init_repository(self, args):
        basemirror_name = args[0]
        basemirror_version = args[1]
        project_name = args[2]
        project_version = args[3]
        architectures = args[4]
        trigger_builds = args[5]
        build_id = None
        if len(args) > 6:
            build_id = args[6]  # build id for copying projectversions

        error = None
        if build_id:
            await buildlog(build_id, "I: creating the repositories %s-%s-%s-%s-stable and -unstable on aptly"
                           " (publish point %s_%s_repos_%s_%s)\n" % (basemirror_name, basemirror_version, project_name,
                                                                     project_version, basemirror_name,
                                                                     basemirror_version, project_name, project_version))
        try:
            if not await DebianRepository(
                    basemirror_name, basemirror_version, project_name, project_version, architectures).init():
                error = f"repository of {project_name}/{project_version} already exists"
        except Exception as exc:
            if not build_id:
                raise
            logger.exception(exc)
            error = str(exc) or type(exc).__name__

        if build_id and error:
            logger.error("init repository %s/%s: %s", project_name, project_version, error)
            await buildlog(build_id, f"E: {error}\n")
            await self._finish_build(build_id, False)
            return

        if len(trigger_builds) > 0:
            targets = [f"{project_name}/{project_version}"]
            with Session() as session:
                builds = session.query(Build).filter(Build.id.in_(trigger_builds)).all()
                for build in builds:
                    await scheduler.build(build.id, build.sourcerepository_id, f"v{build.version}", "", targets, False)
            if build_id:
                await buildlog(build_id, "I: started %d rebuilds, they are built and published as separate builds\n"
                               % len(builds))

        if build_id:
            await buildlog(build_id, "I: projectversion %s/%s created\n" % (project_name, project_version))
            await self._finish_build(build_id, True)

    async def _snapshot_repository(self, args):
        basemirror_name = args[0]
        basemirror_version = args[1]
        project_name = args[2]
        project_version = args[3]
        architectures = args[4]
        snapshot_name = args[5]
        new_projectversion_id = args[6]
        latest_debbuilds_ids = args[7]
        packages = []
        copybuilds = []
        buildlogs = []
        with Session() as session:
            builds = session.query(Build).filter(Build.id.in_(latest_debbuilds_ids)).all()

            pkgbuilds = []
            for build in builds:
                copybuilds.append(build)
                pkgbuilds.append(build)
                if build.parent not in pkgbuilds:  # add source package
                    pkgbuilds.append(build.parent)

            for build in pkgbuilds:
                for deb in build.debianpackages:
                    arch = deb.suffix
                    if build.buildtype == "source":
                        arch = "source"
                    packages.append((deb.name, build.version, arch))

            # copy builds
            srcpackages = {}
            toppackages = {}

            def copybuild(build, parent_build_id):
                copy = Build(
                    version=build.version,
                    git_ref=build.git_ref,
                    ci_branch=build.ci_branch,
                    is_ci=build.is_ci,
                    sourcename=build.sourcename,
                    buildstate=build.buildstate,
                    buildtype=build.buildtype,
                    title=build.title,
                    parent_id=parent_build_id,
                    sourcerepository_id=build.sourcerepository_id,
                    maintainer_id=build.maintainer_id,
                    architecture=build.architecture,
                    createdstamp=build.createdstamp,
                    startstamp=build.startstamp,
                    endstamp=build.endstamp,
                    snapshotbuild_id=build.id,
                    debianpackages=build.debianpackages
                )
                if copy.buildtype == "deb":
                    copy.projectversion_id = new_projectversion_id
                if copy.buildtype == "source":
                    copy.projectversions = array2db([str(new_projectversion_id)])
                session.add(copy)
                session.commit()
                return copy

            for build in copybuilds:
                if build.parent.id not in srcpackages.values():
                    if build.parent.parent.id not in toppackages.values():
                        # create new top build
                        newbuild = copybuild(build.parent.parent, None)
                        toppackages[build.parent.parent.id] = newbuild.id
                        buildlogs.append((build.parent.parent.id, newbuild.id))

                    # create new src build
                    newbuild = copybuild(build.parent, toppackages[build.parent.parent_id])
                    srcpackages[build.parent.id] = newbuild.id
                    buildlogs.append((build.parent.id, newbuild.id))
                newbuild = copybuild(build, srcpackages[build.parent_id])
                buildlogs.append((build.id, newbuild.id))

        await DebianRepository(basemirror_name, basemirror_version, project_name,
                               project_version, architectures).snapshot(snapshot_name, packages)

        def copy_buildout():
            # copy build logs
            buildout_path = Configuration().working_dir + "/buildout"
            for old, new in buildlogs:
                try:
                    mkdir(buildout_path + "/%d" % new)
                    copy2(buildout_path + "/%d/build.log" % old, buildout_path + "/%d/build.log" % new)
                except Exception as exc:
                    logger.exception(exc)

        loop = asyncio.get_event_loop()
        await loop.run_in_executor(self.threadexc, copy_buildout)

    async def _delete_repository(self, args):
        projectversion_id = args[0]
        delete_build_id = args[1]

        async def log(msg):
            await buildlog(delete_build_id, msg)

        try:
            await self._delete_repository_do(projectversion_id, log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the projectversion failed: %s\n" % (str(exc) or type(exc).__name__))
            await self._finish_build(delete_build_id, False)
            return
        await self._finish_build(delete_build_id, True)

    async def _delete_repository_do(self, projectversion_id, log):
        basemirror_name = None
        basemirror_version = None
        project_name = None
        project_version = None
        architectures = None
        publish_s3 = None

        build_ids = []
        with Session() as db:
            # remember configuration
            projectversion = get_projectversion_byid(projectversion_id, db)
            if not projectversion:
                raise Exception("projectversion %d not found" % projectversion_id)

            basemirror_name = projectversion.basemirror.project.name
            basemirror_version = projectversion.basemirror.name
            project_name = projectversion.project.name
            project_version = projectversion.name
            architectures = db2array(projectversion.mirror_architectures)
            if projectversion.publish_s3:
                s3_endpoint = projectversion.s3_endpoint
                s3_path = projectversion.s3_path
                publish_s3 = f"{s3_endpoint}:{s3_path.replace('/', '_')}"  # on aptly, directory separatos is _ for publishing

            await log("I: deleting projectversion %s/%s (base mirror %s/%s)\n"
                      % (project_name, project_version, basemirror_name, basemirror_version))

            # delete deb builds and parents if needed
            todelete = []
            debbuilds = db.query(Build).filter(Build.projectversion_id == projectversion_id, Build.buildtype == "deb").all()
            for debbuild in debbuilds:
                todelete.append(debbuild)

            for debbuild in debbuilds:
                sourcebuild = None
                if debbuild.parent:
                    sourcebuild = debbuild.parent
                    for child in debbuild.parent.children:
                        if child.projectversion_id == projectversion_id:
                            continue
                        sourcebuild = None  # source build has childs belonging to a different projectversion
                if sourcebuild and sourcebuild not in todelete:
                    todelete.append(sourcebuild)

            def deletebuild(build):
                buildtasks = db.query(BuildTask).filter(BuildTask.build == build).all()
                for buildtask in buildtasks:
                    db.delete(buildtask)
                build_ids.append(build.id)
                db.delete(build)

            counts = {}
            for build in todelete:
                if build.buildtype == "source":
                    topbuild = build.parent
                    deletebuild(build)
                    counts["source"] = counts.get("source", 0) + 1
                    if topbuild:
                        deletebuild(topbuild)
                        counts["build"] = counts.get("build", 0) + 1
                else:
                    deletebuild(build)
                    counts[build.buildtype] = counts.get(build.buildtype, 0) + 1
            await log("I: deleting %d deb, %d source and %d top builds (source builds of other projectversions are"
                      " kept)\n" % (counts.get("deb", 0), counts.get("source", 0), counts.get("build", 0)))

            # delete hooks
            todelete = []
            sourepovers = db.query(SouRepProVer).filter(SouRepProVer.projectversion_id == projectversion_id).all()
            for sourcerepositoryprojectversion in sourepovers:
                todelete.append(sourcerepositoryprojectversion)

            db.commit()

            for d in todelete:
                db.delete(d)
            await log("I: removing %d source repositories from the projectversion\n" % len(todelete))

            # delete references from copies and snapshots
            relatives = db.query(ProjectVersion).filter(ProjectVersion.baseprojectversion_id == projectversion_id).all()
            for relative in relatives:
                relative.baseprojectversion_id = None
            if relatives:
                await log("I: unlinking copies and snapshots: %s\n"
                          % ", ".join("%s/%s" % (r.project.name, r.name) for r in relatives))

            db.commit()

            # delete projectversion
            db.delete(projectversion)
            db.commit()
            await log("I: deleted projectversion %s/%s from the database\n" % (project_name, project_version))

        # move to model build
        def remove_buildout():
            for build_id in build_ids:
                buildout = "/var/lib/molior/buildout/%d" % build_id
                try:
                    rmtree(buildout)
                except Exception:
                    pass
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(self.threadexc, remove_buildout)
        await log("I: removed the build output of %d builds\n" % len(build_ids))

        await DebianRepository(basemirror_name, basemirror_version, project_name, project_version,
                               architectures, publish_s3=publish_s3).delete(log=log)
        await log("I: projectversion %s/%s deleted\n" % (project_name, project_version))

    async def _cleanup(self, args):
        # args: [] for the weekly job (settings cleanup_active, cleanup_dryrun), {"dryrun": bool, "user": str} for a
        # run started on the admin page ("Cleanup Now", also when the weekly job is not active or in maintenance mode)
        manual = args if isinstance(args, dict) else None
        if manual:
            dryrun = manual.get("dryrun", True) is not False
        else:
            with Session() as session:
                # the weekly job does not run in maintenance mode, silently
                if maintenance_active(session):
                    return
                active = session.query(MetaData).filter_by(name="cleanup_active").first()
                if not active or active.value.lower() != "true":
                    logger.info("cleanup job disabled, skipping the run")
                    return

                # missing or anything but "false": dry run (safe default)
                dryrun = session.query(MetaData).filter_by(name="cleanup_dryrun").first()
                dryrun = not dryrun or dryrun.value.lower() != "false"

        if not dryrun:
            with Session() as session:
                mirrors = session.query(ProjectVersion).join(Project).filter(Project.is_mirror).all()
                for mirror in mirrors:
                    if mirror.mirror_state in ["updating", "publishing"]:
                        # FIXME: postpone if mirroring is active
                        logger.error("aptly cleanup: cannot start, mirroring is active for mirror with id %d", mirror.id)
                        return

        logger.info("aptly worker: running weekly cleanup%s", " (dry run)" if dryrun else "")
        with Session() as session:
            cleanup_build = Build(
                version=None,
                git_ref=None,
                ci_branch=None,
                is_ci=False,
                sourcename="Cleanup",
                buildstate="scheduled",
                buildtype="cleanup",
                title="Cleanup (dry run)" if dryrun else "Cleanup",
                sourcerepository=None,
                maintainer=None,
            )
            session.add(cleanup_build)
            await cleanup_build.build_added()
            await cleanup_build.set_building()
            session.commit()
            cleanup_build_id = cleanup_build.id

        async def log(msg):
            # every line with the time: the plan and the aptly db cleanup can take long
            now = datetime.now().strftime("%H:%M:%S")
            lines = msg.splitlines(keepends=True)
            await buildlog(cleanup_build_id, "".join("%s %s" % (now, line) if line.strip() else line for line in lines))

        async def finish(ok):
            with Session() as session:
                build = session.query(Build).filter(Build.id == cleanup_build_id).first()
                if ok:
                    await build.set_successful()
                else:
                    await build.set_failed()
                session.commit()
            await self._log_done(cleanup_build_id, no_header_newline=False)

        loop = asyncio.get_event_loop()
        if manual:
            await log("I: started on the admin page by %s\n" % manual.get("user"))
        if dryrun:
            await log("I: dry run: nothing is deleted, the log lists what a run would delete\n")

        with Session() as session:
            cleanup_max = CLEANUP_MAX_DEFAULT
            t = session.query(MetaData).filter_by(name="cleanup_max").first()
            if t:
                cleanup_max = int(t.value)
        await log("I: computing the cleanup plan (at most %d versions)\n" % cleanup_max)

        # the plan reads many builds: in a thread, the other requests of molior are not blocked meanwhile
        def plan():
            with Session() as session:
                return cleanup_plan(session, datetime.now(timezone.utc), cleanup_max)

        try:
            plan = await loop.run_in_executor(self.threadexc, plan)
        except Exception as exc:
            logger.exception(exc)
            await log("E: computing the cleanup plan failed: %s\n" % exc)
            await finish(False)
            return
        build_ids, packages, deb_pvs = plan["build_ids"], plan["packages"], plan["deb_pvs"]

        for line in plan["lines"]:
            await log(line)

        # a manual run may skip aptly db cleanup (the weekly job always runs it)
        aptly_cleanup = not manual or manual.get("aptly_cleanup", True) is not False

        if dryrun:
            await log("I: dry run: %d build(s) would be deleted\n" % len(build_ids))
            if aptly_cleanup:
                await log("I: dry run: a run would end with aptly db cleanup (can take hours, other aptly tasks wait "
                          "meanwhile)\n")
            else:
                await log("I: dry run: a run would skip aptly db cleanup\n")
            await finish(True)
            logger.info("aptly worker: weekly cleanup dry run done, %d build(s) would be deleted", len(build_ids))
            return

        # remove the packages from the repositories; if this fails for a projectversion, its builds are kept
        failed_pvs = set()
        for pv_id, pkgs in packages.items():
            with Session() as session:
                pv = session.query(ProjectVersion).filter(ProjectVersion.id == pv_id).first()
                pv_name = f"{pv.project.name}/{pv.name}"
                publish_s3 = None
                if pv.publish_s3:
                    publish_s3 = f"{pv.s3_endpoint}:{pv.s3_path.replace('/', '_')}"
                repo = DebianRepository(pv.basemirror.project.name, pv.basemirror.name, pv.project.name, pv.name,
                                        db2array(pv.mirror_architectures), publish_s3=publish_s3)
            await log("I: %s: removing %d package(s)\n" % (pv_name, len(pkgs)))
            try:
                if not await repo.remove_packages(pkgs) or not await repo.republish():
                    raise Exception("removing the packages failed")
            except Exception as exc:
                logger.exception(exc)
                failed_pvs.add(pv_id)
                await log("E: %s: %s, its builds are kept\n" % (pv_name, exc))

        def delete_builds():
            ids = build_ids
            with Session() as session:
                if failed_pvs:
                    debs = session.query(Build).filter(Build.id.in_(
                        [deb_id for deb_id, pv_id in deb_pvs.items() if pv_id not in failed_pvs])).all()
                    ids, _ = retention_delete(debs)
                for build_id in ids:
                    rmtree("/var/lib/molior/buildout/%d" % build_id, ignore_errors=True)
                for build_id in ids:
                    build = session.query(Build).filter(Build.id == build_id).first()
                    if not build:
                        continue
                    build.debianpackages = []
                    if build.buildtask:
                        session.delete(build.buildtask)
                    session.delete(build)
                session.commit()
            return ids

        try:
            build_ids = await loop.run_in_executor(self.threadexc, delete_builds)
            await log("I: deleted %d build(s)\n" % len(build_ids))
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the builds failed: %s\n" % exc)
            failed_pvs.add(None)

        if not aptly_cleanup:
            await log("I: aptly db cleanup skipped (started without it), the files of the removed packages stay in "
                      "the aptly pool until the next aptly db cleanup\n")
            await finish(not failed_pvs)
            logger.info("aptly worker: cleanup done without aptly db cleanup, %d build(s) deleted", len(build_ids))
            return

        # after the deletes: removes the files that are not used any more from the aptly pool
        await log("I: aptly db cleanup started at %s, it can take hours: publishing, mirror updates and the other "
                  "aptly tasks wait until it ends\n" % datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))
        start = time.monotonic()
        try:
            ok = await get_aptly_connection().cleanup(log=log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: aptly db cleanup failed: %s\n" % exc)
            ok = False
        duration = timedelta(seconds=int(time.monotonic() - start))
        if ok:
            await log("I: aptly db cleanup done after %s\n" % duration)
        else:
            await log("E: aptly db cleanup failed after %s\n" % duration)
            failed_pvs.add(None)

        await finish(not failed_pvs)
        logger.info("aptly worker: weekly cleanup done, %d build(s) deleted", len(build_ids))

    async def _delete_mirror(self, args):
        # [mirror id] or [mirror id, build id] (the build "Delete Mirror")
        mirror_id = args[0]
        build_id = args[1] if len(args) > 1 else None
        aptly = get_aptly_connection()

        async def log(msg):
            if build_id:
                await buildlog(build_id, msg)

        try:
            await self._delete_mirror_do(aptly, mirror_id, log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the mirror failed: %s\n" % (str(exc) or type(exc).__name__))
            await self._finish_build(build_id, False)
            return
        await self._finish_build(build_id, True)

    async def _finish_build(self, build_id, ok):
        """Sets a build without parent (delete jobs) successful or failed and closes its log."""
        if not build_id:
            return
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("aptly worker: build %d not found", build_id)
                return
            if ok:
                await build.set_successful()
            else:
                await build.set_failed()
            session.commit()
        await self._log_done(build_id, no_header_newline=False)

    async def _delete_mirror_do(self, aptly, mirror_id, log):
        base_mirror = ""
        base_mirror_version = ""
        is_basemirror = False
        with Session() as session:
            mirror = session.query(ProjectVersion).join(Project).filter(ProjectVersion.id == mirror_id,
                                                                        Project.is_mirror.is_(True)).first()
            if not mirror:
                raise Exception("mirror with id %d not found" % mirror_id)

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
            mirror = session.query(ProjectVersion).join(Project).filter(ProjectVersion.id == mirror_id,
                                                                        Project.is_mirror.is_(True)).first()
            if not mirror:
                raise Exception("mirror with id %d not found" % mirror_id)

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

    async def _delete_build(self, args):
        build_id = args[0]
        logger.info("aptly worker: deleting build %d" % build_id)

        build_ids = [build_id]
        to_delete = {}
        publish_names = []
        with Session() as session:
            topbuild = session.query(Build).filter(Build.id == build_id).first()
            if not topbuild:
                logger.error("aptly worker: build %d not found" % build_id)
                return

            dist = "stable"
            if topbuild.is_ci:
                dist = "unstable"

            srcpkgs = []
            debpkgs = []
            for src in topbuild.children:
                build_ids.append(src.id)
                srcpkgs.append(src)
                for deb in src.children:
                    build_ids.append(deb.id)
                    debpkgs.append(deb)

            projectversions = {}
            for src in srcpkgs:
                if src.projectversions is None or len(src.projectversions) == 0:
                    continue
                if src.buildstate != "successful":
                    continue
                for f in src.debianpackages:
                    for projectversion_id in src.projectversions:
                        projectversion = get_projectversion_byid(projectversion_id, session)
                        if not projectversion:
                            logger.error("delete build: projectversion %d not found" % projectversion_id)
                            continue

                        # FIXME: only delete srcpkg if no other same build (repo, version, projectversion) has
                        # successful build in different arch

                        repo_name = "%s-%s-%s-%s-%s" % (projectversion.basemirror.project.name, projectversion.basemirror.name,
                                                        projectversion.project.name, projectversion.name, dist)
                        publish_name = "{}_{}_repos_{}_{}".format(projectversion.basemirror.project.name,
                                                                  projectversion.basemirror.name, projectversion.project.name,
                                                                  projectversion.name)
                        if projectversion_id not in projectversions:
                            publish_s3 = None
                            if projectversion.publish_s3:
                                s3_endpoint = projectversion.s3_endpoint
                                s3_path = projectversion.s3_path
                                # on aptly, directory separatos is _ for publishing
                                publish_s3 = f"{s3_endpoint}:{s3_path.replace('/', '_')}"
                            projectversions[projectversion_id] = (repo_name, publish_name,
                                                                  db2array(projectversion.mirror_architectures),
                                                                  publish_s3)
                        if publish_name not in publish_names:
                            publish_names.append(publish_name)
                        if repo_name not in to_delete:
                            to_delete[repo_name] = []
                        to_delete[repo_name].append((f.name, src.version, "source"))

            for deb in debpkgs:
                if deb.buildstate != "successful":  # only successful deb builds have packages to delete
                    continue
                for f in deb.debianpackages:
                    projectversion = deb.projectversion
                    repo_name = "%s-%s-%s-%s-%s" % (projectversion.basemirror.project.name, projectversion.basemirror.name,
                                                    projectversion.project.name, projectversion.name, dist)
                    if repo_name not in to_delete:
                        to_delete[repo_name] = []
                    to_delete[repo_name].append((f.name, deb.version, f.suffix))

        aptly = get_aptly_connection()
        aptly_delete = {}
        for repo_name in to_delete:
            for package in to_delete[repo_name]:
                # logger.error("delete %s %s" % (repo_name, pkgname))
                pkgs = await aptly.repo_packages_get(repo_name, "%s (= %s) {%s}" % (package[0],   # package name
                                                                                    package[1],   # version
                                                                                    package[2]))  # arch
                if repo_name not in aptly_delete:
                    aptly_delete[repo_name] = []
                aptly_delete[repo_name].extend(pkgs)

        for repo_name in aptly_delete:
            logger.info("aptly_delete")
            logger.info(aptly_delete[repo_name])
            task_id = await aptly.repo_packages_delete(repo_name, aptly_delete[repo_name])
            await aptly.wait_task(task_id)

        for pv in projectversions:
            await aptly.republish(dist, projectversions[pv][2], projectversions[pv][0],
                                  projectversions[pv][1], publish_s3=projectversions[pv][3])

        def remove_buildout():
            for build_id in build_ids:
                buildout = "/var/lib/molior/buildout/%d" % build_id
                try:
                    rmtree(buildout)
                except Exception:
                    pass
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(self.threadexc, remove_buildout)

        with Session() as session:
            top = session.query(Build).filter(Build.id == build_id).first()
            if not top:
                logger.error("aptly worker: build %d not found" % build_id)
                return

            to_delete = []
            for src in top.children:
                for deb in src.children:
                    to_delete.append(deb)
                to_delete.append(src)
            to_delete.append(top)

            for build in to_delete:
                build.debianpackages = []
                if build.buildtask:
                    session.delete(build.buildtask)
                session.delete(build)
            session.commit()

        logger.info("aptly worker: build %d deleted" % build_id)

    async def _abort(self, args):
        """
        Aborts a top build: [build id] on user request, or [build id, reason] for a build waiting on a failed build
        order dependency (abort_waiting_builds).
        """
        logger.debug("worker: got abort build task")
        build_id = args[0]
        reason = args[1] if len(args) > 1 else "E: aborting build on user request\n"

        with Session() as session:
            topbuild = session.query(Build).filter(Build.id == build_id).first()
            if not topbuild:
                logger.error("aptly worker: build %d not found" % build_id)
                return

            if len(topbuild.children) != 1:
                logger.error("aptly worker: no source build found for %d" % build_id)
                return

            srcbuild = topbuild.children[0]
            if len(args) > 1 and not any(deb.buildstate in ["needs_build", "scheduled"] for deb in srcbuild.children):
                logger.info("aptly worker: build %d does not wait any more, not aborted", build_id)
                return

            await buildlog(build_id, reason)

            # a source package waiting for its publish is not published
            if srcbuild.buildstate == "needs_publish":
                await srcbuild.set_publish_failed()

            for deb in srcbuild.children:
                # abort on build node
                if deb.buildstate in ["building", "scheduled"]:
                    await scheduler.abort_build_job(deb.id)

                if deb.buildstate in ["new", "needs_build", "scheduled"]:
                    await deb.set_failed()

                # a build waiting for its publish is not published
                if deb.buildstate == "needs_publish":
                    await deb.set_publish_failed()

                if deb.buildtask:
                    session.delete(deb.buildtask)

            await topbuild.set_failed()
            session.commit()

    async def _abort_projectversion(self, args):
        """Abort all unfinished builds of a projectversion (admin action)."""
        projectversion_id = args[0]
        logger.info("aptly worker: aborting all builds of projectversion %d", projectversion_id)

        with Session() as session:
            debs = session.query(Build).filter(
                Build.projectversion_id == projectversion_id,
                Build.buildtype == "deb",
                Build.buildstate.in_(["new", "needs_build", "scheduled", "building", "needs_publish", "publishing"]),
            ).all()
            for deb in debs:
                if deb.buildstate in ["building", "scheduled"]:
                    await scheduler.abort_build_job(deb.id)
                if deb.buildtask:
                    session.delete(deb.buildtask)
                topbuild = deb.parent.parent if deb.parent else None
                if topbuild:
                    await topbuild.log("E: aborting build on user request\n")
                if deb.buildstate == "needs_publish":
                    await deb.set_publish_failed()  # it is built, only the publish is aborted
                else:
                    await deb.set_failed()
                session.commit()

            # source builds only belonging to this projectversion
            # (a source build which is building runs inside molior and cannot be aborted)
            sources = session.query(Build).filter(
                Build.buildtype == "source",
                text("build.projectversions = ARRAY[%d]" % int(projectversion_id)),
                Build.buildstate.in_(["new", "needs_build", "needs_publish", "publishing"]),
            ).all()
            for source in sources:
                if source.parent:
                    await source.parent.log("E: aborting build on user request\n")
                if source.buildstate == "needs_publish":
                    await source.set_publish_failed()
                else:
                    await source.set_failed()
                session.commit()

            building = session.query(Build).filter(
                Build.buildtype == "source",
                text("build.projectversions = ARRAY[%d]" % int(projectversion_id)),
                Build.buildstate == "building",
            ).count()
            logger.info("aptly worker: aborted %d deb and %d source builds, %d source builds still building",
                        len(debs), len(sources), building)

    async def _remove_s3(self, args):
        projectversion_id = args[0]
        s3_endpoint = args[1]
        s3_path = args[2]

        with Session() as db:
            projectversion = get_projectversion_byid(projectversion_id, db)
            if not projectversion:
                logger.error("remove s3 projectversion: projectversion %d not found" % projectversion_id)
                return

        publish_s3 = f"{s3_endpoint}:{s3_path.replace('/', '_')}"  # on aptly, directory separatos is _ for publishing
        logger.info(f"aptly worker: Deleting S3 endpoint {publish_s3}")
        aptly = get_aptly_connection()
        try:
            task_id = await aptly.publish_drop(f"s3:{publish_s3}", "stable")
            if not await aptly.wait_task(task_id):
                logger.error(f"Error deleting S3 endpoint {publish_s3}")
        except Exception:
            logger.error(f"Error deleting S3 endpoint {publish_s3}")

    async def _publish_s3(self, args):
        projectversion_id = args[0]

        with Session() as db:
            projectversion = get_projectversion_byid(projectversion_id, db)
            if not projectversion:
                logger.error("remove s3 projectversion: projectversion %d not found" % projectversion_id)
                return
            s3_endpoint = projectversion.s3_endpoint
            s3_path = projectversion.s3_path
            publish_name = "{}_{}_repos_{}_{}".format(projectversion.basemirror.project.name,
                                                      projectversion.basemirror.name, projectversion.project.name,
                                                      projectversion.name)
            archs = db2array(projectversion.mirror_architectures)

        publish_s3 = f"{s3_endpoint}:{s3_path.replace('/', '_')}"  # on aptly, directory separatos is _ for publishing
        aptly = get_aptly_connection()
        snapshot_name = get_snapshot_name(publish_name, "stable", temporary=False)
        logger.info(f"Publishing to S3 endpoint {publish_s3} snapshot {snapshot_name} {archs}")
        task_id = await aptly.snapshot_publish(snapshot_name, "main", archs, "stable", f"s3:{publish_s3}")
        if not await aptly.wait_task(task_id):
            logger.error(f"Error publishing to S3 endpoint {publish_s3}")

    # the handlers of the queued tasks: name -> method
    HANDLERS = {
        "src_publish": "_src_publish",
        "publish": "_publish",
        "init_mirror": "_init_mirror",
        "update_mirror": "_update_mirror",
        "init_repository": "_init_repository",
        "snapshot_repository": "_snapshot_repository",
        "delete_repository": "_delete_repository",
        "delete_mirror": "_delete_mirror",
        "delete_build": "_delete_build",
        "abort": "_abort",
        "abort_projectversion": "_abort_projectversion",
        "remove_s3": "_remove_s3",
        "publish_s3": "_publish_s3",
        "cleanup": "_cleanup",
    }

    def task_for(self, msg):
        """Returns the AptlyTask for a message of the aptly queue ({name: args}), None if it is unknown."""
        for name, args in msg.items():
            if name not in self.HANDLERS or not (args or (name == "cleanup" and args == [])):
                continue
            handler = getattr(self, self.HANDLERS[name])

            async def run(handler=handler, args=args):
                await handler(args)

            if name == "cleanup":
                return AptlyTask(name, run, exclusive=True)
            try:
                resources = self.resources(name, args)
            except Exception as exc:
                # not known which projectversions it touches: it runs alone
                logger.warning("aptly worker: resources of %s %s not found (%s), the task runs alone",
                               name, args, exc)
                return AptlyTask(name, run, exclusive=True)
            # a mirror update waits for the download on aptly, which can take hours
            return AptlyTask(name, run, resources, background=name == "update_mirror")
        return None

    def resources(self, name, args):
        """The resources of a task: "pv:<id>" for a projectversion, "mirror:<id>" for a mirror."""
        if name in ("init_mirror", "update_mirror", "delete_mirror"):
            return {"mirror:%d" % args[0]}
        if name in ("delete_repository", "abort_projectversion", "publish_s3", "remove_s3"):
            return {"pv:%d" % args[0]}
        with Session() as session:
            if name in ("src_publish", "publish", "delete_build", "abort"):
                build = session.query(Build).filter(Build.id == args[0]).first()
                return {"pv:%d" % pv_id for pv_id in build_projectversions(build)}
            if name == "init_repository":
                return {"pv:%d" % projectversion_id(session, args[2], args[3])}
            if name == "snapshot_repository":
                return {"pv:%d" % projectversion_id(session, args[2], args[3]), "pv:%d" % args[6]}
        return set()

    async def run(self):
        """
        Runs the tasks of the aptly queue with the dispatcher (molior.yml max_parallel_aptly_tasks in parallel).
        """
        max_parallel = Configuration().max_parallel_aptly_tasks
        if type(max_parallel) is not int or max_parallel <= 0:
            max_parallel = MAX_PARALLEL_DEFAULT
        logger.info("aptly worker: at most %d tasks in parallel", max_parallel)
        dispatcher = AptlyDispatcher(max_parallel)

        try:
            finalizing = {}
            try:
                finalizing = await startup_mirror()
            except Exception as exc:
                logger.exception(exc)
            for mirror_id, future in finalizing.items():
                async def finalize(future=future):
                    await future
                dispatcher.submit(AptlyTask("finalize_mirror", finalize, {"mirror:%d" % mirror_id}, background=True))

            while True:
                try:
                    msg = await dequeue_aptly()
                    if msg is None:
                        break
                    task = self.task_for(msg)
                    if not task:
                        logger.error("aptly worker got unknown task %s", str(msg))
                        continue
                    dispatcher.submit(task)
                except Exception as exc:
                    logger.exception(exc)
        finally:
            await dispatcher.stop()

        logger.info("aptly task terminated")


def build_projectversions(build):
    """The ids of the projectversions a build (top, source or deb build) is published in, none if build is None."""
    pv_ids = set()
    if not build:
        return pv_ids
    builds = [build]
    while builds:
        build = builds.pop()
        if build.projectversion_id:
            pv_ids.add(build.projectversion_id)
        projectversions = build.projectversions
        if isinstance(projectversions, str):
            projectversions = db2array(projectversions)
        pv_ids.update(int(pv_id) for pv_id in projectversions or [])
        if build.buildtype in ("build", "source"):
            builds.extend(build.children)
    return pv_ids


def projectversion_id(session, project_name, project_version):
    """The id of a projectversion (not a mirror), raises if it does not exist."""
    pv = session.query(ProjectVersion).join(Project).filter(
        func.lower(Project.name) == project_name.lower(),
        func.lower(ProjectVersion.name) == project_version.lower(),
        Project.is_mirror.is_(False)).first()
    if not pv:
        raise Exception("projectversion %s/%s not found" % (project_name, project_version))
    return pv.id
