import asyncio
from dataclasses import dataclass
from datetime import datetime

from shutil import rmtree
from pathlib import Path


from ..giturl import parse_git_url, GitUrlError
from ..logger import logger
from ..ops import GitClone, GitChangeUrl, get_latest_tag
from ..ops import PrepareBuilds, BuildPreparationState, CreateBuilds, BuildSourcePackage, CreateBuildEnv, run_scheduler
from ..ops import scheduler_messages
from ..molior.backend import Backend
from ..molior.configuration import Configuration
from ..molior.queues import enqueue_task, dequeue_task
from ..molior.scheduler import scheduler

from ..model.database import Session
from ..model.build import Build
from ..tools import get_local_tz
from ..model.chroot import Chroot
from ..model.sourcerepository import SourceRepository
from ..model.sourepprover import SouRepProVer


def has_pending_work(topbuild, resumed=()):
    """
    Returns True if a top level build has work which is continued after a start:
    a source build waiting for its build (new, retry) or its publish, a deb build which is waiting to be built or
    published, or a deb build whose build Job is followed again (resumed: their ids).
    """
    for source in topbuild.children:
        # new: created, not started yet (e.g. waiting for a source build slot)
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


_source_build_slots = None


def source_build_slots():
    """
    Returns the semaphore which limits the source builds running at the same time (they run inside
    molior: git, dpkg-buildpackage -S or a download), or None if there is no limit.
    Setting max_parallel_source_builds in molior.yml (0 or unset: no limit); read once, a change needs a restart.
    """
    global _source_build_slots
    if _source_build_slots is None:
        limit = Configuration().max_parallel_source_builds
        if type(limit) is not int or limit <= 0:
            return None
        logger.info("worker: at most %d source builds in parallel", limit)
        _source_build_slots = asyncio.Semaphore(limit)
    return _source_build_slots


