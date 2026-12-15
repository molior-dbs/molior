"""
Retention of builds (molior/molior/aptly_cleanup.py): after the publish of a deb build (retention_cleanup) and in the
weekly cleanup (weekly_cleanup_selection, CleanupTask).

A version is successful if all its deb builds (all architectures) are successful. The newest
retention_successful_builds successful versions of a source are kept in a projectversion, the older ones are deleted.
A source build is shared by the projectversions it was built for.

Runs on an in-memory SQLite database, the build logs are not written.
"""
import asyncio
import importlib
import pkgutil

from contextlib import contextmanager
from concurrent.futures import Executor, Future
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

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
from molior.model.debianpackage import Debianpackage  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.molior import publisher, aptly_cleanup  # noqa: E402

NOW = datetime.now(timezone.utc)  # SQLite needs a datetime (the column default is the SQL now())


@pytest.fixture
def db():
    # the cleanup build is created without createdstamp, the column default is the SQL now() of PostgreSQL
    column = Build.__table__.c.createdstamp
    default = column.default
    column.default = None
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    column.default = default


@pytest.fixture
def repo(db):
    repo = SourceRepository(name="pkg", url="https://git.example.com/pkg.git")
    db.add(repo)
    db.commit()
    return repo


def projectversion(db, name, keep, failed_days=7, locked=False):
    pv = ProjectVersion(name=name, project=Project(name="proj-" + name), retention_successful_builds=keep,
                        retention_failed_builds=failed_days, is_locked=locked)
    db.add(pv)
    db.commit()
    return pv


def version(db, repo, ver, debs, is_ci=False, days_ago=0):
    """A top build, its source build and the given deb builds, debs: list of (projectversion, arch, buildstate)."""
    common = dict(createdstamp=NOW, endstamp=NOW - timedelta(days=days_ago), sourcename="pkg", version=ver,
                  sourcerepository=repo, is_ci=is_ci)
    top = Build(buildtype="build", buildstate="successful", **common)
    src = Build(buildtype="source", buildstate="successful", parent=top,
                debianpackages=[Debianpackage(name="pkg", suffix="dsc")], **common)
    result = []
    for pv, arch, state in debs:
        result.append(Build(buildtype="deb", buildstate=state, parent=src, projectversion=pv, architecture=arch,
                            debianpackages=[Debianpackage(name="pkg", suffix=arch)], **common))
    db.add(top)
    db.commit()
    return result


def publish(db, deb):
    """retention_cleanup in the publish of deb, then the selected builds are deleted as in the publish batch."""
    deb.buildstate = "publishing"
    db.commit()
    with patch.object(aptly_cleanup, "buildlog", AsyncMock()):
        ids, packages = asyncio.run(aptly_cleanup.retention_cleanup(db, deb))
    for build_id in ids:
        build = db.get(Build, build_id)
        build.debianpackages = []
        db.delete(build)
    deb.buildstate = "successful"
    db.commit()
    return ids, packages


def debs_of(db, pv):
    return {(b.version, b.architecture, b.buildstate)
            for b in db.query(Build).filter(Build.buildtype == "deb", Build.projectversion_id == pv.id)}


def test_newest_versions_are_kept(db, repo):
    pv = projectversion(db, "1", keep=3)
    for n in range(5):
        deb, = version(db, repo, "1.%d" % n, [(pv, "amd64", "publishing")])
        publish(db, deb)
        assert {v for v, _, _ in debs_of(db, pv)} == {"1.%d" % i for i in range(max(0, n - 2), n + 1)}


def test_version_is_successful_only_if_all_architectures_are(db, repo):
    pv = projectversion(db, "1", keep=1)
    version(db, repo, "1.0", [(pv, "amd64", "successful"), (pv, "arm64", "successful")])

    amd64, _ = version(db, repo, "1.1", [(pv, "amd64", "publishing"), (pv, "arm64", "build_failed")])
    ids, _ = publish(db, amd64)
    assert ids == []

    _, arm64 = version(db, repo, "1.2", [(pv, "amd64", "successful"), (pv, "arm64", "publishing")])
    publish(db, arm64)
    # 1.0 and the successful deb build of 1.1 are deleted, the failed one is left to the weekly cleanup
    assert debs_of(db, pv) == {("1.1", "arm64", "build_failed"), ("1.2", "amd64", "successful"),
                               ("1.2", "arm64", "successful")}


def test_source_and_top_build_are_deleted_with_their_last_deb_build(db, repo):
    pv = projectversion(db, "1", keep=1)
    old = version(db, repo, "1.0", [(pv, "amd64", "successful"), (pv, "arm64", "successful")])
    debs, src, top = {old[0].id, old[1].id}, old[0].parent.id, old[0].parent.parent.id

    _, arm64 = version(db, repo, "1.1", [(pv, "amd64", "successful"), (pv, "arm64", "publishing")])
    ids, packages = publish(db, arm64)
    # the deb builds first, then the source build, then the top build (foreign key parent_id)
    assert set(ids[:2]) == debs and ids[2:] == [src, top]
    assert sorted(packages) == [("pkg", "1.0", "amd64"), ("pkg", "1.0", "arm64"), ("pkg", "1.0", "source")]
    assert {v for v, _, _ in debs_of(db, pv)} == {"1.1"}


