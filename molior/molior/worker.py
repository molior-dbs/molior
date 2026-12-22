import asyncio
from dataclasses import dataclass
from datetime import datetime

from shutil import rmtree
from pathlib import Path


from ..giturl import parse_git_url, GitUrlError
from ..logger import logger
from ..ops import GitClone, GitChangeUrl, run_scheduler
from ..ops import scheduler_messages
from ..molior.backend import Backend
from ..molior.queues import dequeue_task
from ..molior.scheduler import scheduler

from ..model.database import Session
from ..model.build import Build
from ..model.buildtask import delete_buildtasks
from ..tools import get_local_tz
from ..model.chroot import Chroot
from ..model.sourcerepository import SourceRepository
from ..model.sourepprover import SouRepProVer
from .pickup import pickup


def has_pending_work(topbuild, resumed=()):
    """
    Returns True if a top level build has work which is continued after a start:
    a source build waiting for its build (needs_build, new: created by an older version) or its publish, a deb build
    which is waiting to be built or published, or a deb build whose build Job is followed again (resumed: their ids).
    """
    for source in topbuild.children:
        if source.buildstate in ["new", "needs_build", "needs_publish"]:
            return True
        for deb in source.children:
            if deb.buildstate in ["needs_build", "scheduled", "needs_publish"] or deb.id in resumed:
                return True
    return False


def build_jobs():
    """The build Jobs of the backend which are still there after a start: {build_id: Job name}, {} on errors."""
    try:
        return Backend().get_backend().build_jobs()
    except Exception as exc:
        logger.error("cleanup: cannot list the build Jobs, running builds are not continued: %s", exc)
        return {}


async def cleanup_builds():
    """
    Cleanup existing builds on startup.
    A deb build which was scheduled or building and whose build Job still exists keeps its state and its buildtask
    (the upload token of the build pod): the backend follows the Job again. Without a Job, a building deb fails and a
    scheduled one is built again. The Jobs of all other builds are deleted (a retry would get the same Job name).
    """

    jobs = build_jobs()
    resume = []  # (build_id, architecture, Job name, building)
    cleaned_up = False
    with Session() as session:
        debs = session.query(Build).filter(Build.buildstate.in_(["scheduled", "building"]),
                                           Build.buildtype == "deb").all()
        for build in debs:
            if build.id in jobs and build.buildtask:
                resume.append((build.id, build.architecture, jobs[build.id], build.buildstate == "building"))
        resumed = {build_id for build_id, *_ in resume}

        builds = session.query(Build).filter(Build.buildstate == "building").all()
        for build in builds:
            if build.buildtype == "mirror":
                # the aptly worker continues it if its tasks still run on aptly, or fails it (startup_mirror)
                continue
            if build.buildtype == "rerelease_projectversion":
                # its round: rerelease.finish_rounds ends it when its top builds have ended
                continue
            if build.id in resumed:
                continue
            if build.buildtype == "build" and has_pending_work(build, resumed):
                # its needs_build and needs_publish builds are queued by queue_pending_builds(),
                # its debs with a build Job are followed again
                continue
            await build.set_failed()
            delete_buildtasks(session, build.id)
            cleaned_up = True

        # "needs_publish" builds are kept on purpose, they are not lost: they stay in the DB and are queued
        # again by queue_pending_builds() (the aptly queue is in memory). Only an abort sets them to publish_failed.
        # "publishing" was interrupted by the restart: the result in aptly is unknown.
        builds = session.query(Build).filter(Build.buildstate == "publishing").all()
        for build in builds:
            if build.buildtype == "mirror":
                continue  # see above, startup_mirror
            logger.warning("cleanup: build %d was publishing at startup, setting publish_failed", build.id)
            await build.set_publish_failed()
            delete_buildtasks(session, build.id)
            cleaned_up = True

        builds = session.query(Build).filter(Build.buildstate == "scheduled", Build.buildtype == "deb").all()
        for build in builds:
            if build.id in resumed:
                continue
            await build.set_needs_build()
            cleaned_up = True

        builds = session.query(Build).filter(Build.buildstate == "needs_build", Build.buildtype == "chroot").all()
        for build in builds:
            await build.set_failed()
            cleaned_up = True

        # deb builds which wait for a failed source build (failed before the deb builds of a failed source build
        # stayed new and blocked the builds waiting for their repository)
        sources = {build.parent for build in session.query(Build).filter(Build.buildstate == "new",
                                                                         Build.buildtype == "deb").all()}
        for source in sources:
            if source and source.buildstate in ("build_failed", "publish_failed"):
                await source.fail_new_debs()
                cleaned_up = True

        if cleaned_up:
            session.commit()

    backend = Backend().get_backend()
    orphans = [job_name for build_id, job_name in jobs.items() if build_id not in resumed]
    if orphans:
        try:
            backend.delete_jobs(orphans)
        except Exception as exc:
            logger.error("cleanup: cannot delete the build Jobs %s: %s", orphans, exc)
    for build_id, arch, job_name, building in resume:
        logger.info("cleanup: build %d was %s, following its Job %s again", build_id,
                    "building" if building else "scheduled", job_name)
        await backend.resume(build_id, arch, job_name, building)


