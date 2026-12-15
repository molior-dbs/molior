from sqlalchemy import Column, ForeignKey, Integer, String, Enum, Boolean, exists, func, select, text
from sqlalchemy.orm import relationship, object_session
from sqlalchemy.ext.hybrid import hybrid_property

from ..logger import logger
from ..molior.configuration import Configuration
from ..tools import db2array, array2db
from ..molior.notifier import Subject, Event, notify

from .database import Base
from .project import Project
from .projectversiondependency import ProjectVersionDependency
from .sourepprover import SouRepProVer
from .buildcounts import projectversion_build_counts
# reeded for relations:
from . import sourcerepository    # noqa: F401
from . import mirrorkey    # noqa: F401
from .mirror import MirrorVersion

MIRROR_STATES = ["undefined", "new", "created", "updating", "publishing", "init_error", "error", "ready"]
DEPENDENCY_POLICIES = ["strict", "distribution", "any"]
PROJECTVERSION_TYPES = ["regular", "overlay", "snapshot"]


class ProjectVersion(Base):
    __tablename__ = "projectversion"

    id = Column(Integer, primary_key=True)
    project_id = Column(ForeignKey("project.id"))
    project = relationship(Project, back_populates="projectversions")
    name = Column(String, index=True, nullable=False)
    description = Column(String)
    sourcerepositories = relationship("SourceRepository", secondary="sourcerepositoryprojectversion",
                                      back_populates="projectversions",)
    basemirror_id = Column(ForeignKey("projectversion.id"))
    basemirror = relationship("ProjectVersion", uselist=False,
                              remote_side=[id],
                              foreign_keys=basemirror_id)
    external_repo = Column(Boolean, default=False)
    dependencies = relationship("ProjectVersion",
                                secondary=ProjectVersionDependency.__table__,
                                primaryjoin=id == ProjectVersionDependency.projectversion_id,
                                secondaryjoin=id == ProjectVersionDependency.dependency_id,
                                back_populates="dependents"
                                )
    dependents = relationship("ProjectVersion",
                              secondary=ProjectVersionDependency.__table__,
                              primaryjoin=id == ProjectVersionDependency.dependency_id,
                              secondaryjoin=id == ProjectVersionDependency.projectversion_id,
                              back_populates="dependencies",
                              )
    mirror_url = Column(String)
    mirror_distribution = Column(String)
    mirror_components = Column(String)
    # published in aptly with '/' in the distribution replaced by '_-' (set by the db upgrade for old mirrors)
    mirror_slash_workaround = Column(Boolean, default=False)
    mirror_architectures = Column(String)
    mirror_state = Column(Enum(*MIRROR_STATES, name="mirror_stateenum"), default=None)
    mirror_with_sources = Column(Boolean, default=False)
    mirror_with_installer = Column(Boolean, default=False)
    mirror_keys = relationship("MirrorKey", back_populates="mirrors")
    mirror_filter = Column(String)
    mirror_filter_with_deps = Column(Boolean, default=False)
    is_locked = Column(Boolean, default=False)
    ci_builds_enabled = Column(Boolean, default=False)
    is_deleted = Column(Boolean, default=False)
    dependency_policy = Column(Enum(*DEPENDENCY_POLICIES, name="dependencypolicy_enum"), default="strict")
    projectversiontype = Column(Enum(*PROJECTVERSION_TYPES, name="projectversion_enum"), default="regular")
    baseprojectversion_id = Column(ForeignKey("projectversion.id"))
    retention_successful_builds = Column(Integer, default=1)
    retention_failed_builds = Column(Integer, default=7)
    publish_s3 = Column(Boolean, default=False)
    s3_endpoint = Column(String)
    s3_path = Column(String)
    builds = relationship("Build")
    mirrorversion = relationship(MirrorVersion, uselist=False, back_populates="projectversion")

    @hybrid_property
    def is_basemirror(self):
        """
        True for a base mirror (the flag of its mirrorversion row), False for an APT repository mirror and a project
        """
        return bool(self.mirrorversion and self.mirrorversion.is_basemirror)

    @is_basemirror.expression
    def is_basemirror(cls):
        return exists().where(MirrorVersion.projectversion_id == cls.id, MirrorVersion.is_basemirror.is_(True))

    @hybrid_property
    def fullname(self):
        """
        Returns the project name and the version name
        """
        return "{project}/{version}".format(
            project=self.project.name, version=self.name
        )

    @fullname.expression
    def fullname(cls):
        """
        Returns the project name and the version name
        """
        return func.concat(
            (select(Project.name).where(Project.id == cls.project_id).scalar_subquery()),
            " ",
            cls.name,
        )

    def get_apt_repo(self, url_only=False, dist="stable", internal=False):
        """
        Returns the apt sources url string of the projectversion.
        """
        if self.project.is_mirror and self.external_repo:
            url = self.mirror_url
            full = "deb {0} {1} {2}".format(url, self.mirror_distribution,
                                            self.mirror_components.replace(",", " "))
            return url if url_only else full

        cfg = Configuration()
        apt_url = None
        if not internal:
            apt_url = cfg.aptly.get("apt_url_public")
        if not apt_url:
            apt_url = cfg.aptly.get("apt_url")

        if self.is_basemirror:
            url = "{0}/{1}/{2}".format(apt_url, self.project.name, self.name)
            dist = "missing"
            if self.mirror_distribution:
                dist = self.mirror_distribution
                if self.mirror_slash_workaround:
                    dist = dist.replace("/", "_-")
            comp = ""
            if self.mirror_components:
                comp = self.mirror_components.replace(",", " ")
            full = "deb {0} {1} {2}".format(url, dist, comp)
            return url if url_only else full

        if not self.basemirror:
            logger.error("projectversion without basemirror: {}".format(self.id))
            return ""

        base_mirror = "{}/{}".format(self.basemirror.project.name, self.basemirror.name)

        if self.project.is_mirror:
            url = "{0}/{1}/mirrors/{2}/{3}".format(apt_url, base_mirror, self.project.name, self.name)
            dist = "missing"
            if self.mirror_distribution:
                dist = self.mirror_distribution
            comp = "main"
            if self.mirror_slash_workaround:
                # old format: '/' in the distribution is '_-' in aptly, a flat repo is '._-' with its components
                dist = dist.replace("/", "_-")
                if self.mirror_components:
                    comp = self.mirror_components.replace(",", " ")
            elif dist == "./":  # flat repo, published as '.' with component main
                dist = "."
            elif self.mirror_components:
                comp = self.mirror_components.replace(",", " ")
            full = "deb {0} {1} {2}".format(url, dist, comp)
            return url if url_only else full

        url = "{0}/{1}/repos/{2}/{3}".format(apt_url, base_mirror, self.project.name, self.name)
        full = "deb {0} {1} {2}".format(url, dist, "main")
        return url if url_only else full

    def get_apt_label(self, dist="stable"):
        """
        Returns the Label of the Release file of the projectversion's repository for the distribution, e.g.
        'trixie/13.5/repos/prod/1.0 stable'. molior publishes without Origin and Label, so aptly sets both to
        '<prefix> <distribution>': apt pins (Pin: release l=...) can tell projectversions apart by it.
        """
        return "{}/{}/repos/{}/{} {}".format(self.basemirror.project.name, self.basemirror.name,
                                             self.project.name, self.name, dist)

    def data(self, build_counts=None):
        """
        Returns the given projectversion object
        as dist, which can be processed by
        json_response
        ---
        Args:
            build_counts: (top level builds, top level CI builds) of this version, see buildcounts.py.
                Lists pass the counts of their page (ProjectVersion.data_list); None: one query for this version.
        Returns:
            dict: The dict which can be processed by json_response

        """
        dependency_ids = []
        for d in self.dependencies:
            dependency_ids.append(d.id)
        dependent_ids = []
        for d in self.dependents:
            dependent_ids.append(d.id)

        buildCount = 0
        cibuildCount = 0
        if not self.project.is_mirror:
            if build_counts is None:
                build_counts = projectversion_build_counts(object_session(self), [self.id])[self.id]
            buildCount, cibuildCount = build_counts

        data = {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "project_name": self.project.name,
            "apt_url": self.get_apt_repo(url_only=True),
            "is_mirror": self.project.is_mirror,
            "architectures": db2array(self.mirror_architectures),
            "is_locked": self.is_locked,
            "dependency_policy": self.dependency_policy,
            "dependency_ids": dependency_ids,
            "dependent_ids": dependent_ids,
            "projectversiontype": self.projectversiontype,
        }
        if self.project.is_mirror:
            data.update({
                "state": self.mirror_state,
            })
        else:
            data.update({
                "ci_builds_enabled": self.ci_builds_enabled,
                "retention_successful_builds": self.retention_successful_builds,
                "retention_failed_builds": self.retention_failed_builds,
                "publish_s3": self.publish_s3,
                "s3_endpoint": self.s3_endpoint,
                "s3_path": self.s3_path,
                "buildCount": buildCount,
                "cibuildCount": cibuildCount
            })

        if self.basemirror:
            data.update({"basemirror": self.basemirror.fullname})

        return data

    @staticmethod
    def data_list(db, projectversions):
        """data() of each projectversion, with the build counts of all of them in one query."""
        counts = projectversion_build_counts(db, [pv.id for pv in projectversions if not pv.project.is_mirror])
        return [pv.data(counts.get(pv.id)) for pv in projectversions]

    def copy(self, db, version, description, dependency_policy, basemirror_id, architectures,
             cibuilds, retention_successful_builds, retention_failed_builds):
        new_projectversion = ProjectVersion(
            name=version,
            project=self.project,
            description=description,
            dependency_policy=dependency_policy,
            mirror_architectures=array2db(architectures),
            basemirror_id=basemirror_id,
            sourcerepositories=self.sourcerepositories,
            ci_builds_enabled=cibuilds,
            retention_successful_builds=retention_successful_builds,
            retention_failed_builds=retention_failed_builds,
        )
        # in the session before the loop: its lazy loads autoflush, and the new projectversion is already in
        # project.projectversions and in the projectversions of the source repositories (SAWarning otherwise)
        db.add(new_projectversion)

        for dependency in self.dependencies:
            if basemirror_id != self.basemirror_id:
                logger.error("base %d =? %d" % (new_projectversion.basemirror.project_id, self.basemirror.project_id))
                if new_projectversion.basemirror.project_id != self.basemirror.project_id:
                    if dependency.dependency_policy != "any":
                        continue
                if dependency.dependency_policy not in ["distribution", "any"]:
                    continue
            new_projectversion.dependencies.append(dependency)

        db.flush()  # assign new_projectversion.id and materialise SouRepProVer join rows

        for repo in new_projectversion.sourcerepositories:
            sourepprover = db.query(SouRepProVer).filter(
                    SouRepProVer.sourcerepository_id == repo.id,
                    SouRepProVer.projectversion_id == self.id).first()
            new_sourepprover = db.query(SouRepProVer).filter(
                    SouRepProVer.sourcerepository_id == repo.id,
                    SouRepProVer.projectversion_id == new_projectversion.id).first()

            archs = []
            for arch in db2array(sourepprover.architectures):
                if arch in db2array(new_projectversion.mirror_architectures):
                    archs.append(arch)
            new_sourepprover.architectures = array2db(archs)

        db.commit()
        return new_projectversion

    async def mirror_changed(self):
        await notify(Subject.mirror.value, Event.changed.value, self.data())

    async def set_mirror_state(self, state):
        self.mirror_state = state
        await self.mirror_changed()


