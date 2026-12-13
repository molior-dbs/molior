"""
Prevents building older versions (molior/molior/versions.py), used for the builds from git (CreateBuilds) and the
external uploads (_finalize_extbuild).

A build (release or CI) of a version lower than the latest release deb build of the same source in a projectversion
is refused, also if that build failed. CI builds do not count as the latest build.

Runs on an in-memory SQLite database, the versions are compared with dpkg.
"""
import asyncio
import importlib
import pkgutil
import shutil

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
if not shutil.which("dpkg"):
    pytest.skip("dpkg is needed", allow_module_level=True)
import molior.model  # noqa: E402
from molior.model.database import Base  # noqa: E402

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.molior.versions import older_version  # noqa: E402


@pytest.fixture
def db():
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
def pv(db):
    pv = ProjectVersion(name="1", project=Project(name="proj"))
    db.add(pv)
    db.commit()
    return pv


@pytest.fixture
def repo(db):
    repo = SourceRepository(name="pkg", url="https://git.example.com/pkg.git")
    db.add(repo)
    db.commit()
    return repo


def deb(db, pv, version, repo=None, state="successful", is_ci=False, sourcename="pkg"):
    build = Build(buildtype="deb", buildstate=state, version=version, sourcename=sourcename, is_ci=is_ci,
                  sourcerepository=repo, projectversion=pv, architecture="amd64")
    db.add(build)
    db.commit()
    return build


def refused(db, pv, version, repo=None, sourcename="pkg", exclude_parent_id=None):
    return asyncio.run(older_version(db, version, pv.id, sourcerepository_id=repo.id if repo else None,
                                     sourcename=sourcename, exclude_parent_id=exclude_parent_id))


def test_first_build(db, pv, repo):
    assert refused(db, pv, "1.0", repo) is None


@pytest.mark.parametrize("version", ["1.1", "1.2", "1.1+fix1", "2.0~rc1"])
def test_same_or_higher_version(db, pv, repo, version):
    deb(db, pv, "1.1", repo)
    assert refused(db, pv, version, repo) is None


@pytest.mark.parametrize("version", ["1.0", "1.1~rc1", "1.0.99"])
def test_lower_version_is_refused(db, pv, repo, version):
    deb(db, pv, "1.1", repo)
    assert refused(db, pv, version, repo) == "1.1"


def test_failed_higher_version_blocks(db, pv, repo):
    deb(db, pv, "1.1", repo, state="build_failed")
    assert refused(db, pv, "1.0", repo) == "1.1"


def test_latest_build_counts(db, pv, repo):
    deb(db, pv, "2.0", repo)
    deb(db, pv, "1.0", repo)    # built before the check existed
    assert refused(db, pv, "1.5", repo) is None
    assert refused(db, pv, "0.9", repo) == "1.0"


def test_ci_build_does_not_block_the_release(db, pv, repo):
    deb(db, pv, "1.0", repo)
    deb(db, pv, "1.1+git20260101120000.abcdef", repo, is_ci=True)
    assert refused(db, pv, "1.1", repo) is None
    assert refused(db, pv, "0.9", repo) == "1.0"


def test_other_projectversion_and_repository(db, pv, repo):
    other_pv = ProjectVersion(name="2", project=pv.project)
    other_repo = SourceRepository(name="other", url="https://git.example.com/other.git")
    db.add_all([other_pv, other_repo])
    db.commit()
    deb(db, other_pv, "2.0", repo)
    deb(db, pv, "2.0", other_repo)
    assert refused(db, pv, "1.0", repo) is None


def test_upload_by_sourcename(db, pv, repo):
    deb(db, pv, "1.1", sourcename="hello")
    deb(db, pv, "3.0", repo, sourcename="other")
    assert refused(db, pv, "1.0", sourcename="hello") == "1.1"
    assert refused(db, pv, "1.2", sourcename="hello") is None


def test_upload_skips_its_own_builds(db, pv):
    deb(db, pv, "1.1", sourcename="hello")
    src = Build(buildtype="source", buildstate="new", version="1.0", sourcename="hello")
    db.add(src)
    db.commit()
    upload = deb(db, pv, "1.0", sourcename="hello", state="new")
    upload.parent_id = src.id
    db.commit()
    assert refused(db, pv, "1.0", sourcename="hello") is None    # compared with its own deb build
    assert refused(db, pv, "1.0", sourcename="hello", exclude_parent_id=src.id) == "1.1"