def test_source_build_of_several_projectversions(db, repo):
    pv = projectversion(db, "1", keep=1)
    other = projectversion(db, "2", keep=1)
    old, in_other = version(db, repo, "1.0", [(pv, "amd64", "successful"), (other, "amd64", "successful")])
    old_id, src_id, top_id = old.id, old.parent.id, old.parent.parent.id

    new, = version(db, repo, "1.1", [(pv, "amd64", "publishing")])
    ids, packages = publish(db, new)
    assert ids == [old_id]
    # the source package is removed from the repository of pv, the source build stays for the other projectversion
    assert ("pkg", "1.0", "source") in packages
    assert debs_of(db, other) == {("1.0", "amd64", "successful")}
    assert db.get(Build, src_id) is not None
    assert db.get(Build, top_id) is not None


def test_unfinished_and_ci_builds_are_not_deleted(db, repo):
    pv = projectversion(db, "1", keep=1)
    version(db, repo, "1.0", [(pv, "amd64", "successful"), (pv, "arm64", "building")])
    version(db, repo, "1.1+git1", [(pv, "amd64", "successful")], is_ci=True)

    new, = version(db, repo, "1.2", [(pv, "amd64", "publishing")])
    ids, _ = publish(db, new)
    assert ids == []


# ---------------------------------------------------------------- weekly cleanup

def selected(db, cleanup_max=100):
    units = aptly_cleanup.weekly_cleanup_selection(db, NOW, cleanup_max)
    return [(pv.name, version, sorted((d.architecture, d.buildstate) for d in debs)) for pv, _, version, debs in units]


def test_weekly_keeps_newest_successful_versions(db, repo):
    pv = projectversion(db, "1", keep=2)
    for n in range(5):
        version(db, repo, "1.%d" % n, [(pv, "amd64", "successful"), (pv, "arm64", "successful")])
    ok = [("amd64", "successful"), ("arm64", "successful")]
    assert selected(db) == [("1", "1.0", ok), ("1", "1.1", ok), ("1", "1.2", ok)]


def test_weekly_partly_failed_version(db, repo):
    pv = projectversion(db, "1", keep=1, failed_days=7)
    version(db, repo, "1.0", [(pv, "amd64", "successful"), (pv, "arm64", "successful")])
    version(db, repo, "1.1", [(pv, "amd64", "successful"), (pv, "arm64", "build_failed")], days_ago=30)
    # 1.1 is not successful, 1.0 is the newest successful version; the failed build of 1.1 is not deleted while
    # its successful amd64 build is left (1.1 would become successful)
    assert selected(db) == []

    version(db, repo, "1.2", [(pv, "amd64", "successful"), (pv, "arm64", "successful")])
    # now 1.0 and 1.1 are old: the successful builds go, and the failed build of 1.1 with them (30 > 7 days)
    assert selected(db) == [("1", "1.0", [("amd64", "successful"), ("arm64", "successful")]),
                            ("1", "1.1", [("amd64", "successful"), ("arm64", "build_failed")])]


def test_weekly_failed_builds_use_their_own_projectversion(db, repo):
    short = projectversion(db, "1", keep=1, failed_days=3)
    long = projectversion(db, "2", keep=1, failed_days=30)
    version(db, repo, "1.0", [(short, "amd64", "build_failed"), (long, "amd64", "build_failed")], days_ago=10)
    assert selected(db) == [("1", "1.0", [("amd64", "build_failed")])]


def test_weekly_skips_locked_and_ci_and_zero_retention(db, repo):
    locked = projectversion(db, "1", keep=1, locked=True)
    zero = projectversion(db, "2", keep=0, failed_days=0)
    ci = projectversion(db, "3", keep=1)
    for n in range(3):
        version(db, repo, "1.%d" % n, [(locked, "amd64", "successful"), (zero, "amd64", "successful")])
        version(db, repo, "1.%d" % n, [(zero, "amd64", "build_failed")], days_ago=100)
        version(db, repo, "1.%d+git1" % n, [(ci, "amd64", "successful")], is_ci=True)
    assert selected(db) == []


def test_weekly_cleanup_max_deletes_the_oldest(db, repo):
    pv = projectversion(db, "1", keep=1)
    for n in range(5):
        version(db, repo, "1.%d" % n, [(pv, "amd64", "successful")])
    assert [v for _, v, _ in selected(db, cleanup_max=2)] == ["1.0", "1.1"]


class InlineExecutor(Executor):
    """runs the functions given to run_in_executor in the calling thread"""

    def submit(self, fn, *args, **kwargs):
        future = Future()
        future.set_result(fn(*args, **kwargs))
        return future


