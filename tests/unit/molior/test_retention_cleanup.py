"""
Retention of successful versions in the publish of a deb build (retention_cleanup in molior/molior/worker_aptly.py).

A version is successful if all its deb builds (all architectures) are successful. The newest
retention_successful_builds successful versions of a source are kept in a projectversion, the older ones are deleted.
A source build is shared by the projectversions it was built for.

Runs on an in-memory SQLite database, the build logs are not written.
"""
import asyncio
import importlib
import pkgutil

from datetime import datetime, timezone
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
from molior.model.debianpackage import Debianpackage  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.molior import worker_aptly  # noqa: E402

NOW = datetime.now(timezone.utc)  # SQLite needs a datetime (the column default is the SQL now())


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def repo(db):
    repo = SourceRepository(name="pkg", url="https://git.example.com/pkg.git")
    db.add(repo)
    db.commit()
    return repo


def projectversion(db, name, keep):
    pv = ProjectVersion(name=name, project=Project(name="proj-" + name), retention_successful_builds=keep)
    db.add(pv)
    db.commit()
    return pv


def version(db, repo, ver, debs, is_ci=False):
    """A top build, its source build and the given deb builds, debs: list of (projectversion, arch, buildstate)."""
    common = dict(createdstamp=NOW, sourcename="pkg", version=ver, sourcerepository=repo, is_ci=is_ci)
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
    """retention_cleanup in the publish of deb, then the selected builds are deleted as in _publish."""
    deb.buildstate = "publishing"
    db.commit()
    with patch.object(worker_aptly, "buildlog", AsyncMock()):
        ids, packages = asyncio.run(worker_aptly.retention_cleanup(db, deb))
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
