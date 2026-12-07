from sqlalchemy import Column, ForeignKey, Integer, Boolean, DateTime
from sqlalchemy.orm import relationship

from .database import Base

# a mirror in one of these states can be initialized or updated again, also when it is locked
MIRROR_RETRY_STATES = ("error", "init_error", "new")


class Mirror(Base):
    """
    A mirror project (project.is_mirror).
    """

    __tablename__ = "mirror"

    id = Column(Integer, primary_key=True)
    project_id = Column(ForeignKey("project.id", ondelete="CASCADE"), nullable=False, unique=True)
    project = relationship("Project")
    versions = relationship("MirrorVersion", back_populates="mirror", passive_deletes=True)


class MirrorVersion(Base):
    """
    State of one version of a mirror (a projectversion of a mirror project).
    A mirror that is not locked (projectversion.is_locked) is a rolling mirror: it can be updated again.

    is_basemirror: a base mirror (a distribution with build environments), else an APT repository mirror on top of a
                   base mirror; set when the mirror is created, it cannot be changed
    autoupdate:    a rolling mirror that is updated automatically
    update_interval: minutes between the checks of the mirror source (30, 60; 1440: daily at 03:00), see
                     molior.mirror_watchdog
    last_update:   time of the last successful update
    """

    __tablename__ = "mirrorversion"

    id = Column(Integer, primary_key=True)
    mirror_id = Column(ForeignKey("mirror.id", ondelete="CASCADE"), nullable=False, index=True)
    mirror = relationship(Mirror, back_populates="versions")
    projectversion_id = Column(ForeignKey("projectversion.id", ondelete="CASCADE"), nullable=False, unique=True)
    projectversion = relationship("ProjectVersion", back_populates="mirrorversion")
    is_basemirror = Column(Boolean, nullable=False, default=False)
    autoupdate = Column(Boolean, nullable=False, default=False)
    update_interval = Column(Integer, nullable=False, default=1440)
    last_update = Column(DateTime(timezone=True))


def get_mirrorversion(session, projectversion):
    """
    The mirrorversion row of a mirror projectversion, created if missing.
    """
    mirrorversion = session.query(MirrorVersion).filter(
        MirrorVersion.projectversion_id == projectversion.id).first()
    if mirrorversion:
        return mirrorversion
    mirror = session.query(Mirror).filter(Mirror.project_id == projectversion.project_id).first()
    if not mirror:
        mirror = Mirror(project_id=projectversion.project_id)
        session.add(mirror)
    mirrorversion = MirrorVersion(mirror=mirror, projectversion=projectversion)
    session.add(mirrorversion)
    return mirrorversion


def mirror_can_update(projectversion):
    """
    A new or failed mirror can be initialized or updated again, a ready one only if it is rolling (not locked).
    """
    if projectversion.mirror_state in MIRROR_RETRY_STATES:
        return True
    return projectversion.mirror_state == "ready" and not projectversion.is_locked
