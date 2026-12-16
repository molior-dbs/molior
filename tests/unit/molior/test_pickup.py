"""
The pickup (molior/molior/pickup.py): starts the work which waits in the database, source builds, top builds and
build environments, in id order, while slots and repositories are free.

Runs on an in-memory SQLite database; the work itself (source build, preparation, build environment) is replaced by a
fake that records what was started.
"""
import asyncio
import importlib
import pkgutil

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
import molior.model  # noqa: E402
from molior.model.database import Base  # noqa: E402

for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.chroot import Chroot  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.model.sourepprover import SouRepProVer  # noqa: E402
from molior.molior import pickup as pickup_module  # noqa: E402
from molior.molior.scheduler import scheduler  # noqa: E402

NOW = datetime.now(timezone.utc)  # SQLite needs a datetime (the column default is the SQL now())


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    scheduler.retry_wait.clear()
    pickup_module.served.clear()
    pickup_module.preparing.clear()
    yield session
    session.close()


def repo(db, state="ready", n=1):
    r = SourceRepository(name=f"pkg{n}", url=f"https://git.example.com/pkg{n}.git", state=state)
    db.add(r)
    db.commit()
    return r


def top(db, r, state="building"):
    b = Build(createdstamp=NOW, buildtype="build", buildstate=state, sourcerepository=r, sourcename=r.name)
    db.add(b)
    db.commit()
    return b


def source(db, t, state="needs_build", pv=None):
    b = Build(createdstamp=NOW, buildtype="source", buildstate=state, parent=t, sourcerepository=t.sourcerepository,
              projectversions="{%d}" % pv if pv else None)
    db.add(b)
    db.commit()
    return b


def run_pickup(db, max_source=None, max_chroots=None, max_top=None):
    """Runs one pickup. Returns the started work: [("source", build_id), ("prepare", build_id), ("buildenv", ...)]."""
    started = []

    async def run_source_build(build_id, repo_id):
        started.append(("source", build_id))

    async def prepare_build(build_id, repo_id):
        started.append(("prepare", build_id))

    async def run_build_env(args):
        started.append(("buildenv", args[1]))

    cfg = MagicMock(max_parallel_source_builds=max_source, max_parallel_chroots=max_chroots,
                    max_parallel_top_builds=max_top)
    with patch.object(pickup_module, "run_source_build", run_source_build), \
         patch.object(pickup_module, "prepare_build", prepare_build), \
         patch.object(pickup_module, "run_build_env", run_build_env), \
         patch.object(pickup_module, "Configuration", lambda: cfg), \
         patch("molior.model.build.buildlog", AsyncMock()), patch("molior.model.build.buildlogdone", AsyncMock()), \
         patch("molior.model.build.notify", AsyncMock()):
        async def run():
            await pickup_module.pickup(db)
            await asyncio.sleep(0)  # the started work (ensure_future)
        asyncio.run(run())
    return started


def test_source_builds_start_in_id_order_while_slots_are_free(db):
    sources = [source(db, top(db, repo(db, n=n))) for n in range(4)]
    started = run_pickup(db, max_source=2)
    assert started == [("source", sources[0].id), ("source", sources[1].id)]
    assert [s.buildstate for s in sources] == ["building", "building", "needs_build", "needs_build"]
    assert [s.sourcerepository.state for s in sources] == ["busy", "busy", "ready", "ready"]
    # the next pickup (a source build ended): the slots are still used
    assert run_pickup(db, max_source=2) == []


def test_source_build_waits_for_its_repository(db):
    r = repo(db, state="busy")
    s = source(db, top(db, r))
    assert run_pickup(db) == []
    assert s.buildstate == "needs_build"
    r.state = "ready"
    db.commit()
    assert run_pickup(db) == [("source", s.id)]


def test_source_build_of_a_failed_top_build_is_not_started(db):
    s = source(db, top(db, repo(db), state="build_failed"))
    assert run_pickup(db) == []
    assert s.buildstate == "needs_build"


def test_top_builds_one_per_repository(db):
    r1, r2 = repo(db, n=1), repo(db, n=2)
    tops = [top(db, r1, "new"), top(db, r1, "new"), top(db, r2, "new")]
    assert run_pickup(db) == [("prepare", tops[0].id), ("prepare", tops[2].id)]
    assert [t.buildstate for t in tops] == ["building", "new", "building"]
    assert r1.state == "busy" and r2.state == "busy"


