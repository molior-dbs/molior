"""
Projectversions on aptly: create the repositories, snapshot (release, overlay), delete, publish to S3.
"""
import asyncio
from os import mkdir
from shutil import rmtree, copy2
from dataclasses import dataclass

from ..logger import logger
from ..tools import db2array, array2db
from ..aptly import get_aptly_connection, get_snapshot_name, s3_publish_name
from .debianrepository import DebianRepository
from .aptly_build import finish_build
from .aptly_queue import AptlyTask, projectversion_id, executor
from .queues import buildlog
from .scheduler import scheduler
from .configuration import Configuration

from ..model.database import Session
from ..model.build import Build
from ..model.projectversion import ProjectVersion, get_projectversion_byid
from ..model.buildtask import BuildTask
from ..model.sourepprover import SouRepProVer


@dataclass
class InitRepositoryTask(AptlyTask):
    """
    Creates the repositories of a projectversion on aptly, then starts the trigger_builds (ids of builds to build
    again). build_id: the build of a projectversion copy, its log gets the steps and the result.
    """

    basemirror_name: str
    basemirror_version: str
    project_name: str
    project_version: str
    architectures: list
    trigger_builds: list
    build_id: int = None

    def find_keys(self):
        with Session() as session:
            return {projectversion_id(session, self.project_name, self.project_version)}

    async def run(self):
        error = None
        if self.build_id:
            await buildlog(self.build_id, "I: creating the repositories %s-%s-%s-%s-stable and -unstable on aptly"
                           " (publish point %s_%s_repos_%s_%s)\n"
                           % (self.basemirror_name, self.basemirror_version, self.project_name, self.project_version,
                              self.basemirror_name, self.basemirror_version, self.project_name, self.project_version))
        try:
            if not await DebianRepository(self.basemirror_name, self.basemirror_version, self.project_name,
                                          self.project_version, self.architectures).init():
                error = f"repository of {self.project_name}/{self.project_version} already exists"
        except Exception as exc:
            if not self.build_id:
                raise
            logger.exception(exc)
            error = str(exc) or type(exc).__name__

        if self.build_id and error:
            logger.error("init repository %s/%s: %s", self.project_name, self.project_version, error)
            await buildlog(self.build_id, f"E: {error}\n")
            await self.fail_trigger_builds()
            await finish_build(self.build_id, False)
            return

        if len(self.trigger_builds) > 0:
            # the builds are new with their targets (the copy), the pickup starts them; this task runs before their
            # publish (the aptly queue keeps the order per projectversion)
            await scheduler.pickup()
            if self.build_id:
                await buildlog(self.build_id, "I: started %d rebuilds, they are built and published as separate builds\n"
                               % len(self.trigger_builds))

        if self.build_id:
            await buildlog(self.build_id, "I: projectversion %s/%s created\n" % (self.project_name, self.project_version))
            await finish_build(self.build_id, True)

    async def fail_trigger_builds(self):
        """The repository is not there: the trigger builds which have not started yet are failed."""
        with Session() as session:
            builds = session.query(Build).filter(Build.id.in_(self.trigger_builds), Build.buildstate == "new").all()
            for build in builds:
                await build.log("E: the repositories of the projectversion were not created\n")
                await build.set_failed()
                await build.logdone()
            session.commit()


@dataclass
class SnapshotRepositoryTask(AptlyTask):
    """
    Creates the snapshot projectversion (projectversion_id) of a projectversion: copies the builds (debbuild_ids:
    the deb builds to copy, with their source and top builds) and their logs, snapshots the repository on aptly.
    """

    basemirror_name: str
    basemirror_version: str
    project_name: str
    project_version: str
    architectures: list
    snapshot_name: str
    projectversion_id: int
    debbuild_ids: list

    def find_keys(self):
        with Session() as session:
            return {projectversion_id(session, self.project_name, self.project_version), self.projectversion_id}

    async def run(self):
        packages = []
        copybuilds = []
        buildlogs = []
        with Session() as session:
            builds = session.query(Build).filter(Build.id.in_(self.debbuild_ids)).all()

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
                    copy.projectversion_id = self.projectversion_id
                if copy.buildtype == "source":
                    copy.projectversions = array2db([str(self.projectversion_id)])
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

        await DebianRepository(self.basemirror_name, self.basemirror_version, self.project_name,
                               self.project_version, self.architectures).snapshot(self.snapshot_name, packages)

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
        await loop.run_in_executor(executor, copy_buildout)


