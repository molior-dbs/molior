"""
"Rebuild Environments" of a base mirror (POST /api2/mirror/{name}/{version}/buildenv,
molior/fastapi/routers/v2/mirror.py): a new mirror build with new chroot builds below it. The existing chroot entry
of each architecture is reused (one entry per base mirror and architecture), it is not ready while its build runs,
so that the builds of the base mirror wait.

Runs on an in-memory SQLite database, the build logs, notifications and queued tasks are not written.
"""
import asyncio
import importlib
import pkgutil

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# fastapi is in the molior image (molior:dev), not in molior-base:dev
fastapi = pytest.importorskip("fastapi")
HTTPException = fastapi.HTTPException
import molior.model  # noqa: E402
from molior.model.database import Base  # noqa: E402

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.chroot import Chroot  # noqa: E402
from molior.model.mirror import Mirror, MirrorVersion  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.fastapi.routers.v2 import mirror as mirror_router  # noqa: E402
from molior.molior import scheduler as scheduler_module  # noqa: E402
from molior.molior import aptly_mirror  # noqa: E402

NOW = datetime.now(timezone.utc)  # SQLite needs a datetime (the column default is the SQL now())
ADMIN = SimpleNamespace(is_admin=True, username="admin")


@pytest.fixture
def db():
    # the builds are created without createdstamp, the column default is the SQL now() of PostgreSQL
    column = Build.__table__.c.createdstamp
    default = column.default
    column.default = None
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    column.default = default


def basemirror(db, state="ready", is_locked=False, chroots=(("amd64", 1), ("arm64", 1))):
    """A base mirror trixie/13 with its old mirror build, and the given (architecture, number of entries) chroots."""
    project = Project(name="trixie", is_mirror=True)
    mirror = ProjectVersion(name="13", project=project,
                            mirror_architectures="{amd64,arm64}", mirror_distribution="trixie",
                            mirror_components="main", mirror_state=state, is_locked=is_locked)
    db.add(MirrorVersion(mirror=Mirror(project=project), projectversion=mirror, is_basemirror=True))
    db.add(mirror)
    db.commit()
    old = Build(createdstamp=NOW, buildtype="mirror", buildstate="successful", projectversion_id=mirror.id)
    db.add(old)
    db.commit()
    for arch, count in chroots:
        for _ in range(count):
            chroot_build = Build(createdstamp=NOW, buildtype="chroot", buildstate="successful", architecture=arch,
                                 parent_id=old.id, projectversion_id=mirror.id)
            db.add(chroot_build)
            db.commit()
            db.add(Chroot(basemirror_id=mirror.id, architecture=arch, build_id=chroot_build.id, ready=True))
    db.commit()
    return mirror, old


def rebuild(db, user=ADMIN):
    enqueue_task = AsyncMock()
    scheduler_module.scheduler.pickup_queued = False
    with patch.object(scheduler_module, "enqueue_task", enqueue_task), \
         patch.object(Chroot, "get_mirror_url", lambda self: "http://aptly/trixie/13"), \
         patch.object(Chroot, "get_mirror_keys", lambda self: "http://aptly/molior.asc"), \
         patch("molior.model.build.buildlog_header"), patch("molior.model.build.notify", AsyncMock()), \
         patch("molior.model.build.buildlog", AsyncMock()), patch("molior.model.build.buildlogtitle", AsyncMock()), \
         patch("molior.model.build.buildlogdone", AsyncMock()), patch.object(aptly_mirror, "buildlog", AsyncMock()), \
         patch("molior.model.projectversion.notify", AsyncMock()):
        result = asyncio.run(mirror_router.rebuild_buildenv("trixie", "13", current_user=user, db=db))
    return result, enqueue_task


@pytest.mark.parametrize("is_locked", [False, True])
def test_rebuild_creates_a_new_mirror_build_with_new_chroot_builds(db, is_locked):
    mirror, old = basemirror(db, is_locked=is_locked)
    old_chroot_builds = {b.id for b in db.query(Build).filter(Build.buildtype == "chroot")}
    result, enqueue_task = rebuild(db)

    new = db.query(Build).filter(Build.buildtype == "mirror", Build.id != old.id).one()
    assert result == {"build_id": new.id}
    assert new.title == "Rebuild Environments"
    assert new.projectversion_id == mirror.id
    chroot_builds = db.query(Build).filter(Build.parent_id == new.id).all()
    assert sorted(b.architecture for b in chroot_builds) == ["amd64", "arm64"]
    assert all(b.buildtype == "chroot" and b.id not in old_chroot_builds for b in chroot_builds)
    # the old builds are kept as they are
    assert old.buildstate == "successful"
    assert all(b.buildstate == "successful" for b in db.query(Build).filter(Build.id.in_(old_chroot_builds)))
    # one chroot entry per architecture, for the new build, not ready while it builds
    chroots = db.query(Chroot).filter(Chroot.basemirror_id == mirror.id).all()
    assert sorted((c.architecture, c.build_id) for c in chroots) == sorted((b.architecture, b.id) for b in chroot_builds)
    assert not any(c.ready for c in chroots)
    assert mirror.mirror_state == "updating"
    # the pickup starts the scheduled chroot builds (max_parallel_chroots)
    assert all(b.buildstate == "scheduled" for b in chroot_builds)
    assert [repr(c.args[0]) for c in enqueue_task.call_args_list] == ["PickupTask()"]


def test_rebuild_removes_duplicate_chroot_entries(db):
    mirror, _ = basemirror(db, chroots=(("amd64", 2), ("arm64", 1)))
    rebuild(db)
    chroots = db.query(Chroot).filter(Chroot.basemirror_id == mirror.id).all()
    assert sorted(c.architecture for c in chroots) == ["amd64", "arm64"]


def test_rebuild_of_a_mirror_in_error(db):
    mirror, _ = basemirror(db, state="error")
    result, _ = rebuild(db)
    assert result["build_id"]
    assert mirror.mirror_state == "updating"


@pytest.mark.parametrize("state", ["new", "init_error", "created", "updating", "publishing"])
def test_rebuild_needs_a_ready_or_failed_mirror(db, state):
    basemirror(db, state=state)
    with pytest.raises(HTTPException) as exc:
        rebuild(db)
    assert exc.value.status_code == 400
    assert db.query(Build).filter(Build.buildtype == "mirror").count() == 1


@pytest.mark.parametrize("buildstate", ["new", "needs_build", "scheduled", "building", "needs_publish", "publishing"])
def test_rebuild_while_a_chroot_build_runs(db, buildstate):
    mirror, old = basemirror(db, state="error")
    db.query(Build).filter(Build.buildtype == "chroot").first().buildstate = buildstate
    db.commit()
    with pytest.raises(HTTPException) as exc:
        rebuild(db)
    assert exc.value.status_code == 400
    assert db.query(Build).filter(Build.buildtype == "mirror").count() == 1


def test_rebuild_of_a_mirror_that_is_not_a_base_mirror(db):
    mirror, _ = basemirror(db)
    mirror.mirrorversion.is_basemirror = False
    db.commit()
    with pytest.raises(HTTPException) as exc:
        rebuild(db)
    assert exc.value.status_code == 400


def test_rebuild_of_an_unknown_mirror(db):
    with pytest.raises(HTTPException) as exc:
        rebuild(db)
    assert exc.value.status_code == 404


def test_rebuild_needs_admin():
    route = next(r for r in mirror_router.router.routes if r.path.endswith("/mirror/{name}/{version}/buildenv"))
    assert route.methods == {"POST"}
    assert [d.call for d in route.dependant.dependencies if d.name == "current_user"] == [mirror_router.require_admin]
