"""
Builds on aptly: delete a build, abort a build or the builds of a projectversion.
"""
import asyncio
from shutil import rmtree
from dataclasses import dataclass
from sqlalchemy import text

from ..logger import logger
from ..tools import db2array
from ..aptly import get_aptly_connection, s3_publish_name
from .aptly_queue import AptlyTask, build_projectversions, executor
from .publisher import log_done
from .queues import buildlog
from .scheduler import scheduler

from ..model.database import Session
from ..model.build import Build
from ..model.projectversion import get_projectversion_byid


async def finish_build(build_id, ok):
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
    await log_done(build_id, no_header_newline=False)


@dataclass
class DeleteBuildTask(AptlyTask):
    """Deletes a top build with its source and deb builds, and their packages from the repositories."""

    build_id: int

    def find_keys(self):
        with Session() as session:
            return build_projectversions(session.query(Build).filter(Build.id == self.build_id).first())

    async def run(self):
        logger.info("aptly worker: deleting build %d" % self.build_id)

        build_ids = [self.build_id]
        to_delete = {}
        publish_names = []
        with Session() as session:
            topbuild = session.query(Build).filter(Build.id == self.build_id).first()
            if not topbuild:
                logger.error("aptly worker: build %d not found" % self.build_id)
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
                    for pv_id in src.projectversions:
                        projectversion = get_projectversion_byid(pv_id, session)
                        if not projectversion:
                            logger.error("delete build: projectversion %d not found" % pv_id)
                            continue

                        # FIXME: only delete srcpkg if no other same build (repo, version, projectversion) has
                        # successful build in different arch

                        repo_name = "%s-%s-%s-%s-%s" % (projectversion.basemirror.project.name, projectversion.basemirror.name,
                                                        projectversion.project.name, projectversion.name, dist)
                        publish_name = "{}_{}_repos_{}_{}".format(projectversion.basemirror.project.name,
                                                                  projectversion.basemirror.name, projectversion.project.name,
                                                                  projectversion.name)
                        if pv_id not in projectversions:
                            publish_s3 = None
                            if projectversion.publish_s3:
                                s3_endpoint = projectversion.s3_endpoint
                                s3_path = projectversion.s3_path
                                publish_s3 = s3_publish_name(s3_endpoint, s3_path)
                            projectversions[pv_id] = (repo_name, publish_name,
                                                      db2array(projectversion.mirror_architectures), publish_s3)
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
        await loop.run_in_executor(executor, remove_buildout)

        with Session() as session:
            top = session.query(Build).filter(Build.id == self.build_id).first()
            if not top:
                logger.error("aptly worker: build %d not found" % self.build_id)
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

        logger.info("aptly worker: build %d deleted" % self.build_id)


@dataclass
class AbortTask(AptlyTask):
    """
    Aborts a top build: on user request, or with reason (the line for the build log) for a build waiting on a failed
    build order dependency (abort_waiting_builds), then only if it still waits.
    """

    build_id: int
    reason: str = None

    free = True

    async def run(self):
        reason = self.reason or "E: aborting build on user request\n"

        with Session() as session:
            topbuild = session.query(Build).filter(Build.id == self.build_id).first()
            if not topbuild:
                logger.error("aptly worker: build %d not found" % self.build_id)
                return

            if not topbuild.children and topbuild.buildstate in ("new", "building") and not self.reason:
                # not prepared yet (waits for its repository) or being prepared: it is not started any more, a
                # running preparation creates no builds for a failed top build (pickup.prepare checks the state)
                await buildlog(self.build_id, reason)
                await topbuild.set_failed()
                await topbuild.logdone()
                session.commit()
                return

            if len(topbuild.children) != 1:
                logger.error("aptly worker: no source build found for %d" % self.build_id)
                return

            srcbuild = topbuild.children[0]
            if self.reason and not any(deb.buildstate in ["needs_build", "scheduled"] for deb in srcbuild.children):
                logger.info("aptly worker: build %d does not wait any more, not aborted", self.build_id)
                return

            await buildlog(self.build_id, reason)

            # a source package waiting for its publish or publishing is not published (the publish batch checks
            # the state again before it sets the result)
            if srcbuild.buildstate in ["needs_publish", "publishing"]:
                await srcbuild.set_publish_failed()
            # a source build waiting for the pickup is not started (it starts source builds of running top builds)
            if srcbuild.buildstate in ["new", "needs_build"]:
                srcbuild.buildstate = "build_failed"
                await srcbuild.build_changed()

            for deb in srcbuild.children:
                # abort on build node
                if deb.buildstate in ["building", "scheduled"]:
                    await scheduler.abort_build_job(deb.id)

                if deb.buildstate in ["new", "needs_build", "scheduled"]:
                    await deb.set_failed()

                # a build waiting for its publish or publishing is not published
                if deb.buildstate in ["needs_publish", "publishing"]:
                    await deb.set_publish_failed()

                if deb.buildtask:
                    session.delete(deb.buildtask)

            await topbuild.set_failed()
            session.commit()


@dataclass
class AbortProjectversionTask(AptlyTask):
    """Aborts all unfinished builds of a projectversion (admin action)."""

    projectversion_id: int

    free = True

    async def run(self):
        logger.info("aptly worker: aborting all builds of projectversion %d", self.projectversion_id)

        with Session() as session:
            debs = session.query(Build).filter(
                Build.projectversion_id == self.projectversion_id,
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
                if deb.buildstate in ["needs_publish", "publishing"]:
                    await deb.set_publish_failed()  # it is built, only the publish is aborted
                else:
                    await deb.set_failed()
                session.commit()

            # source builds only belonging to this projectversion
            # (a source build which is building runs inside molior and cannot be aborted)
            sources = session.query(Build).filter(
                Build.buildtype == "source",
                text("build.projectversions = ARRAY[%d]" % int(self.projectversion_id)),
                Build.buildstate.in_(["new", "needs_build", "needs_publish", "publishing"]),
            ).all()
            for source in sources:
                if source.parent:
                    await source.parent.log("E: aborting build on user request\n")
                if source.buildstate in ["needs_publish", "publishing"]:
                    await source.set_publish_failed()
                else:
                    await source.set_failed()
                session.commit()

            building = session.query(Build).filter(
                Build.buildtype == "source",
                text("build.projectversions = ARRAY[%d]" % int(self.projectversion_id)),
                Build.buildstate == "building",
            ).count()
            logger.info("aptly worker: aborted %d deb and %d source builds, %d source builds still building",
                        len(debs), len(sources), building)