@dataclass
class DeleteRepositoryTask(AptlyTask):
    """Deletes a projectversion: its builds, its repositories on aptly. build_id: the build "Delete Projectversion"."""

    projectversion_id: int
    build_id: int

    def find_keys(self):
        return {self.projectversion_id}

    async def run(self):
        async def log(msg):
            await buildlog(self.build_id, msg)

        try:
            await self.delete(log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the projectversion failed: %s\n" % (str(exc) or type(exc).__name__))
            await finish_build(self.build_id, False)
            return
        await finish_build(self.build_id, True)

    async def delete(self, log):
        basemirror_name = None
        basemirror_version = None
        project_name = None
        project_version = None
        architectures = None
        publish_s3 = None

        build_ids = []
        with Session() as db:
            # remember configuration
            projectversion = get_projectversion_byid(self.projectversion_id, db)
            if not projectversion:
                raise Exception("projectversion %d not found" % self.projectversion_id)

            basemirror_name = projectversion.basemirror.project.name
            basemirror_version = projectversion.basemirror.name
            project_name = projectversion.project.name
            project_version = projectversion.name
            architectures = db2array(projectversion.mirror_architectures)
            if projectversion.publish_s3:
                s3_endpoint = projectversion.s3_endpoint
                s3_path = projectversion.s3_path
                publish_s3 = s3_publish_name(s3_endpoint, s3_path)

            await log("I: deleting projectversion %s/%s (base mirror %s/%s)\n"
                      % (project_name, project_version, basemirror_name, basemirror_version))

            # delete deb builds and parents if needed
            todelete = []
            debbuilds = db.query(Build).filter(Build.projectversion_id == self.projectversion_id, Build.buildtype == "deb").all()
            for debbuild in debbuilds:
                todelete.append(debbuild)

            for debbuild in debbuilds:
                sourcebuild = None
                if debbuild.parent:
                    sourcebuild = debbuild.parent
                    for child in debbuild.parent.children:
                        if child.projectversion_id == self.projectversion_id:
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
            sourepovers = db.query(SouRepProVer).filter(SouRepProVer.projectversion_id == self.projectversion_id).all()
            for sourcerepositoryprojectversion in sourepovers:
                todelete.append(sourcerepositoryprojectversion)

            db.commit()

            for d in todelete:
                db.delete(d)
            await log("I: removing %d source repositories from the projectversion\n" % len(todelete))

            # delete references from copies and snapshots
            relatives = db.query(ProjectVersion).filter(ProjectVersion.baseprojectversion_id == self.projectversion_id).all()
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
        await loop.run_in_executor(executor, remove_buildout)
        await log("I: removed the build output of %d builds\n" % len(build_ids))

        await DebianRepository(basemirror_name, basemirror_version, project_name, project_version,
                               architectures, publish_s3=publish_s3).delete(log=log)
        await log("I: projectversion %s/%s deleted\n" % (project_name, project_version))


@dataclass
class RemoveS3Task(AptlyTask):
    """Removes the S3 publish point of a projectversion (s3_endpoint, s3_path: the old settings)."""

    projectversion_id: int
    s3_endpoint: str
    s3_path: str

    def find_keys(self):
        return {self.projectversion_id}

    async def run(self):
        with Session() as db:
            projectversion = get_projectversion_byid(self.projectversion_id, db)
            if not projectversion:
                logger.error("remove s3 projectversion: projectversion %d not found" % self.projectversion_id)
                return

        publish_s3 = s3_publish_name(self.s3_endpoint, self.s3_path)
        logger.info(f"aptly worker: Deleting S3 endpoint {publish_s3}")
        aptly = get_aptly_connection()
        try:
            task_id = await aptly.publish_drop(f"s3:{publish_s3}", "stable")
            if not await aptly.wait_task(task_id):
                logger.error(f"Error deleting S3 endpoint {publish_s3}")
        except Exception:
            logger.error(f"Error deleting S3 endpoint {publish_s3}")


@dataclass
class PublishS3Task(AptlyTask):
    """Publishes the stable snapshot of a projectversion to its S3 endpoint."""

    projectversion_id: int

    def find_keys(self):
        return {self.projectversion_id}

    async def run(self):
        with Session() as db:
            projectversion = get_projectversion_byid(self.projectversion_id, db)
            if not projectversion:
                logger.error("publish s3 projectversion: projectversion %d not found" % self.projectversion_id)
                return
            s3_endpoint = projectversion.s3_endpoint
            s3_path = projectversion.s3_path
            publish_name = "{}_{}_repos_{}_{}".format(projectversion.basemirror.project.name,
                                                      projectversion.basemirror.name, projectversion.project.name,
                                                      projectversion.name)
            archs = db2array(projectversion.mirror_architectures)

        publish_s3 = s3_publish_name(s3_endpoint, s3_path)
        aptly = get_aptly_connection()
        snapshot_name = get_snapshot_name(publish_name, "stable", temporary=False)
        logger.info(f"Publishing to S3 endpoint {publish_s3} snapshot {snapshot_name} {archs}")
        task_id = await aptly.snapshot_publish(snapshot_name, "main", archs, "stable", f"s3:{publish_s3}")
        if not await aptly.wait_task(task_id):
            logger.error(f"Error publishing to S3 endpoint {publish_s3}")
