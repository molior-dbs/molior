from dataclasses import dataclass

from ..logger import logger
from ..molior.queues import dequeue_backend, buildlogdone
from ..molior.scheduler import scheduler
from .backend import Backend

from ..model.database import Session
from ..model.build import Build
from ..model.buildtask import BuildTask

# a deb build ends when the build Job reported its outcome and its build log is closed, in any order
logging_done = set()  # build ids
build_outcome = {}    # build id: True if successful


class BackendTask:
    """A task of the backend worker (the subclasses are dataclasses, their fields are the arguments)."""

    async def run(self):
        raise NotImplementedError


@dataclass
class StartBuildJobTask(BackendTask):
    """Starts the build Job of a deb build. priority: builds with a higher priority get a build slot first."""

    build_id: int
    token: str
    build_version: str
    apt_server: str
    arch: str
    arch_any_only: bool
    distrelease_name: str
    distrelease_version: str
    project_dist: str
    sourcename: str
    project_name: str
    project_version: str
    apt_urls: list
    apt_keys: list
    run_lintian: bool
    priority: int = 0

    async def run(self):
        await Backend().get_backend().build(
            self.build_id, self.token, self.build_version, self.apt_server, self.arch, self.arch_any_only,
            self.distrelease_name, self.distrelease_version, self.project_dist, self.sourcename, self.project_name,
            self.project_version, self.apt_urls, self.apt_keys, self.run_lintian, self.priority)


@dataclass
class AbortBuildJobTask(BackendTask):
    build_id: int

    async def run(self):
        await Backend().get_backend().abort(self.build_id)


@dataclass
class BuildStartedTask(BackendTask):
    build_id: int

    async def run(self):
        with Session() as session:
            build = session.query(Build).filter(Build.id == self.build_id).first()
            if not build:
                logger.error("build_started: no build found for %d", self.build_id)
                return
            await build.parent.parent.log("I: started build for %s %s\n" % (build.projectversion.fullname, build.sourcename))
            await build.set_building()
            session.commit()


@dataclass
class BuildOutcomeTask(BackendTask):
    """The build Job ended (successful or failed)."""

    build_id: int
    successful: bool

    async def run(self):
        build_outcome[self.build_id] = self.successful
        if self.build_id in logging_done:
            await scheduler.build_terminate(self.build_id)


@dataclass
class LoggingDoneTask(BackendTask):
    """The build log of a deb build is closed."""

    build_id: int

    async def run(self):
        logging_done.add(self.build_id)
        if self.build_id in build_outcome:
            await scheduler.build_terminate(self.build_id)


@dataclass
class BuildTerminateTask(BackendTask):
    """A deb build ended: queues its publish or fails it."""

    build_id: int

    async def run(self):
        outcome = build_outcome.pop(self.build_id)
        logging_done.discard(self.build_id)

        with Session() as session:
            build = session.query(Build).filter(Build.id == self.build_id).first()
            if not build:
                logger.error("build_failed: no build found for %d", self.build_id)
                return

            if outcome:  # build successful
                await build.set_needs_publish()
                session.commit()
                await scheduler.publish(self.build_id)
            else:        # build failed
                await build.parent.parent.log("I: build for %s %s failed\n" % (build.projectversion.fullname, build.sourcename))
                await build.set_failed()
                await buildlogdone(build.id)
                session.commit()

                buildtask = session.query(BuildTask).filter(BuildTask.build == build).first()
                if buildtask:
                    session.delete(buildtask)
                    session.commit()


class BackendWorker:
    """The backend worker: runs the tasks of the backend queue one after the other."""

    async def run(self):

        while True:
            task = await dequeue_backend()
            if task is None:
                break

            try:
                await task.run()
            except Exception as exc:
                logger.exception(exc)

        logger.info("backend task terminated")
