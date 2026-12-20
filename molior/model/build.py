from sqlalchemy import Column, String, Integer, ForeignKey, DateTime, Enum, Boolean, text, bindparam
from sqlalchemy.orm import relationship, backref, object_session
from datetime import datetime

from ..logger import logger
from ..tools import get_local_tz, db2array
from ..molior.notifier import Subject, Event, notify
from ..molior.queues import buildlog, buildlogtitle, buildlogdone, buildlog_header

from .database import Base
from .sourcerepository import SourceRepository
from .buildtask import BuildTask
from .debianpackage import Debianpackage
from .build_debianpackage import BuildDebianpackage

BUILD_STATES = [
    "new",
    "needs_build",
    "scheduled",
    "building",
    "build_failed",
    "needs_publish",
    "publishing",
    "publish_failed",
    "successful",
    "already_exists",
    "already_failed",
    "nothing_done",
]

BUILD_TYPES = ["build", "source", "deb", "chroot", "mirror", "copy_projectversion", "delete_projectversion", "cleanup",
               "rerelease_projectversion"]

DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.%f%z"


class Build(Base):
    __tablename__ = "build"

    id = Column(Integer, primary_key=True)
    createdstamp = Column(DateTime(timezone=True), nullable=True, default="now()")
    startstamp = Column(DateTime(timezone=True), nullable=True)
    endstamp = Column(DateTime(timezone=True), nullable=True)
    buildstate = Column("buildstate", Enum(*BUILD_STATES, name="buildstate_enum"), default="new")
    buildtype = Column("buildtype", Enum(*BUILD_TYPES, name="buildtype_enum"), default="deb")
    title = Column(String)  # first title of the build log, set where the build is created (upgrade-71)
    version = Column(String)
    git_ref = Column(String)
    ci_branch = Column(String)
    sourcename = Column(String)
    maintainer_id = Column(ForeignKey("maintainer.id"))
    maintainer = relationship("Maintainer")
    sourcerepository_id = Column(ForeignKey("sourcerepository.id"))
    sourcerepository = relationship(SourceRepository)
    projectversion_id = Column(ForeignKey("projectversion.id"))
    projectversion = relationship("ProjectVersion", back_populates="builds")
    projectversions = Column(String)
    parent_id = Column(ForeignKey("build.id"))
    toplevel_id = Column(Integer)  # id of the top level build, set by a DB trigger on INSERT (upgrade-65)
    children = relationship("Build", backref=backref("parent", remote_side=[id]), remote_side=[parent_id])
    is_ci = Column(Boolean, default=False)
    builddeps = Column(String)
    # source build: has Architecture: all packages (from the .dsc); None: unknown, counts as true (upgrade-78)
    has_arch_all = Column(Boolean)
    # top build: the projectversions to build for ("project/version", empty: from debian/molior.yml) and a forced CI
    # build, kept for the start from the database (upgrade-79)
    targets = Column(String)
    force_ci = Column(Boolean, default=False)
    # top build: a forced release build, the version to build instead of the one in debian/changelog and the user who
    # triggered it through the API (for the changelog entry and the build log) (upgrade-81)
    force_release = Column(Boolean, default=False)
    force_version = Column(String)
    requested_by = Column(String)
    # deb build: built (or building, publishing) on a rolling mirror that was updated since (mark_outdated_builds);
    # cleared when its build Job is created (upgrade-82)
    outdated = Column(Boolean, default=False)
    # top build: the re-release build (rerelease_projectversion) of the round that created it (upgrade-84)
    rerelease_id = Column(Integer)
    buildtask = relationship(BuildTask, uselist=False, back_populates="build")
    architecture = Column(String)
    debianpackages = relationship(Debianpackage, secondary=BuildDebianpackage)
    is_deleted = Column(Boolean, default=False)
    snapshotbuild_id = Column(Integer)

    async def log(self, msg):
        await buildlog(self.id, msg)

    async def logtitle(self, title, no_footer_newline=False, no_header_newline=True, error=False):
        await buildlogtitle(self.id, title, no_footer_newline, no_header_newline, error)

    async def logdone(self):
        await buildlogdone(self.id)

    def log_header(self):
        """Returns the first title of the build log"""
        return self.title or "Build"

    def trigger_lines(self):
        """The request of a top build, for the start of its build log (other builds: none)."""
        if self.buildtype != "build" or not self.sourcerepository:  # external build upload: no git
            return []
        if self.force_ci:
            kind = "ci"
        elif self.force_release:
            kind = "release"
        else:
            kind = "decided by the git tag"
        lines = ["I: triggered build of {}".format(self.sourcerepository.url),
                 "I:   git ref: {}".format(self.git_ref or "latest tag")]
        if self.ci_branch:
            lines.append("I:   git branch: {}".format(self.ci_branch))
        lines.append("I:   type: {}".format(kind))
        if self.force_version:
            lines.append("I:   version: {} (instead of debian/changelog{})".format(
                self.force_version, ", plus the CI suffix" if self.force_ci else ""))
        elif self.version:
            lines.append("I:   version: {} (rebuild)".format(self.version))
        targets = ", ".join(db2array(self.targets)) if self.targets else "from debian/molior.yml"
        lines.append("I:   targets: {}".format(targets))
        if self.requested_by:
            lines.append("I:   requested by: {}".format(self.requested_by))
        lines.append("")
        return lines

    async def reset_log(self):
        """
        Starts a new build log with the header title. Called when the build is created and when a retry
        removes the old log, so that every message is below a title.
        """
        if self.id is None:
            # added to the session, not yet written: the log needs the id
            object_session(self).flush()
        buildlog_header(self.id, self.log_header(), self.trigger_lines())

    def log_state(self, statemsg):
        build_logstate(self.id, self.buildtype, self.sourcename, self.version, statemsg)

    async def set_needs_build(self):
        self.log_state("needs build")
        self.buildstate = "needs_build"
        self.endstamp = None
        self.outdated = False  # not started: built on the current mirrors
        await self.build_changed()

        if self.buildtype == "deb":
            if self.parent and self.parent.parent and not self.parent.parent.buildstate == "building":
                self.parent.parent.endstamp = None
                await self.parent.parent.set_building()

    async def set_scheduled(self):
        self.log_state("scheduled")
        self.buildstate = "scheduled"
        await self.build_changed()

    async def set_building(self):
        self.log_state("building")
        self.buildstate = "building"
        # set start on new builds or on rebuilds
        if not self.startstamp and not self.endstamp or \
           self.startstamp and self.endstamp:
            now = get_local_tz().localize(datetime.now(), is_dst=None)
            self.startstamp = now
        await self.build_changed()

    async def set_failed(self):
        self.log_state("failed")
        self.buildstate = "build_failed"
        now = get_local_tz().localize(datetime.now(), is_dst=None)
        self.endstamp = now
        await self.build_changed()
        await self.abort_waiting_builds()

        if self.buildtype == "deb":
            if self.parent and self.parent.parent and not self.parent.parent.buildstate == "build_failed":
                await self.parent.parent.set_failed()
                await self.parent.parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
                await self.parent.parent.logdone()
        elif self.buildtype == "source":
            await self.parent.set_failed()
            await self.fail_new_debs()

    async def abort_waiting_builds(self):
        """Aborts the builds waiting on this failed deb or source build (build order dependency)"""
        if self.buildtype not in ("deb", "source"):
            return
        session = object_session(self)
        if not session:
            return
        from ..ops import deb_build  # the ops import the models
        try:
            await deb_build.abort_waiting_builds(self, session)
        except Exception as exc:
            logger.exception(exc)

    async def fail_new_debs(self):
        """
        A failed source build: its deb builds waiting for it (new) fail too. Else they stay new and block the builds
        waiting for their repository (build order, the scheduler counts new as running). A retry of the source build
        sets them to needs_build again (publish of the source package).
        """
        for deb in self.children:
            if deb.buildstate == "new":
                # not set_failed: the source build has aborted the waiting builds, the top build is failed
                deb.log_state("failed")
                deb.buildstate = "build_failed"
                deb.endstamp = get_local_tz().localize(datetime.now(), is_dst=None)
                await deb.build_changed()
                await deb.log("E: source build failed\n")
                await deb.logdone()

    async def set_needs_publish(self):
        self.log_state("needs publish")
        self.buildstate = "needs_publish"
        now = get_local_tz().localize(datetime.now(), is_dst=None)
        self.endstamp = now
        await self.build_changed()

    async def set_publishing(self):
        self.log_state("publishing")
        self.buildstate = "publishing"
        await self.build_changed()

    async def set_publish_failed(self):
        self.log_state("publishing failed")
        self.buildstate = "publish_failed"
        now = get_local_tz().localize(datetime.now(), is_dst=None)
        self.endstamp = now
        await self.build_changed()
        await self.abort_waiting_builds()

        if self.buildtype == "deb":
            if self.parent.parent and not self.parent.parent.buildstate == "build_failed":
                await self.parent.parent.set_failed()
                await self.parent.parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
                await self.parent.parent.logdone()
        elif self.buildtype == "source":
            await self.parent.set_failed()
            await self.fail_new_debs()

    async def set_successful(self):
        self.log_state("successful")
        self.buildstate = "successful"
        now = get_local_tz().localize(datetime.now(), is_dst=None)
        self.endstamp = now
        await self.build_changed()

        if self.buildtype == "deb":
            # update (grand) parent build
            all_ok = True
            for other_build in self.parent.children:
                if other_build.id == self.id:
                    continue
                if other_build.buildstate != "successful":
                    all_ok = False
                    break
            if all_ok:
                await self.parent.parent.set_successful()
                await self.parent.parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
                await self.parent.parent.logdone()

    async def set_already_exists(self):
        self.log_state("version already exists")
        self.buildstate = "already_exists"
        self.endstamp = get_local_tz().localize(datetime.now(), is_dst=None)
        await self.build_changed()

    async def set_already_failed(self):
        self.log_state("version already exists and build failed")
        self.buildstate = "already_failed"
        self.endstamp = get_local_tz().localize(datetime.now(), is_dst=None)
        await self.build_changed()

    async def set_nothing_done(self):
        self.log_state("nothing do to")
        self.buildstate = "nothing_done"
        self.endstamp = get_local_tz().localize(datetime.now(), is_dst=None)
        await self.build_changed()

    def can_rebuild(self, web_session, db_session):
        """
        Returns if the given build can be rebuilt

        ---
        description: Returns if the given build can be rebuilt
        parameters:
            - name: build
              required: true
              type: object
            - name: session
              required: true
              type: object
        """
        is_failed = self.buildstate in ("build_failed", "publish_failed")
        if not is_failed:
            return False

        # copy and delete jobs, the cleanup and a re-release cannot be retried (a retry would queue a rebuild)
        if self.buildtype in ("copy_projectversion", "delete_projectversion", "cleanup", "rerelease_projectversion"):
            return False
        if self.buildtype == "mirror" and self.title == "Delete Mirror":
            return False

        if self.buildtype == "mirror":
            # the mirror is locked when it is created (not rolling), a failed mirror build can be retried
            is_locked = None
        elif self.projectversion and not self.projectversion.is_basemirror:
            is_locked = self.projectversion.is_locked
        else:
            # project_id = None
            is_locked = None

        if is_locked:
            return False

        return True

    def data(self):
        data = {
            "id": self.id,
            "parent_id": self.parent_id,
            # the web UI shows Retry Build only when the server can retry it (PUT /api2/build/{id})
            "can_rebuild": self.can_rebuild(None, None),
            "buildstate": self.buildstate,
            "buildtype": self.buildtype,
            "startstamp": self.startstamp.strftime(DATETIME_FORMAT) if self.startstamp else "",
            "endstamp": self.endstamp.strftime(DATETIME_FORMAT) if self.endstamp else "",
            "version": self.version,
            "sourcename": self.sourcename,
            "maintainer": ("{} {}".format(self.maintainer.firstname, self.maintainer.surname)
                           if self.maintainer else ""),
            "maintainer_email": (self.maintainer.email if self.maintainer else ""),
            "git_ref": self.git_ref,
            "branch": self.ci_branch,
            "architecture": self.architecture,
            "outdated": bool(self.outdated),
        }

        if self.projectversion:
            pv = self.projectversion
            if pv.project.is_mirror:
                if self.buildtype == "mirror":
                    data.update({"architectures": db2array(pv.mirror_architectures),
                                 "mirror_state": pv.mirror_state})
            elif self.buildtype == "rerelease_projectversion":
                data.update({"project": {"name": pv.project.name, "version": pv.name}})
            elif self.buildtype == "deb" or self.buildtype == "chroot":
                data.update({"architecture": self.architecture})
                data.update({
                    "project": {
                        "name": pv.project.name,
                        "version": pv.name,
                        },
                    "buildvariant": {
                        "architecture": self.architecture,
                        "base_mirror": {
                            "name": pv.basemirror.project.name,
                            "version": pv.basemirror.name
                            },
                        "name": pv.basemirror.project.name + "-" + pv.basemirror.name + "/" + self.architecture
                        }
                    })

        if self.sourcerepository:
            data.update({"sourcerepository_id": self.sourcerepository.id})

        return data

    async def build_added(self):
        """
        Writes the header of the build log and sends a `build_added` notification to the web clients

        Args:
            build (molior.model.build.Build): The build model.
        """
        await self.reset_log()
        data = self.data()
        await notify(Subject.build.value, Event.added.value, data)

    async def build_changed(self):
        """
        Sends a `build_changed` notification to the web clients

        Args:
            build (molior.model.build.Build): The build model.
        """
        data = self.data()
        await notify(Subject.build.value, Event.changed.value, data)


