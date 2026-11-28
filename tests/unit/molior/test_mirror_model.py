"""
Mirror rows (molior/model/mirror.py): get_mirrorversion, mirror_update_done and mirror_can_update (a mirror that
is not locked is rolling).

Runs on an in-memory SQLite database.
"""
import importlib
import pkgutil
from datetime import datetime, timezone

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import molior.model
from molior.model.database import Base

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.mirror import (  # noqa: E402
    Mirror, MirrorVersion, get_mirrorversion, mirror_can_update, mirror_update_done)
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def make_mirror(db, locked=False, with_row=False):
    """a mirror projectversion, with a mirrorversion row if with_row"""
    pv = ProjectVersion(name="1", project=Project(name="docker", is_mirror=True), is_locked=locked)
    db.add(pv)
    if with_row:
        db.add(MirrorVersion(mirror=Mirror(project=pv.project), projectversion=pv))
    db.commit()
    return pv


@pytest.mark.parametrize("locked", [False, True])
def test_update_done_keeps_the_lock(db, locked):
    pv = make_mirror(db, locked, with_row=True)
    mirror_update_done(db, pv)
    db.commit()
    assert pv.is_locked is locked
    assert db.query(MirrorVersion).one().last_update is not None


def test_update_done_without_row(db):
    pv = make_mirror(db)
    mirror_update_done(db, pv)
    db.commit()
    assert pv.is_locked is False
    assert db.query(MirrorVersion).count() == 0


@pytest.mark.parametrize("state,locked,allowed", [
    ("new", True, True),
    ("init_error", True, True),
    ("error", True, True),
    ("error", False, True),
    ("ready", False, True),   # rolling
    ("ready", True, False),   # locked
    ("updating", False, False),
    ("publishing", False, False),
    ("created", False, False),
])
def test_mirror_can_update(state, locked, allowed):
    assert mirror_can_update(ProjectVersion(mirror_state=state, is_locked=locked)) is allowed


def test_get_mirrorversion_creates_the_rows_once(db):
    pv = make_mirror(db)
    first = get_mirrorversion(db, pv)
    db.commit()
    assert get_mirrorversion(db, pv) is first
    assert first.autoupdate is False
    assert db.query(Mirror).one().project_id == pv.project_id
    # a second version of the mirror shares the mirror row
    pv2 = ProjectVersion(name="2", project=pv.project)
    db.add(pv2)
    get_mirrorversion(db, pv2)
    db.commit()
    assert db.query(Mirror).count() == 1
    assert db.query(MirrorVersion).count() == 2


def test_get_mirror_build_takes_the_build_of_the_mirror(db):
    """the mirror task finds the build of its own mirror (not any mirror build), the latest one or the given one"""
    from molior.model.build import Build
    from molior.molior.worker_aptly import get_mirror_build
    pv = make_mirror(db)
    other = ProjectVersion(name="2", project=Project(name="other", is_mirror=True))
    db.add(other)
    db.commit()
    now = datetime.now(timezone.utc)  # the column default "now()" is for postgres
    builds = [Build(buildtype=t, projectversion_id=p.id, createdstamp=now) for p, t in (
        (other, "mirror"), (pv, "mirror"), (pv, "chroot"), (pv, "mirror"), (other, "mirror"))]
    db.add_all(builds)
    db.commit()
    assert get_mirror_build(db, pv.id) is builds[3]
    assert get_mirror_build(db, pv.id, builds[1].id) is builds[1]
    assert get_mirror_build(db, pv.id, builds[0].id) is None  # a build of another mirror
    assert get_mirror_build(db, pv.id, builds[2].id) is None  # not a mirror build