async def queue_pending_builds():
    """
    Queues the builds which wait for the (in memory) queues, which are empty after a start:
    publishes all builds in needs_publish (in id order, no age limit), sets the new source builds of running top
    builds to needs_build (created by an older version, which started them from memory), then runs the scheduler once
    (for the deb builds in needs_build and the scheduled ones which cleanup_builds set back to needs_build) and the
    pickup (source builds in needs_build, top builds in new, build environments in scheduled).
    """

    with Session() as session:
        builds = session.query(Build).filter(
            Build.buildstate == "needs_publish",
            Build.buildtype.in_(["source", "deb"])).order_by(Build.id).all()
        pending = [build.id for build in builds]
        # old new rows of failed top builds are not revived
        builds = session.query(Build).filter(Build.buildstate == "new", Build.buildtype == "source").all()
        sources = [build for build in builds if build.parent and build.parent.buildstate == "building"]
        for build in sources:
            await build.set_needs_build()
        if sources:
            session.commit()

    for build_id in pending:
        await scheduler.publish(build_id)
    logger.info("startup: queued %d builds waiting for publishing, %d source builds set to needs_build, running the "
                "scheduler and the pickup", len(pending), len(sources))
    await scheduler.schedule()


def cleanup_repos():
    """
    Cleanup existing repos on startup
    """

    with Session() as session:
        repos = session.query(SourceRepository).filter(SourceRepository.name.is_(None)).all()
        for repo in repos:
            try:
                repoinfo = parse_git_url(repo.url)
            except GitUrlError:
                logger.warning("error parsing git url: {}".format(repo.url))
                continue
            repo.name = repoinfo.name
        if repos:
            session.commit()

        repos = session.query(SourceRepository).filter(SourceRepository.state == "busy").all()
        for repo in repos:
            repo.state = "ready"
        if repos:
            session.commit()

        # the clone was interrupted: the pickup fails the waiting top builds, the clone can be started again
        repos = session.query(SourceRepository).filter(SourceRepository.state == "cloning").all()
        for repo in repos:
            repo.set_error()
        if repos:
            session.commit()


class Task:
    """
    A task of the task worker (the subclasses are dataclasses, their fields are the arguments). run(session) does the
    work, session: a database session for the task.
    """

    async def run(self, session):
        raise NotImplementedError


@dataclass
class CloneTask(Task):
    """Clones the git repository of a new source repository."""

    build_id: int
    repo_id: int

    async def run(self, session):

        build = session.query(Build).filter(Build.id == self.build_id).first()
        if not build:
            logger.error("clone: build %d not found", self.build_id)
            return

        repo = session.query(SourceRepository).filter(SourceRepository.id == self.repo_id).first()
        if not repo:
            logger.error("clone: repo %d not found", self.repo_id)
            return

        # cloning: set by the API in the same commit as the top build, so the pickup does not take it before
        if repo.state not in ("new", "error", "cloning"):
            logger.error("Repository with id '%d' not ready for clone, ignoring request", self.repo_id)
            return

        repo.set_cloning()
        session.commit()

        asyncio.ensure_future(self.clone(build.id, repo.id))

    async def clone(self, build_id, repo_id):
        """Clones, then runs the pickup: it prepares the top build (latest tag), or fails it if the clone failed."""
        try:
            await GitClone(build_id, repo_id)
        except Exception as exc:
            logger.exception(exc)
        finally:
            await scheduler.pickup()