def get_projectversion_deps(projectversion_id, session):
    """
    Gets a list of projectversions which are recursive
    dependencies of the given projectversion.

    Note:
        Plain sql is used because of performance reasons and
        complexity of the statements.
        The given projectversion will be included in the result.

    Args:
        projectversion (ProjectVersion): The projectversion to get the
            dependencies for.

    Returns:
        list: A list of ProjectVersions).
    """
    query = text("""
    WITH RECURSIVE getparents(projectversion_id, dependency_id) AS (
        SELECT projectversion_id, dependency_id, use_cibuilds
        FROM projectversiondependency
        WHERE projectversion_id = :projectversion_id

        UNION ALL

        SELECT s2.projectversion_id, s2.dependency_id, s2.use_cibuilds
        FROM projectversiondependency s2, getparents s1
        WHERE s2.projectversion_id = s1.dependency_id
    )
    SELECT projectversion_id, dependency_id, use_cibuilds FROM getparents;
    """)
    result = session.execute(query, {"projectversion_id": projectversion_id})

    projectversion_ids = []
    for row in result:
        projectversion_ids.append((row[1], row[2]))
    return projectversion_ids


def get_projectversion(request, db=None):
    if not db:
        db = request.cirrina.db_session
    if "project_name" in request.match_info:
        name = request.match_info["project_name"]
    elif "project_id" in request.match_info:
        name = request.match_info["project_id"]
    if "project_version" in request.match_info:
        version = request.match_info["project_version"]
    elif "projectversion_id" in request.match_info:
        version = request.match_info["projectversion_id"]
    pv = db.query(ProjectVersion).join(Project).filter(
            func.lower(Project.name) == name.lower(),
            func.lower(ProjectVersion.name) == version.lower(),
            Project.is_mirror.is_(False)).first()
    if not pv:
        logger.warning("projectversion not found: %s/%s" % (name, version))
    return pv


