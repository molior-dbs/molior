"""
Publish batches per projectversion.

The aptly worker takes the publishes waiting at the head of the list of a projectversion (aptly_queue.AptlyQueue) and
publishes them together: the files of all builds are added to the repository in one go, the obsolete versions are
removed (retention), the repository is republished once (per distribution: stable, unstable for CI builds). A build
whose files cannot be prepared fails alone; if adding or republishing fails, all builds of the batch fail.
"""

import asyncio

from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from shutil import rmtree

from ..logger import logger
from ..ops.aptly import prepare_source, prepare_deb, repo_add, remove_files, delete_buildtask, repository
from .aptly_queue import AptlyTask, source_projectversions
from .notifier import Subject, Event, notify
from .queues import buildlog, buildlogtitle, buildlogdone
from .scheduler import scheduler
from .versions import mark_replaced_ci_builds
from .rerelease import TOP_BUILD_RUNNING, auto_rerelease_after_build

from ..model.database import Session
from ..model.build import Build
from ..model.buildtask import delete_buildtasks
from ..model.projectversion import ProjectVersion

# build logs closed during the current publish; every batch runs in its own asyncio task with its own value
logs_done_var = ContextVar("logs_done", default=None)


async def log_done(build_id, no_header_newline):
    """
    Writes the "Done" footer and closes the build log. The footer is written only once per publish, but the log is
    always closed (a message written to a closed log opens a new writer).
    """
    logs_done = logs_done_var.get()
    if logs_done is None:
        logs_done = set()
        logs_done_var.set(logs_done)
    if build_id not in logs_done:
        logs_done.add(build_id)
        await buildlogtitle(build_id, "Done", no_footer_newline=True, no_header_newline=no_header_newline)
    await buildlogdone(build_id)


@dataclass
class PublishTask(AptlyTask):
    """
    The publish of a source or deb build. Queued as one item per projectversion (items): source, projectversions
    (all projectversions of a source build) are set then. The publishes at the head of the list of a projectversion
    run together (Publisher.run_items); without a projectversion it runs alone (Publisher.publish_alone).
    """

    build_id: int
    source: bool = field(default=False, repr=False)
    projectversions: list = field(default_factory=list, repr=False)

    publish = True

    def items(self):
        with Session() as session:
            build = session.query(Build).filter(Build.id == self.build_id).first()
            if not build:
                logger.error("aptly queue: build with id %d not found", self.build_id)
                return []
            if build.buildtype == "source":
                projectversions = source_projectversions(build)
                if not projectversions:
                    return [replace(self, source=True)]
                items = [replace(self, source=True, projectversions=projectversions) for _ in projectversions]
                for item, pv_id in zip(items, projectversions):
                    item.keys = frozenset({pv_id})
                return items
            if not build.projectversion_id:
                return [replace(self)]
            item = replace(self, projectversions=[build.projectversion_id])
            item.keys = frozenset({build.projectversion_id})
            return [item]


class SourcePublish:
    """
    The publish of a source build. It is in the list of each of its projectversions; the files are prepared once, the
    build is finished when all projectversions are done.
    """

    def __init__(self, build_id, projectversions):
        self.build_id = build_id
        self.pending = set(projectversions)
        self.published = False  # added and republished in a projectversion
        self.failed = False
        self.started = False    # the publish log was opened
        self.finished = False
        self.prepared = None    # asyncio task: (files, changes file) or None
        self.is_ci = False

    async def prepare(self):
        """Reads the build and prepares the files, once for all projectversions. None if it is not published."""
        if not self.prepared:
            self.prepared = asyncio.ensure_future(self._prepare())
        return await self.prepared

    async def _prepare(self):
        with Session() as session:
            build = session.query(Build).filter(Build.id == self.build_id).first()
            if not build:
                logger.error("publisher: build with id %d not found", self.build_id)
                return None
            if build.buildstate != "needs_publish":
                logger.info("publisher: build %d is %s, not publishing", self.build_id, build.buildstate)
                return None
            await build.set_publishing()
            session.commit()
            self.is_ci = build.is_ci
            repo_id = build.sourcerepository_id
            sourcename = build.sourcename
            version = build.version

        self.started = True
        await buildlog(self.build_id, "\n")
        await buildlogtitle(self.build_id, "Publishing")
        return await prepare_source(self.build_id, repo_id, sourcename, version)