def test_top_builds_start_in_id_order_while_slots_are_free(db):
    """max_parallel_top_builds: the other top builds stay new until a preparation ends (it runs the pickup)."""
    tops = [top(db, repo(db, n=n), "new") for n in range(3)]
    assert run_pickup(db, max_top=2) == [("prepare", tops[0].id), ("prepare", tops[1].id)]
    assert [t.buildstate for t in tops] == ["building", "building", "new"]
    assert run_pickup(db, max_top=2) == []
    pickup_module.preparing.discard(tops[0].id)  # the preparation of the first one ended
    assert run_pickup(db, max_top=2) == [("prepare", tops[2].id)]


def test_top_build_waits_for_the_clone(db):
    t = top(db, repo(db, state="cloning"), "new")
    assert run_pickup(db) == []
    assert t.buildstate == "new"


def test_top_build_of_a_repository_in_error_fails(db):
    t = top(db, repo(db, state="error"), "new")
    assert run_pickup(db) == []
    assert t.buildstate == "build_failed"


def test_top_build_waiting_for_a_running_build_of_the_same_version_is_skipped(db):
    """RETRY: not prepared again by the pickup of its own preparation, but by the next one (something else ended)."""
    t = top(db, repo(db), "new")
    scheduler.retry_wait.add(t.id)
    assert run_pickup(db) == []
    scheduler.retry_wait.clear()
    assert run_pickup(db) == [("prepare", t.id)]


def test_source_builds_are_started_before_top_builds_of_the_same_repository(db):
    r = repo(db)
    s = source(db, top(db, r))
    t = top(db, r, "new")
    assert run_pickup(db) == [("source", s.id)]
    assert t.buildstate == "new"


def test_build_environments_start_while_slots_are_free(db):
    base = ProjectVersion(name="13", project=Project(name="trixie", is_mirror=True), mirror_distribution="trixie",
                          mirror_components="main")
    db.add(base)
    db.commit()
    builds = []
    for arch in ("amd64", "arm64", "armhf"):
        b = Build(createdstamp=NOW, buildtype="chroot", buildstate="scheduled", architecture=arch)
        db.add(b)
        db.commit()
        db.add(Chroot(basemirror_id=base.id, architecture=arch, build_id=b.id, ready=False))
        builds.append(b)
    db.commit()
    with patch.object(Chroot, "get_mirror_url", lambda self: "http://aptly/trixie/13"), \
         patch.object(Chroot, "get_mirror_keys", lambda self: "http://aptly/molior.asc"):
        started = run_pickup(db, max_chroots=2)
    assert started == [("buildenv", builds[0].id), ("buildenv", builds[1].id)]
    assert [b.buildstate for b in builds] == ["building", "building", "scheduled"]


def test_source_builds_of_projectversions_take_turns(db):
    """a copy (projectversion 1, many source builds) does not hold back the source build of projectversion 2"""
    copy = [source(db, top(db, repo(db, n=n)), pv=1) for n in range(3)]
    other = source(db, top(db, repo(db, n=10)), pv=2)
    started = run_pickup(db, max_source=2)
    assert started == [("source", copy[0].id), ("source", other.id)]


def test_source_builds_with_waiting_builds_start_first(db):
    """within a projectversion: the source build of the repository other deb builds wait for first"""
    pv = ProjectVersion(name="1", project=Project(name="proj"))
    db.add(pv)
    db.commit()
    first, second = repo(db, n=1), repo(db, n=2)
    plain = source(db, top(db, first), pv=pv.id)
    needed = source(db, top(db, second), pv=pv.id)
    # a deb build waiting for pkg2 (build_after), its source is built already
    waiter_src = Build(createdstamp=NOW, buildtype="source", buildstate="successful", parent=top(db, repo(db, n=3)))
    waiter = Build(createdstamp=NOW, buildtype="deb", buildstate="new", parent=waiter_src, projectversion=pv,
                   architecture="amd64")
    db.add(waiter)
    db.add(SouRepProVer(sourcerepository_id=second.id, projectversion_id=pv.id))
    db.commit()
    # varchar[] in PostgreSQL, read as a list; not written (the model column is a String), so set after the commit
    set_committed_value(waiter_src, "builddeps", ["pkg2"])
    started = run_pickup(db, max_source=1)
    assert started == [("source", needed.id)]
    assert plain.buildstate == "needs_build"