def get_projectversion_byname(fullname, session):
    parts = fullname.split('/')
    if len(parts) != 2:
        return None
    name, version = parts
    return session.query(ProjectVersion).join(Project).filter(
            func.lower(Project.name) == name.lower(),
            func.lower(ProjectVersion.name) == version.lower(),
        ).first()


def get_projectversion_byid(id, session):
    return session.query(ProjectVersion).join(Project).filter(ProjectVersion.id == id).first()


def get_mirror(request):
    if "mirror_name" not in request.match_info:
        return None
    if "mirror_version" not in request.match_info:
        return None
    mirror_name = request.match_info["mirror_name"]
    mirror_version = request.match_info["mirror_version"]

    return request.cirrina.db_session.query(ProjectVersion).join(Project).filter(
            func.lower(ProjectVersion.name) == mirror_version.lower(),
            func.lower(Project.name) == mirror_name.lower(),
            Project.is_mirror.is_(True),
            ProjectVersion.is_deleted.is_(False)
        ).first()


def find_basemirror_or_baseproject(db, basemirror=None, baseproject=None):
    """
    Finds the base mirror of a new project version, given as basemirror or baseproject ("name/version").

    Returns (error, baseproject, basemirror). error is None on success, else the error message (str).
    The base mirror must be ready (not new, updating or failed), also the one of a baseproject.
    """
    if baseproject:
        baseproject_name, baseproject_version = baseproject.split("/")
        pv = db.query(ProjectVersion).join(Project).filter(
                Project.is_mirror.is_(False),
                func.lower(Project.name) == baseproject_name.lower(),
                func.lower(ProjectVersion.name) == baseproject_version.lower()).first()
        if not pv:
            return "Base project not found: {}/{}".format(baseproject_name, baseproject_version), None, None
        bm = pv.basemirror
        if bm and bm.mirror_state != "ready":
            return "Base mirror of {}/{} not ready: {} ({})".format(
                baseproject_name, baseproject_version, bm.fullname, bm.mirror_state), None, None
        return None, pv, bm
    else:
        basemirror_name, basemirror_version = basemirror.split("/")
        bm = db.query(ProjectVersion).join(Project).filter(
                ProjectVersion.is_basemirror,
                func.lower(Project.name) == basemirror_name.lower(),
                func.lower(ProjectVersion.name) == basemirror_version.lower()).first()
        if not bm:
            return "Base mirror not found: {}/{}".format(basemirror_name, basemirror_version), None, None
        if bm.mirror_state != "ready":
            return "Base mirror not ready: {} ({})".format(bm.fullname, bm.mirror_state), None, None
        return None, None, bm


def get_source_repositories(self):
    """
    Fetches the associated source repositories for this project version.
    """
    return [
        {
            "id": sr.id,
            "name": sr.name,
            "url": sr.url,
        }
        for sr in self.sourcerepositories
    ]