def build_logstate(build_id, buildtype, sourcename, version, statemsg):
    prefix = buildtype
    name = sourcename
    if buildtype == "build":
        prefix = "task"
    if not build_id:
        build_id = -1
    logger.info("build-%d %s %s: %s %s", build_id, prefix, statemsg, name, version)


# the deb builds which use the mirrors as they were when they started: a build Job exists (scheduled: maybe), or the
# result is published or waits for it. new and needs_build have not started, the failed ones have no result.
OUTDATED_STATES = ("scheduled", "building", "needs_publish", "publishing", "successful")


def mark_outdated_builds(session, mirror_id):
    """
    Flags the deb builds of the projectversions using the mirror as outdated after an update of the (rolling) mirror:
    the projectversions on it as base mirror and the ones depending on it, directly or through other projectversions
    (their APT sources, get_apt_repos). A build in OUTDATED_STATES may run on the old mirror, or its result was built
    on it; a scheduled build is cleared again when its Job is created (clear_outdated). The caller commits and
    notifies the web clients. Returns the ids of the builds flagged.
    """
    result = session.execute(text("""
        WITH RECURSIVE affected(id) AS (
            SELECT projectversion_id FROM projectversiondependency WHERE dependency_id = :mirror_id
            UNION
            SELECT id FROM projectversion WHERE basemirror_id = :mirror_id
            UNION
            SELECT d.projectversion_id FROM projectversiondependency d JOIN affected a ON d.dependency_id = a.id
        )
        UPDATE build SET outdated = true
        WHERE buildtype = 'deb' AND buildstate IN :states AND outdated IS NOT true
          AND projectversion_id IN (SELECT id FROM affected)
        RETURNING id
    """).bindparams(bindparam("states", expanding=True)), {"mirror_id": mirror_id, "states": list(OUTDATED_STATES)})
    return [row[0] for row in result]


def clear_outdated(build_id):
    """
    Called by the build backend before it creates the build Job (container): the build gets the current mirrors.
    Committed before the Job exists, so a mirror update finished later flags the build again.
    """
    from .database import Session
    with Session() as session:
        session.query(Build).filter(Build.id == build_id, Build.outdated.is_(True)).update(
            {Build.outdated: False}, synchronize_session=False)
        session.commit()