async def run_source_build(build_id):
    """
    Runs BuildSourcePackage when a source build slot is free. While it waits the source build keeps its state
    (new or needs_build), so abort, a restart (queue_pending_builds) and the checks for a running source build see it.
    """
    slots = source_build_slots()
    if slots is None:
        await BuildSourcePackage(build_id)
        return

    def state():
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            return build.buildstate if build else None

    queued_state = state()
    if slots.locked():
        logger.info("worker: source build %d waits for a free source build slot", build_id)
    async with slots:
        current = state()
        if current != queued_state:
            # aborted (build_failed) or removed while waiting
            logger.info("worker: source build %d not started, state changed while waiting: %s -> %s",
                        build_id, queued_state, current)
            return
        await BuildSourcePackage(build_id)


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
            if build.id in resumed:
                continue
            if build.buildtype == "build" and has_pending_work(build, resumed):
                # its needs_build and needs_publish builds are queued by queue_pending_builds(),
                # its debs with a build Job are followed again
                continue
            await build.set_failed()
            if build.buildtask:
                session.delete(build.buildtask)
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
            if build.buildtask:
                session.delete(build.buildtask)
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
    publishes all builds in needs_publish (in id order, no age limit), queues a rebuild of the source builds
    in needs_build (only a retry of a failed source build sets this state) and of the new source builds of running
    top builds (not started, e.g. waiting for a source build slot), then runs the scheduler once
    (for the deb builds in needs_build and the scheduled ones which cleanup_builds set back to needs_build).
    """

    with Session() as session:
        builds = session.query(Build).filter(
            Build.buildstate == "needs_publish",
            Build.buildtype.in_(["source", "deb"])).order_by(Build.id).all()
        pending = [build.id for build in builds]
        # retried source builds (needs_build), and new source builds of running top builds (waiting for a source
        # build slot or not started yet; old new rows of failed top builds are not revived)
        builds = session.query(Build).filter(
            Build.buildstate.in_(["new", "needs_build"]),
            Build.buildtype == "source").order_by(Build.id).all()
        sources = [build.id for build in builds
                   if build.buildstate == "needs_build" or (build.parent and build.parent.buildstate == "building")]

    for build_id in pending:
        await scheduler.publish(build_id)
    for build_id in sources:
        # as the retry API does; RebuildTask checks the repo and starts the source build
        await scheduler.rebuild(build_id, "build_failed", False)
    logger.info("startup: queued %d builds waiting for publishing and %d source builds, running the scheduler",
                len(pending), len(sources))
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


class Task:
    """
    A task of the task worker (the subclasses are dataclasses, their fields are the arguments). run(session) does the
    work, session: a database session for the task.
    """

    async def run(self, session):
        raise NotImplementedError

    async def requeue(self):
        """Queues the task again (it waits for a repository or a free slot) and waits 2 s."""
        await enqueue_task(self)
        await asyncio.sleep(2)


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
            logger.error("buildlatest: repo %d not found", self.repo_id)
            return

        if repo.state != "new" and repo.state != "error":
            logger.error("Repository with id '%d' not ready for clone, ignoring request", self.repo_id)
            return

        repo.set_cloning()
        session.commit()

        asyncio.ensure_future(GitClone(build.id, repo.id, session))


@dataclass
class BuildRefTask(Task):
    """Builds a git ref of a source repository: prepares the build, creates the source and deb builds."""

    build_id: int
    repo_id: int
    git_ref: str
    ci_branch: str
    targets: list
    force_ci: bool

    async def run(self, session):

        build = session.query(Build).filter(Build.id == self.build_id).first()
        if not build:
            logger.error("build: build %d not found", self.build_id)
            return

        repo = session.query(SourceRepository).filter(SourceRepository.id == self.repo_id).first()
        if not repo:
            logger.error("build: repo %d not found", self.repo_id)
            return

        if repo.state == "error":
            await build.log("E: git repo is in error state\n")
            await build.set_failed()
            await build.logdone()
            return

        if repo.state != "ready":
            logger.info("worker: repo %d not ready, requeueing", self.repo_id)
            await self.requeue()
            return

        if build.buildstate != "building":
            await build.set_building()

        ret, info = await PrepareBuilds(session, build, repo, self.git_ref, self.ci_branch, self.targets, self.force_ci)
        if ret == BuildPreparationState.RETRY:
            logger.info("worker: build %d is depending on existing build, requeueing", build.id)
            await self.requeue()
            return
        if ret == BuildPreparationState.ERROR:
            await build.log("E: error preparing build\n")
            await build.set_failed()
            await build.logdone()
            session.commit()
            return
        if ret == BuildPreparationState.ALREADY_DONE:
            await build.log("I: build done by different build\n")
            await build.set_already_exists()
            await build.logdone()
            session.commit()
            return

        # FIXME: this was run as a future in bkg before
        await CreateBuilds(session, build, repo, info, self.git_ref, self.ci_branch, self.targets, self.force_ci)


@dataclass
class SourceBuildTask(Task):
    """Starts a new or failed source build when a source build slot is free."""

    build_id: int

    async def run(self, session):
        build = session.query(Build).filter(Build.id == self.build_id).first()
        if not build:
            logger.error("srcbuild: build %d not found", self.build_id)
            return

        if build.buildstate != "new" and build.buildstate != "build_failed":
            return

        asyncio.ensure_future(run_source_build(self.build_id))


@dataclass
class BuildLatestTask(Task):
    """Builds the latest git tag of a source repository."""

    repo_id: int
    build_id: int

    async def run(self, session):

        build = session.query(Build).filter(Build.id == self.build_id).first()
        if not build:
            logger.error("buildlatest: build %d not found", self.build_id)
            return

        repo = session.query(SourceRepository).filter(SourceRepository.id == self.repo_id).first()
        if not repo:
            logger.error("buildlatest: repo %d not found", self.repo_id)
            return

        if repo.state == "error":
            await build.log("E: git repo is in error state\n")
            await build.set_failed()
            await build.logdone()
            return

        if repo.state != "ready":
            logger.info("worker: repo %d not ready, requeueing", self.repo_id)
            await self.requeue()
            return

        if build.buildstate != "building":
            await build.set_building()

        repo.set_busy()
        session.commit()

        await build.log("I: fetching git tags\n")
        try:
            # this does a git fetch
            latest_tag = await get_latest_tag(repo.src_path, self.build_id)
        except Exception as exc:
            logger.error("worker: error getting latest git tag")
            await build.log("E: Error getting git tags\n")
            await build.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await build.logdone()
            logger.exception(exc)
            await build.set_failed()
            repo.set_ready()
            session.commit()
            return

        repo.set_ready()
        session.commit()

        if not latest_tag:
            logger.error("sourcerepository '%s' has no release tag", repo.url)
            await build.log("E: no git tags found\n")
            await build.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await build.logdone()
            await build.set_failed()
            session.commit()
            return

        await build.log("\n")
        await scheduler.build(self.build_id, self.repo_id, str(latest_tag), None, None, False)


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
                if build.sourcerepository.state == "error":
                    await build.reset_log()
                    await build.log("E: git repo is in error state\n")
                    await build.set_failed()
                    await build.logdone()
                    return

                if build.sourcerepository.state != "ready":
                    logger.info("worker: repo %d not ready, requeueing", build.sourcerepository.id)
                    await self.requeue()
                    return
                # start it here: SourceBuildTask only accepts new and build_failed,
                # but the retry API has already set needs_build, so the task would be dropped
                await build.reset_log()
                asyncio.ensure_future(run_source_build(build.id))
                ok = True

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
                    await scheduler.buildenv(
                            chroot.id,
                            self.build_id,
                            chroot.basemirror.mirror_distribution,
                            chroot.basemirror.project.name,
                            chroot.basemirror.name,
                            chroot.architecture,
                            chroot.basemirror.mirror_components,
                            chroot.get_mirror_url(),
                            chroot.get_mirror_keys())
                    ok = True
                session.commit()

        if not ok:
            logger.warning("rebuilding {} build in state {} not supported".format(build.buildtype, self.oldstate))
            await build.log("rebuilding {} build in state {} not supported".format(build.buildtype, self.oldstate))
            await build.logdone()
            build.buildstate = self.oldstate
            await build.build_changed()
            session.commit()


@dataclass
class ScheduleTask(Task):
    """Runs the scheduler (run_scheduler): the deb builds which may start are sent to the build queue."""

    async def run(self, session):
        asyncio.ensure_future(run_scheduler())


@dataclass
class BuildEnvTask(Task):
    """Creates the build environment (chroot) of a base mirror for an architecture."""

    chroot_id: int
    build_id: int
    dist: str
    name: str
    version: str
    arch: str
    components: str
    repo_url: str
    mirror_keys: str

    running = 0  # build environments being created (molior.yml max_parallel_chroots)

    async def run(self, session):
        cfg = Configuration()
        max_parallel_chroots = cfg.max_parallel_chroots
        if max_parallel_chroots and type(max_parallel_chroots) is int and max_parallel_chroots > 0:
            if BuildEnvTask.running >= max_parallel_chroots:
                logger.info("worker: building %d chroots already, requeueing...", BuildEnvTask.running)
                await self.requeue()
                return

        BuildEnvTask.running += 1
        asyncio.ensure_future(self.create_build_env())

    async def create_build_env(self):
        try:
            await CreateBuildEnv(self.chroot_id, self.build_id, self.dist, self.name, self.version, self.arch,
                                 self.components, self.repo_url, self.mirror_keys)
        finally:
            BuildEnvTask.running -= 1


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

        if original.state != "ready":
            logger.info("worker: repo %d not ready, requeueing", self.repository_id)
            await self.requeue()
            return

        if duplicate.state != "ready" and duplicate.state != "error":  # merge duplicates in error state
            logger.info("worker: repo %d not ready, requeueing", self.duplicate_id)
            await self.requeue()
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
            logger.info("worker: repo %d not ready, requeueing", self.repository_id)
            await self.requeue()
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
            logger.info("worker: repo %d not ready, requeueing", self.repository_id)
            await self.requeue()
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
