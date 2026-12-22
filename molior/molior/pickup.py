"""
The pickup of the task worker: starts the work that waits in the database, nothing waits in memory.

- source builds in needs_build (their top build is building): when a source build slot is free and the repository
  is ready; the projectversions take turns, within one the builds with the most builds waiting for them (directly
  or through other builds) first
- top builds in new (not prepared yet): when their repository is ready
- build environments (chroot builds in scheduled): when a build environment slot is free

The pickup takes a repository (busy) for the git work of a preparation or a source build, the work frees it and runs
the pickup again. It runs in the task worker (one task at a time, so a build is not started twice) and is queued
(scheduler.pickup) when a top build is created or retried, when a clone, a preparation, a source build, a build
environment or a merge ends, at each scheduler run and at the start of the server.
"""
import asyncio

from itertools import count

from ..logger import logger
from ..tools import db2array
from ..ops import get_latest_tag, find_buildorder_repo, pending_waiters, count_waiters
from ..ops import PrepareBuilds, BuildPreparationState, CreateBuilds, BuildSourcePackage, CreateBuildEnv
from .configuration import Configuration
from .queues import buildlog
from .scheduler import scheduler

from ..model.database import Session
from ..model.build import Build
from ..model.chroot import Chroot
from ..model.sourcerepository import SourceRepository


def limit(value):
    """A max_parallel_* setting: a positive int, or None (0, unset or no int: no limit)."""
    if type(value) is not int or value <= 0:
        return None
    return value


async def pickup(session):
    """One pickup run: source builds, then top builds, then build environments."""
    await pickup_source_builds(session)
    await pickup_top_builds(session)
    await pickup_build_envs(session)


# top builds in their preparation (git checkout, build information, creating the builds), max_parallel_top_builds
preparing = set()

# projectversion id -> number of the pickup start of its last source build (the round robin of the source builds)
served = {}
starts = count(1)


def source_projectversion(build):
    """The projectversion of a source build for the round robin: the first one of its top build."""
    projectversions = db2array(build.projectversions) or db2array(build.parent.projectversions)
    return int(projectversions[0]) if projectversions else None


def source_priorities(session, builds):
    """The number of deb builds waiting for the repository of each source build (in its projectversion or one
    depending on it), directly or through other waiting builds (count_waiters): {build id: count}."""
    cache = {}

    def buildorder_repo(builddep, projectversion_ids):
        key = (builddep, tuple(projectversion_ids))
        if key not in cache:
            cache[key] = find_buildorder_repo(session, builddep, projectversion_ids)
        return cache[key]

    waiters = pending_waiters(session, buildorder_repo)
    all_archs = {}
    return {build.id: count_waiters(waiters.get((build.sourcerepository_id, source_projectversion(build)), ()),
                                    waiters, session, all_archs)
            for build in builds}


async def pickup_source_builds(session):
    """
    Starts the source builds in needs_build of running top builds. The projectversions take turns (the one whose
    last source build started longest ago first), within a projectversion the source build with the most deb builds
    waiting for it (directly or through other builds) first, then by id (the copy creates its top builds by
    priority).
    """
    max_parallel = limit(Configuration().max_parallel_source_builds)
    running = session.query(Build).filter(Build.buildtype == "source", Build.buildstate == "building").count()
    tops = session.query(Build.id).filter(Build.buildtype == "build", Build.buildstate == "building")
    builds = session.query(Build).filter(Build.buildtype == "source", Build.buildstate == "needs_build",
                                         Build.parent_id.in_(tops)).order_by(Build.id).all()
    builds = [build for build in builds if build.sourcerepository and build.sourcerepository.state == "ready"]
    free = max_parallel - running if max_parallel else len(builds)
    if free <= 0 or not builds:
        return
    priorities = source_priorities(session, builds) if len(builds) > free else {}
    waiting = {}
    for build in builds:
        waiting.setdefault(source_projectversion(build), []).append(build)
    for pv_builds in waiting.values():
        pv_builds.sort(key=lambda b: (-priorities.get(b.id, 0), b.id))

    taken = set()  # repositories (a repository builds one source at a time)
    while free > 0 and waiting:
        projectversion = min(waiting, key=lambda pv: (served.get(pv, 0), waiting[pv][0].id))
        pv_builds = waiting[projectversion]
        build = next((b for b in pv_builds if b.sourcerepository_id not in taken), None)
        if build is None:
            del waiting[projectversion]
            continue
        pv_builds.remove(build)
        if not pv_builds:
            del waiting[projectversion]
        repo = build.sourcerepository
        taken.add(repo.id)
        served[projectversion] = next(starts)
        repo.set_busy()
        await build.set_building()
        session.commit()
        free -= 1
        asyncio.ensure_future(run_source_build(build.id, repo.id))


async def pickup_top_builds(session):
    """
    Starts the preparation of the top builds in new (no source build yet), in id order, one per repository, at most
    max_parallel_top_builds at the same time (the others stay new; a preparation runs the pickup when it ends).
    """
    max_parallel = limit(Configuration().max_parallel_top_builds)
    has_children = session.query(Build.parent_id).filter(Build.parent_id.isnot(None))
    builds = session.query(Build).filter(Build.buildtype == "build", Build.buildstate == "new",
                                         Build.sourcerepository_id.isnot(None),
                                         Build.id.notin_(has_children)).order_by(Build.id).all()
    taken = set()
    for build in builds:
        if build.id in scheduler.retry_wait:
            continue
        repo = build.sourcerepository
        if repo.id in taken:
            continue
        if repo.state == "error":
            await build.log("E: git repo is in error state\n")
            await build.set_failed()
            await build.logdone()
            session.commit()
            continue
        if repo.state != "ready":  # new or cloning (the clone runs the pickup), busy (the work runs it)
            continue
        if max_parallel and len(preparing) >= max_parallel:
            break
        taken.add(repo.id)
        repo.set_busy()
        await build.set_building()
        session.commit()
        preparing.add(build.id)
        asyncio.ensure_future(prepare_build(build.id, repo.id))