@dataclass
class RebuildTask(Task):
    """
    Builds a failed build again (the retry API sets its new state first; oldstate: the state before).
    schedule: False if the caller runs the scheduler itself once at the end (bulk retries).
    """

    build_id: int
    oldstate: str
    schedule: bool = True

    async def run(self, session):
        build = session.query(Build).filter(Build.id == self.build_id).first()
        if not build:
            logger.error("rebuild: build %d not found", self.build_id)
            return

        ok = False
        if build.buildtype == "deb":
            if self.oldstate == "build_failed" or \
               self.oldstate == "publish_failed":
                ok = True
                buildout = "/var/lib/molior/buildout/%d" % self.build_id
                if Path(buildout).exists():
                    try:
                        rmtree(buildout)
                    except Exception as exc:
                        logger.exception(exc)
                await build.reset_log()
                scheduler_messages.pop(build.id, None)  # the scheduler messages go into the new log again

                await build.set_needs_build()
                session.commit()

                if self.schedule:
                    await scheduler.schedule()

        if build.buildtype == "source":
            if self.oldstate == "publish_failed":
                ok = True
                await build.set_needs_publish()
                session.commit()
                await build.parent.log("I: publishing source package\n")
                await scheduler.publish(build.id)
            elif self.oldstate == "build_failed":
                await build.reset_log()
                if build.sourcerepository.state == "error":
                    await build.log("E: git repo is in error state\n")
                    await build.set_failed()
                    await build.logdone()
                    session.commit()
                    return
                # the retry API has set needs_build: the pickup starts it when a slot and the repository are free,
                # it starts the source builds of running top builds only
                top = build.parent
                if top and top.buildstate != "building":
                    top.endstamp = None
                    await top.set_building()
                session.commit()
                ok = True
                await scheduler.pickup()

        if build.buildtype == "chroot":
            if self.oldstate in ("build_failed", "publish_failed", "successful"):
                await build.reset_log()
                ok = True
                now = get_local_tz().localize(datetime.now(), is_dst=None)
                build.startstamp = now
                build.endstamp = None
                chroot = session.query(Chroot).filter(Chroot.build_id == self.build_id).first()
                if chroot:
                    # the builds of the base mirror wait until the build environment is built again
                    chroot.ready = False
                    await chroot.basemirror.set_mirror_state("updating")
                    # the pickup starts it when a build environment slot is free
                    await build.set_scheduled()
                session.commit()
                await scheduler.pickup()

        if not ok:
            logger.warning("rebuilding {} build in state {} not supported".format(build.buildtype, self.oldstate))
            await build.log("rebuilding {} build in state {} not supported".format(build.buildtype, self.oldstate))
            await build.logdone()
            build.buildstate = self.oldstate
            await build.build_changed()
            session.commit()


@dataclass
class ScheduleTask(Task):
    """
    Runs the scheduler (run_scheduler): the deb builds which may start are sent to the build queue. Runs the pickup
    too: a scheduler run follows the end of builds and publishes (a top build waiting for a running build of the same
    version, RETRY, is prepared again).
    """

    async def run(self, session):
        asyncio.ensure_future(run_scheduler())
        await scheduler.pickup()


@dataclass
class PickupTask(Task):
    """Starts the work waiting in the database: source builds, top builds, build environments (pickup.py)."""

    async def run(self, session):
        scheduler.pickup_queued = False  # a pickup asked for from now on reads the database again
        await pickup(session)


