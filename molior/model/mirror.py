from datetime import datetime, timezone

from sqlalchemy import Column, ForeignKey, Integer, Boolean, DateTime
from sqlalchemy.orm import relationship

from .database import Base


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

    rolling:     the mirror is not locked after its update, it can be updated again
    autoupdate:  a rolling mirror that is updated automatically
    last_update: time of the last successful update
    """

    __tablename__ = "mirrorversion"

    id = Column(Integer, primary_key=True)
    mirror_id = Column(ForeignKey("mirror.id", ondelete="CASCADE"), nullable=False, index=True)
    mirror = relationship(Mirror, back_populates="versions")
    projectversion_id = Column(ForeignKey("projectversion.id", ondelete="CASCADE"), nullable=False, unique=True)
    projectversion = relationship("ProjectVersion")
    rolling = Column(Boolean, nullable=False, default=False)
    autoupdate = Column(Boolean, nullable=False, default=False)
    last_update = Column(DateTime(timezone=True))


def get_mirrorversion(session, projectversion):
    """
    The mirrorversion row of a mirror projectversion, created if missing.
    """
    mirrorversion = session.query(MirrorVersion).filter(MirrorVersion.projectversion_id == projectversion.id).first()
    if mirrorversion:
        return mirrorversion
    mirror = session.query(Mirror).filter(Mirror.project_id == projectversion.project_id).first()
    if not mirror:
        mirror = Mirror(project_id=projectversion.project_id)
        session.add(mirror)
    mirrorversion = MirrorVersion(mirror=mirror, projectversion=projectversion)
    session.add(mirrorversion)
    return mirrorversion


def mirror_update_done(session, projectversion):
    """
    Called when a mirror update was successful: sets last_update, and locks the mirror unless it is rolling.
    Does not create a missing row (the build environments of a base mirror end in parallel), such a mirror is locked.
    """
    mirrorversion = session.query(MirrorVersion).filter(MirrorVersion.projectversion_id == projectversion.id).first()
    if mirrorversion:
        mirrorversion.last_update = datetime.now(timezone.utc)
    if not (mirrorversion and mirrorversion.rolling):
        projectversion.is_locked = True