@contextmanager
def weekly_run(db, remove_ok=True, dryrun="false"):
    """Runs CleanupTask on the test database, aptly is mocked."""
    db.add(aptly_cleanup.MetaData(name="cleanup_active", value="true"))
    if dryrun is not None:
        db.add(aptly_cleanup.MetaData(name="cleanup_dryrun", value=dryrun))
    db.commit()

    class TestSession:
        def __enter__(self):
            return db

        def __exit__(self, *args):
            pass

    repos = {}

    def repository(base, base_version, project, project_version, archs, publish_s3=None):
        repo = MagicMock(remove_packages=AsyncMock(return_value=remove_ok), republish=AsyncMock(return_value=True),
                         is_published=AsyncMock(return_value=True))
        repos[project_version] = repo
        return repo

    aptly = MagicMock(cleanup=AsyncMock(return_value=True))
    with patch.object(aptly_cleanup, "Session", TestSession), \
         patch.object(aptly_cleanup, "DebianRepository", side_effect=repository), \
         patch.object(aptly_cleanup, "get_aptly_connection", return_value=aptly), \
         patch.object(aptly_cleanup, "buildlog", AsyncMock()), \
         patch.object(aptly_cleanup, "executor", InlineExecutor()), \
         patch.object(publisher, "buildlogtitle", AsyncMock()), \
         patch.object(publisher, "buildlogdone", AsyncMock()), \
         patch("molior.model.build.buildlog_header"), patch("molior.model.build.notify", AsyncMock()), \
         patch("molior.model.build.buildlog", AsyncMock()), patch("molior.model.build.buildlogtitle", AsyncMock()):
        # the selection and the deletes run in the thread pool of the worker; the test session is used in one thread
        asyncio.run(aptly_cleanup.CleanupTask().run())
        yield repos, aptly


def with_basemirror(db, *pvs):
    base = ProjectVersion(name="13", project=Project(name="trixie", is_mirror=True), mirror_architectures="{amd64}")
    for pv in pvs:
        pv.basemirror = base
        pv.mirror_architectures = "{amd64}"
    db.commit()


def test_weekly_cleanup_deletes_builds_and_packages(db, repo):
    pv = projectversion(db, "1", keep=1)
    other = projectversion(db, "2", keep=1)
    with_basemirror(db, pv, other)
    old, shared = version(db, repo, "1.0", [(pv, "amd64", "successful"), (other, "amd64", "successful")])
    src_id = old.parent.id
    version(db, repo, "1.1", [(pv, "amd64", "successful")])

    with weekly_run(db) as (repos, aptly):
        repos["1"].remove_packages.assert_awaited_once()
        assert sorted(repos["1"].remove_packages.await_args.args[0]) == [("pkg", "1.0", "amd64"),
                                                                         ("pkg", "1.0", "source")]
        repos["1"].republish.assert_awaited_once()
        assert "2" not in repos
        aptly.cleanup.assert_awaited_once()
    assert debs_of(db, pv) == {("1.1", "amd64", "successful")}
    assert debs_of(db, other) == {("1.0", "amd64", "successful")}
    assert db.get(Build, src_id) is not None  # still used by the other projectversion
    cleanup = db.query(Build).filter(Build.buildtype == "cleanup").one()
    assert cleanup.buildstate == "successful"


def test_weekly_cleanup_keeps_builds_if_removing_packages_fails(db, repo):
    pv = projectversion(db, "1", keep=1)
    with_basemirror(db, pv)
    version(db, repo, "1.0", [(pv, "amd64", "successful")])
    version(db, repo, "1.1", [(pv, "amd64", "successful")])

    with weekly_run(db, remove_ok=False):
        pass
    assert {v for v, _, _ in debs_of(db, pv)} == {"1.0", "1.1"}
    cleanup = db.query(Build).filter(Build.buildtype == "cleanup").one()
    assert cleanup.buildstate == "build_failed"


@pytest.mark.parametrize("dryrun", ["true", None])  # None: no metadata, dry run by default
def test_weekly_cleanup_dry_run_deletes_nothing(db, repo, dryrun):
    pv = projectversion(db, "1", keep=1)
    with_basemirror(db, pv)
    version(db, repo, "1.0", [(pv, "amd64", "successful")])
    version(db, repo, "1.1", [(pv, "amd64", "successful")])
    builds = db.query(Build).count()

    with weekly_run(db, dryrun=dryrun) as (repos, aptly):
        assert repos == {}
        aptly.cleanup.assert_not_awaited()
        logged = "".join(c.args[1] for c in aptly_cleanup.buildlog.await_args_list)
    assert "dry run" in logged and "proj-1/1: 1 version(s)" in logged
    assert "  pkg 1.0: source pkg, binary pkg, builds #" in logged
    assert db.query(Build).count() == builds + 1  # only the cleanup build
    cleanup = db.query(Build).filter(Build.buildtype == "cleanup").one()
    assert cleanup.buildstate == "successful"