@dataclass
class MergeDuplicateRepoTask(Task):
    """Merges a duplicate source repository (same url) into repository_id and deletes it."""

    repository_id: int
    duplicate_id: int

    async def run(self, session):
        original = session.query(SourceRepository).filter(SourceRepository.id == self.repository_id).first()
        if not original:
            logger.error("merge: repo %d not found", self.repository_id)
            return

        duplicate = session.query(SourceRepository).filter(SourceRepository.id == self.duplicate_id).first()
        if not duplicate:
            logger.error("merge: duplicate %d not found", self.duplicate_id)
            return

        if original.state == "error":
            logger.warning("worker: cannot merge with repo %d in error state", self.repository_id)
            return

        # the API answers 409 for a repository which is not ready, it can be taken until the task runs
        if original.state != "ready":
            logger.warning("worker: repo %d not ready, not merged", self.repository_id)
            return

        if duplicate.state != "ready" and duplicate.state != "error":  # merge duplicates in error state
            logger.warning("worker: repo %d not ready, not merged", self.duplicate_id)
            return

        original.set_busy()
        duplicate.set_busy()
        session.commit()

        builds = session.query(Build).filter(Build.sourcerepository_id == duplicate.id).all()
        for build in builds:
            build.sourcerepository_id = original.id

        # find all projectversions contaning duplicate
        sourepprovers = session.query(SouRepProVer).filter(
                SouRepProVer.sourcerepository_id == duplicate.id).all()
        for sourepprover in sourepprovers:
            # we check if original is in the projectversion already

            t = session.query(SouRepProVer).filter(
                SouRepProVer.sourcerepository_id == original.id,
                SouRepProVer.projectversion_id == sourepprover.projectversion_id).first()
            if t:
                # delete duplicate from projectversion
                session.flush()
                session.delete(sourepprover)
            else:
                # replace duplicate with original
                sourepprover.sourcerepository_id = original.id

        session.flush()
        session.delete(duplicate)
        original.set_ready()
        session.commit()

        try:
            rmtree("/var/lib/molior/repositories/%d" % self.duplicate_id)
        except Exception:
            logger.warning("Error deleting /var/lib/molior/repositories/%d" % self.duplicate_id)

        await scheduler.pickup()  # the builds of the duplicate wait for the original


@dataclass
class DeleteRepoTask(Task):
    """Deletes a source repository and its git checkout."""

    repository_id: int

    async def run(self, session):
        repo = session.query(SourceRepository).filter(SourceRepository.id == self.repository_id).first()
        if not repo:
            logger.error("delete repo: repo %d not found", self.repository_id)
            return

        if repo.state != "ready" and repo.state != "error":
            logger.warning("worker: repo %d not ready, not deleted", self.repository_id)
            return

        logger.info("worker: deleting repo %d", self.repository_id)
        session.delete(repo)
        session.commit()

        try:
            rmtree("/var/lib/molior/repositories/%d" % self.repository_id)
        except Exception as exc:
            logger.exception(exc)


@dataclass
class RepoChangeUrlTask(Task):
    """Changes the git url of a source repository."""

    repository_id: int
    url: str

    async def run(self, session):
        repo = session.query(SourceRepository).filter(SourceRepository.id == self.repository_id).first()
        if not repo:
            logger.error("repo_change_url: repo %d not found", self.repository_id)
            return

        if repo.state != "ready" and repo.state != "error":
            logger.warning("worker: repo %d not ready, url not changed", self.repository_id)
            return

        try:
            repoinfo = parse_git_url(self.url)
        except GitUrlError:
            logger.error("repo_change_url: invalid git self.url %s", self.url)
            return

        old_path = repo.src_path
        repo.url = self.url
        repo.name = repoinfo.name
        session.commit()
        await GitChangeUrl(old_path, repo.name, repo.url)


class Worker:
    """
    The task worker: cleans up and queues the pending builds at startup, then runs the tasks of the task queue one
    after the other.
    """

    async def run(self):
        """
        Run the worker task.
        """

        # Cleanup
        try:
            await cleanup_builds()
        except Exception as exc:
            logger.exception(exc)

        try:
            await queue_pending_builds()
        except Exception as exc:
            logger.exception(exc)

        try:
            cleanup_repos()
        except Exception as exc:
            logger.exception(exc)

        while True:
            try:
                task = await dequeue_task()
                if task is None:
                    break

                logger.debug("worker: got task %s", task)
                with Session() as session:
                    await task.run(session)

            except Exception as exc:
                logger.exception(exc)

        logger.info("worker terminated")