class Prepared:
    """A build of a batch whose files are prepared: deb build id or SourcePublish, the files to add."""

    def __init__(self, item, files, remove, is_ci):
        self.item = item
        self.files = files    # added to the repository
        self.remove = remove  # deleted after a successful publish
        self.is_ci = is_ci

    @property
    def build_id(self):
        return self.item.build_id if isinstance(self.item, SourcePublish) else self.item


class Publisher:
    """
    retention: coroutine function (session, deb build, published build ids) -> (build ids, packages) selecting the
        obsolete builds of a published deb build (aptly_cleanup.retention_cleanup).
    """

    def __init__(self, retention, executor=None):
        self.retention = retention
        self.executor = executor
        self.sources = {}  # build id -> SourcePublish of a source build not finished in all its projectversions

    def source(self, build_id, projectversions):
        """The SourcePublish of a source build, shared by the batches of its projectversions."""
        source = self.sources.get(build_id)
        if not source:
            source = self.sources[build_id] = SourcePublish(build_id, projectversions)
        return source

    async def run_items(self, items):
        """Runs publish items of the aptly queue: the batch of one projectversion, or one item without a key."""
        if not items[0].keys:
            await self.publish_alone(items[0].build_id)
            return
        projectversion_id = next(iter(items[0].keys))
        debs = [item.build_id for item in items if not item.source]
        sources = [self.source(item.build_id, item.projectversions) for item in items if item.source]
        await self.run_batch(projectversion_id, debs, sources)

    async def publish_alone(self, build_id):
        """A publish whose projectversions were not found when it was queued: one batch per projectversion."""
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("publisher: build with id %d not found", build_id)
                return
            source = build.buildtype == "source"
            if source:
                projectversions = source_projectversions(build)
            else:
                projectversions = [build.projectversion_id] if build.projectversion_id else []
        if not projectversions:
            if source:
                await buildlog(build_id, "E: no projectversions to publish to\n")
                await self.finish_source(self.source(build_id, []))
            else:
                await self.batch_failed(None, [build_id], [], Exception("build has no projectversion"))
            await self.schedule()
            return
        for projectversion_id in projectversions:
            if source:
                await self.run_batch(projectversion_id, [], [self.source(build_id, projectversions)])
            else:
                await self.run_batch(projectversion_id, [build_id], [])

    async def schedule(self):
        try:
            await scheduler.schedule()
        except Exception as exc:
            logger.exception(exc)

    # ------------------------------------------------------------ the batch

    async def run_batch(self, projectversion_id, debs, sources):
        """Publishes the deb builds (ids) and source builds (SourcePublish) to one projectversion."""
        logs_done_var.set(set())
        logger.info("publisher: projectversion %d: publishing %d deb and %d source builds",
                    projectversion_id, len(debs), len(sources))
        try:
            await self.publish_batch(projectversion_id, debs, sources)
        except Exception as exc:
            logger.exception(exc)
            await self.batch_failed(projectversion_id, debs, sources, exc)
        await self.schedule()

    async def publish_batch(self, projectversion_id, debs, sources):
        with Session() as session:
            pv = session.query(ProjectVersion).filter(ProjectVersion.id == projectversion_id).first()
            if not pv:
                raise Exception("projectversion %d not found" % projectversion_id)
            repo = repository(pv)
            fullname = pv.fullname

        # 1. per build: publishing, prepare the files (a build that fails here fails alone); the sources first
        prepared = []
        for source in sources:
            p = await self.prepare_source(source, fullname, projectversion_id)
            if p:
                prepared.append(p)
        for build_id in debs:
            p = await self.prepare_deb(build_id)
            if p:
                prepared.append(p)
        if not prepared:
            return

        # 2. all files in one go, per distribution
        dists = {}
        for p in prepared:
            dists.setdefault(p.is_ci, []).append(p)
        ok = True
        for is_ci, builds in sorted(dists.items()):
            files = [f for p in builds for f in p.files]
            if not await repo_add([p.build_id for p in builds], repo, files, is_ci):
                ok = False
                break

        # 3. retention: remove the obsolete versions before the republish
        delete = []
        if ok and False in dists:
            debs = [p.item for p in dists[False] if not isinstance(p.item, SourcePublish)]
            delete = await self.retention_cleanup(debs, {p.build_id for p in prepared}, repo)

        # 4. one republish per distribution
        if ok:
            for is_ci in sorted(dists):
                try:
                    ret = await repo.republish(ci_build=is_ci)
                except Exception as exc:
                    logger.exception(exc)
                    ret = False
                if not ret:
                    logger.error("publisher: projectversion %d: error republishing %s", projectversion_id,
                                 "unstable" if is_ci else "stable")
                    for p in prepared:
                        await buildlog(p.build_id, "E: error republishing repository\n")
                    ok = False
                    break

        # 5. per build: the result
        for p in prepared:
            if isinstance(p.item, SourcePublish):
                if ok:
                    p.item.published = True
                else:
                    p.item.failed = True
                await self.source_done(p.item, projectversion_id)
            else:
                await self.finish_deb(p.item, ok, p.remove)
        if ok and delete:
            await self.delete_builds(delete)

    async def prepare_deb(self, build_id):
        """Step 1 for a deb build: Prepared, or None (the build is finished, failed or not to publish)."""
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("publisher: build with id %d not found", build_id)
                return None
            if build.buildstate != "needs_publish":
                logger.info("publisher: build %d is %s, not publishing", build_id, build.buildstate)
                return None
            await build.set_publishing()
            session.commit()
            sourcename = build.sourcename
            version = build.version
            architecture = build.architecture
            is_ci = build.is_ci
            top_id = build.parent.parent.id

        await buildlogtitle(build_id, "Publishing", no_header_newline=False)
        await buildlog(top_id, "I: publishing debian packages for %s\n" % architecture)
        try:
            files = await prepare_deb(build_id, sourcename, version, architecture)
            if files:
                return Prepared(build_id, files[0], files[0] + [files[1]], is_ci)
        except Exception as exc:
            logger.exception(exc)
            await buildlog(build_id, "E: error publishing build: %s\n" % repr(exc))
        finally:
            delete_buildtask(build_id)
        await self.finish_deb(build_id, False, None)
        return None

    async def prepare_source(self, source, fullname, projectversion_id):
        """Step 1 for a source build in one projectversion: Prepared, or None."""
        if source.failed or source.finished:
            return None  # failed in another projectversion
        files = None
        try:
            files = await source.prepare()
        except Exception as exc:
            logger.exception(exc)
            await buildlog(source.build_id, "E: error publishing build: %s\n" % repr(exc))
        if files and source.started:
            await buildlog(source.build_id, "I: publishing for project %s\n" % fullname)
            return Prepared(source, files[0], [], source.is_ci)
        source.failed = True  # not to publish (aborted): finish_source changes nothing
        await self.source_done(source, projectversion_id)
        return None

    async def finish_deb(self, build_id, ok, files):
        """Step 5 for a deb build: successful or publish_failed, unless it was aborted. Returns True if successful."""
        if not ok:
            with Session() as session:
                build = session.query(Build).filter(Build.id == build_id).first()
                if build:
                    await buildlog(build.parent.parent.id, "E: publishing build %d failed\n" % build_id)
            await buildlog(build_id, "E: publishing build failed\n")
        await log_done(build_id, no_header_newline=False)
        with Session() as session:
            build = session.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("publisher: build with id %d not found", build_id)
                return False
            if build.buildstate != "publishing":
                logger.info("publisher: build %d was aborted while publishing", build_id)
                return False
            replaced = []
            rerelease_pv = None
            if ok:
                await build.set_successful()
                replaced = await mark_replaced_ci_builds(session, build)
            else:
                await build.set_publish_failed()
            session.commit()
            # a re-release has ended: if a mirror switched during its build (a deb build flagged outdated), the
            # re-release of that mirror update was skipped (rerelease_pending), it runs now
            top = build.parent.parent if build.parent else None
            if ok and top and top.force_version and top.buildstate not in TOP_BUILD_RUNNING and any(
                    deb.outdated for deb in build.parent.children if deb.projectversion_id == build.projectversion_id):
                rerelease_pv = build.projectversion_id
        if replaced:
            logger.info("publisher: build %d replaces %d CI build(s), marked outdated", build_id, len(replaced))
        for replaced_id in replaced:
            await notify(Subject.build.value, Event.changed.value, {"id": replaced_id, "outdated": True})
        if ok:
            remove_files(files)
        if rerelease_pv:
            await auto_rerelease_after_build(rerelease_pv)
        return ok

    async def source_done(self, source, projectversion_id):
        """A projectversion of a source build is done, the build is finished with the last one."""
        source.pending.discard(projectversion_id)
        if source.failed:
            source.pending.clear()  # the build fails, the other projectversions are not published
        if not source.pending:
            await self.finish_source(source)

    async def finish_source(self, source):
        """Successful when published to all projectversions (the deb builds are released), else publish_failed."""
        if source.finished:
            return
        source.finished = True
        if self.sources.get(source.build_id) is source:
            del self.sources[source.build_id]
        prepared = None
        if source.prepared and source.prepared.done() and not source.prepared.cancelled() \
                and not source.prepared.exception():
            prepared = source.prepared.result()
        ok = bool(prepared) and source.published and not source.failed

        with Session() as session:
            build = session.query(Build).filter(Build.id == source.build_id).first()
            if not build:
                logger.error("publisher: build with id %d not found", source.build_id)
                return
            parent_id = build.parent_id
            aborted = build.buildstate not in ("needs_publish", "publishing")

        if aborted:
            logger.info("publisher: build %d was aborted while publishing", source.build_id)
            if source.started:
                await log_done(parent_id, no_header_newline=True)
                await log_done(source.build_id, no_header_newline=True)
            return

        await buildlog(source.build_id, "\n")
        if not ok:  # no more logs for the top build
            await log_done(parent_id, no_header_newline=True)
        await log_done(source.build_id, no_header_newline=True)

        found_childs = False
        with Session() as session:
            build = session.query(Build).filter(Build.id == source.build_id).first()
            if not ok:
                await build.set_publish_failed()
                session.commit()
                return
            await build.set_successful()
            session.commit()
            childs = session.query(Build).filter(Build.parent_id == build.id).all()
            if not childs:
                logger.error("publisher: no deb builds found for source build %d", source.build_id)
                await build.parent.set_failed()
                session.commit()
            for child in childs:
                found_childs = True
                await child.set_needs_build()
                session.commit()

        files, changes_file = prepared
        remove_files(files + [changes_file])  # published everywhere, a retry is not needed

        if not found_childs:
            await buildlog(parent_id, "E: no deb builds found\n")
            await log_done(parent_id, no_header_newline=True)
        # the deb builds are scheduled by the scheduler run at the end of the batch

    async def batch_failed(self, projectversion_id, debs, sources, exc):
        """An error not handled per build: the builds of the batch that are not finished are publish_failed."""
        for build_id in debs:
            try:
                with Session() as session:
                    build = session.query(Build).filter(Build.id == build_id).first()
                    if not build or build.buildstate not in ("needs_publish", "publishing"):
                        continue
                    await buildlog(build_id, "E: internal error while publishing: %s\n" % repr(exc))
                    await build.set_publish_failed()  # sets the top build to failed
                    session.commit()
                await log_done(build_id, no_header_newline=False)
            except Exception as exc2:
                logger.exception(exc2)
        for source in sources:
            if source.finished:
                continue
            try:
                await buildlog(source.build_id, "E: internal error while publishing: %s\n" % repr(exc))
                source.failed = True
                await self.source_done(source, projectversion_id)
            except Exception as exc2:
                logger.exception(exc2)

    # ------------------------------------------------------------ retention

    async def retention_cleanup(self, build_ids, published, repo):
        """
        Step 3: once per source of the non-CI deb builds of the batch, select the obsolete versions and remove their
        packages from the repository (the republish follows). Returns the obsolete builds, deleted after a successful
        republish. An error is logged, the obsolete builds are kept for the next publish.
        """
        done = set()
        delete = []
        for build_id in sorted(build_ids, reverse=True):  # the newest first
            try:
                with Session() as session:
                    build = session.query(Build).filter(Build.id == build_id).first()
                    if not build or build.is_ci or build.buildstate != "publishing":
                        continue
                    key = (build.sourcerepository_id, build.sourcename)
                    if key in done:
                        continue
                    done.add(key)
                    top_id = build.parent.parent.id
                    builds_to_delete, packages = await self.retention(session, build, published)
                if not builds_to_delete and not packages:
                    continue
                await buildlogdone(top_id)  # the top build log was closed, the retention message opened it
                if packages and not await repo.remove_packages(packages):
                    raise Exception("error removing obsolete packages from the repository")
                delete.extend(builds_to_delete)
            except Exception as exc:
                logger.error("publisher: retention cleanup after build %d failed, obsolete builds are kept",
                             build_id)
                logger.exception(exc)
        return delete

    async def delete_builds(self, build_ids):
        def remove_buildout():
            for build_id in build_ids:
                try:
                    rmtree("/var/lib/molior/buildout/%d" % build_id)
                except Exception:
                    pass

        await asyncio.get_event_loop().run_in_executor(self.executor, remove_buildout)
        with Session() as session:
            for build_id in build_ids:
                build = session.query(Build).filter(Build.id == build_id).first()
                if not build:
                    logger.warning("publisher: build with id %d not found", build_id)
                    continue
                build.debianpackages = []
                delete_buildtasks(session, build.id)
                session.delete(build)
            session.commit()
