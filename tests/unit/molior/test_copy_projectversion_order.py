"""
Copy of a projectversion with "build latest" (POST /api2/project/{p}/{v}/copy, copy_projectversion in
molior/fastapi/routers/v2/projectversion.py): the copy build is created first, then the builds of the latest versions,
so that the copy is listed before its rebuilds.

Runs on an in-memory SQLite database, the build logs and notifications are not written.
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
pytest.importorskip("fastapi")
import molior.model  # noqa: E402
from molior.model.database import Base  # noqa: E402

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.mirror import Mirror, MirrorVersion  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.fastapi.routers.v2 import projectversion as pv_router  # noqa: E402
from molior.molior import scheduler as scheduler_module  # noqa: E402

NOW = datetime.now(timezone.utc)  # SQLite needs a datetime (the column default is the SQL now())


@pytest.fixture
def db():
    # the router creates the builds without createdstamp, the column default is the SQL now() of PostgreSQL
    column = Build.__table__.c.createdstamp
    default = column.default
    column.default = None
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    column.default = default


def copy(db):
    """
    Copies proj/1 (repositories pkg0 to pkg2, latest build 1.0 each) with "build latest". Returns the result, the queued
    init task and the new top builds by id.
    """
    trixie = Project(name="trixie", is_mirror=True)
    base = ProjectVersion(name="13", project=trixie, mirror_architectures="{amd64}",
                          mirror_state="ready")
    db.add(MirrorVersion(mirror=Mirror(project=trixie), projectversion=base, is_basemirror=True))
    repos = [SourceRepository(name="pkg%d" % n, url="https://git.example.com/pkg%d.git" % n) for n in range(3)]
    pv = ProjectVersion(name="1", project=Project(name="proj"), basemirror=base, mirror_architectures="{amd64}",
                        sourcerepositories=repos)
    db.add(pv)
    db.commit()
    latest = []
    for repo in repos:
        top = Build(createdstamp=NOW, buildtype="build", buildstate="successful", sourcename=repo.name,
                    version="1.0", sourcerepository=repo)
        src = Build(createdstamp=NOW, buildtype="source", buildstate="successful", parent=top)
        deb = Build(createdstamp=NOW, buildtype="deb", buildstate="successful", parent=src, sourcerepository=repo,
                    sourcename=repo.name)
        db.add(deb)
        deb.projectversion = pv
        latest.append(deb)
    db.commit()

    body = pv_router.CopyBody(name="2", basemirror="trixie/13", architectures=["amd64"], buildlatest=True)
    enqueue = AsyncMock()
    with patch.object(pv_router, "_latest_project_builds", return_value=latest), \
         patch.object(scheduler_module, "enqueue_aptly", enqueue), \
         patch("molior.model.build.buildlog_header"), patch("molior.model.build.notify", AsyncMock()), \
         patch("molior.model.build.buildlog", AsyncMock()), patch("molior.model.build.buildlogtitle", AsyncMock()):
        result = asyncio.run(pv_router.copy_projectversion("proj", "1", body, current_user=SimpleNamespace(), db=db))
    tops = db.query(Build).filter(Build.id.in_(result["rebuild_ids"])).order_by(Build.id).all()
    return result, enqueue.await_args.args[0], tops, latest


def test_copy_build_is_created_before_the_rebuilds(db):
    result, task, tops, _ = copy(db)
    assert len(result["rebuild_ids"]) == 3
    assert all(result["build_id"] < rebuild_id for rebuild_id in result["rebuild_ids"])
    # the rebuilds are started after the copy (init_repository)
    assert [task.trigger_builds, task.build_id] == [result["rebuild_ids"], result["build_id"]]
    assert all(top.buildstate == "new" and top.targets == "{proj/2}" for top in tops)


def test_rebuilds_with_most_dependants_are_created_first(db):
    """pkg2 is waited for by pkg0 and pkg1, pkg1 by pkg0: the pickup starts builds in id order"""
    counts = {}

    def dependants(db, pv, topbuilds):
        counts.update({top.sourcename: top.sourcerepository_id for top, _ in topbuilds})
        return {counts["pkg2"]: 2, counts["pkg1"]: 1}

    with patch.object(pv_router, "_copy_dependants", dependants):
        _, _, tops, _ = copy(db)
    assert [top.sourcename for top in tops] == ["pkg2", "pkg1", "pkg0"]


def test_dependants_count_the_copied_repositories_waiting_directly_and_through_others():
    repos = {name: SimpleNamespace(id=n) for n, name in enumerate(["pkg0", "pkg1", "pkg2", "other", "pkg4"])}

    def latest(n, builddeps):
        return SimpleNamespace(sourcerepository_id=n), SimpleNamespace(builddeps=builddeps)

    topbuilds = [latest(0, ["pkg1", "pkg2", "other", "unknown"]), latest(1, ["pkg2"]), latest(2, ["pkg2"]),
                 latest(4, ["pkg0"])]
    pv = SimpleNamespace(id=1, dependencies=[])
    with patch.object(pv_router, "find_buildorder_repo", lambda db, dep, pvs: repos.get(dep)):
        # other: not copied; unknown: not found; pkg2 on itself: not counted
        # pkg2: pkg0 and pkg1 directly, pkg4 through pkg0 (pkg0 once, also through pkg1)
        assert pv_router._copy_dependants(None, pv, topbuilds) == {0: 1, 1: 2, 2: 3}