async def pickup_build_envs(session):
    """Starts the build environments (chroot builds in scheduled), in id order."""
    max_parallel = limit(Configuration().max_parallel_chroots)
    running = session.query(Build).filter(Build.buildtype == "chroot",
                                          Build.buildstate.in_(["building", "needs_publish", "publishing"])).count()
    builds = session.query(Build).filter(Build.buildtype == "chroot",
                                         Build.buildstate == "scheduled").order_by(Build.id).all()
    for build in builds:
        if max_parallel and running >= max_parallel:
            break
        chroot = session.query(Chroot).filter(Chroot.build_id == build.id).first()
        if not chroot:
            logger.error("pickup: no build environment entry for chroot build %d", build.id)
            await build.log("E: no build environment entry found\n")
            await build.set_failed()
            await build.logdone()
            session.commit()
            continue
        await build.set_building()
        session.commit()
        running += 1
        args = (chroot.id, build.id, chroot.basemirror.mirror_distribution, chroot.basemirror.project.name,
                chroot.basemirror.name, chroot.architecture, chroot.basemirror.mirror_components,
                chroot.get_mirror_url(), chroot.get_mirror_keys())
        asyncio.ensure_future(run_build_env(args))


def free_repo(repo_id):
    with Session() as session:
        repo = session.query(SourceRepository).filter(SourceRepository.id == repo_id).first()
        if repo and repo.state == "busy":
            repo.set_ready()
            session.commit()


async def run_source_build(build_id, repo_id):
    """Builds (or downloads) the source package, frees the repository, runs the pickup."""
    try:
        await BuildSourcePackage(build_id)
    except Exception as exc:
        logger.exception(exc)
    finally:
        free_repo(repo_id)
        await scheduler.pickup()


async def run_build_env(args):
    """Creates a build environment, runs the pickup (a build environment slot is free)."""
    try:
        await CreateBuildEnv(*args)
    except Exception as exc:
        logger.exception(exc)
    finally:
        await scheduler.pickup()


def error_text(exc):
    """The message of an exception for the build log, without the SQL statement and the link of SQLAlchemy errors."""
    lines = [line for line in str(exc).splitlines()
             if line.strip() and not line.startswith(("[SQL:", "[parameters:", "(Background on this error"))]
    return " ".join(line.strip() for line in lines) or type(exc).__name__


async def prepare_build(build_id, repo_id):
    """Prepares a top build (latest tag, checkout, build information, creates the builds), frees the repository and
    runs the pickup."""
    retry = False
    try:
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            repo = session.query(SourceRepository).filter(SourceRepository.id == repo_id).first()
            if build and repo:
                retry = await prepare(session, build, repo)
    except Exception as exc:
        logger.exception(exc)
        # by build id (no database): the error may be that the database is not reachable
        await buildlog(build_id, "E: error preparing build: {}\n".format(error_text(exc)))
        try:
            with Session() as session:
                build = session.query(Build).filter(Build.id == build_id).first()
                if build and build.buildstate == "building" and not build.children:
                    await build.set_failed()
                    await build.logdone()
                    session.commit()
        except Exception as exc2:
            logger.exception(exc2)
    finally:
        preparing.discard(build_id)
        free_repo(repo_id)
        await scheduler.pickup(clear_retry=not retry)


async def prepare(session, build, repo):
    """Returns True if the build has to wait for a running build of the same version (RETRY)."""
    git_ref = build.git_ref
    targets = db2array(build.targets)
    if not git_ref:
        await build.log("I: fetching git tags\n")
        build_id = build.id
        src_path = repo.src_path
        session.commit()  # no transaction (database connection) open during the git commands
        latest_tag = None
        try:
            latest_tag = await get_latest_tag(src_path, build_id)  # does a git fetch
        except Exception as exc:
            logger.exception(exc)
            await build.log("E: Error getting git tags\n")
        else:
            if not latest_tag:
                logger.error("sourcerepository '%s' has no release tag", repo.url)
                await build.log("E: no git tags found\n")
        if not latest_tag:
            await build.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await build.logdone()
            await build.set_failed()
            session.commit()
            return False
        await build.log("\n")
        git_ref = str(latest_tag)
        build.git_ref = git_ref  # a RETRY prepares the same tag again
        session.commit()

    ret, info = await PrepareBuilds(session, build, repo, git_ref, build.ci_branch, targets, build.force_ci,
                                    build.force_release, build.force_version)
    if ret == BuildPreparationState.RETRY:
        logger.info("pickup: build %d waits for a running build of the same version", build.id)
        build.buildstate = "new"
        await build.build_changed()
        session.commit()
        scheduler.retry_wait.add(build.id)
        return True
    if ret == BuildPreparationState.ERROR:
        await build.log("E: error preparing build\n")
        await build.set_failed()
        await build.logdone()
        session.commit()
        return False
    if ret == BuildPreparationState.ALREADY_DONE:
        await build.log("I: build done by different build\n")
        await build.set_already_exists()
        await build.logdone()
        session.commit()
        return False

    with Session() as other:  # the abort commits in another session (a refresh would drop the changes of this one)
        state = other.query(Build.buildstate).filter(Build.id == build.id).scalar()
    if state != "building":
        logger.info("pickup: build %d was aborted during its preparation, no builds created", build.id)
        return False
    await CreateBuilds(session, build, repo, info, git_ref, build.ci_branch, targets, build.force_ci)
    return False
