"""
Prevents building older versions (molior/molior/versions.py), used for the builds from git (CreateBuilds) and the
external uploads (_finalize_extbuild). The re-release of out of date builds (version +u<N>, exact commit).

A build (release or CI) of a version lower than the latest release deb build of the same source in a projectversion
is refused, also if that build failed. CI builds do not count as the latest build. A CI build without a given version
is based on the latest release if debian/changelog is lower.

Runs on an in-memory SQLite database, the versions are compared with dpkg.
"""
import asyncio
import importlib
from unittest.mock import AsyncMock, MagicMock, patch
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
from molior.model.projectversiondependency import ProjectVersionDependency  # noqa: E402
from molior.molior import rerelease  # noqa: E402
from molior.molior.versions import (  # noqa: E402
    ci_base_version, latest_failed_builds, mark_replaced_ci_builds, older_version, rerelease_candidates, rerelease_version,
    version_lower)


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


def deb(db, pv, version, repo=None, state="successful", is_ci=False, sourcename="pkg", architecture="amd64"):
    build = Build(buildtype="deb", buildstate=state, version=version, sourcename=sourcename, is_ci=is_ci,
                  sourcerepository=repo, projectversion=pv, architecture=architecture)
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


@pytest.mark.parametrize("changelog, expected", [
    ("0.9", "1.1"),       # branch with an older debian/changelog: based on the highest latest release
    ("1.1", "1.1"),       # the released version: 1.1+git... is newer
    ("1.2", "1.2"),       # a newer debian/changelog is kept
])
def test_ci_base_version(db, pv, repo, changelog, expected):
    other_pv = ProjectVersion(name="2", project=pv.project)
    db.add(other_pv)
    db.commit()
    deb(db, pv, "1.0", repo)
    deb(db, other_pv, "1.1", repo)
    deb(db, other_pv, "1.5+git20260101120000.abcdef", repo, is_ci=True)    # CI builds do not count
    assert asyncio.run(ci_base_version(db, changelog, [pv.id, other_pv.id], repo.id)) == expected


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


COMMIT = "f2b79d9282f7095acfa5c3d537148f0ad77f6aee"


@pytest.mark.parametrize("version, taken, expected", [
    ("1.0-1", set(), "1.0-1+u1"),
    ("1.0-1", {"1.0-1+u1"}, "1.0-1+u2"),
    ("1.0-1+u1", {"1.0-1+u1"}, "1.0-1+u2"),
    ("1.0-1+u2", {"1.0-1+u2"}, "1.0-1+u3"),
    ("1.0~beta47", {"1.0~beta47+u1", "1.0~beta47+u2"}, "1.0~beta47+u3"),
    ("1.0", {"1.0+u1+git20260101120000.abcdef", "1.0.1+u3"}, "1.0+u2"),
])
def test_rerelease_version(version, taken, expected):
    assert rerelease_version(version, taken) == expected


@pytest.mark.parametrize("version, newer", [
    ("1.0", "1.0.1"), ("1.0", "1.1"), ("1.0-1", "1.0-1.1"), ("1.0-1", "1.0-2"), ("1:1.0", "1:1.0.1"),
    ("1.0~beta47", "1.0~beta48"), ("0.0.158.dawson", "0.0.158.dawson.1"),
])
def test_rerelease_version_sorts_between(version, newer):
    rerelease = rerelease_version(version, set())
    assert asyncio.run(version_lower(version, rerelease))
    assert asyncio.run(version_lower(rerelease, newer))


def outdated_deb(db, pv, repo, version, git_ref=COMMIT, outdated=True, state="successful", is_ci=False,
                 architecture="amd64"):
    build = deb(db, pv, version, repo, state=state, is_ci=is_ci, architecture=architecture)
    build.git_ref = git_ref
    build.outdated = outdated
    db.commit()
    return build


def test_rerelease_candidates(db, pv, repo):
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0", outdated=False)
    outdated_deb(db, pv, repo, "1.1", state="building")
    outdated_deb(db, pv, repo, "1.1", architecture="arm64")    # one candidate for all architectures
    other_pv = ProjectVersion(name="2", project=pv.project)
    db.add(other_pv)
    db.commit()
    deb(db, other_pv, "1.1+u1", repo)    # source packages are unique: taken in every projectversion
    [candidate] = rerelease_candidates(db, pv)
    assert (candidate["repository"], candidate["version"], candidate["commit"], candidate["new_version"],
            candidate["skipped"]) == (repo, "1.1", COMMIT, "1.1+u2", None)


def test_rerelease_version_after_a_letter():
    # a next version that only appends a number to a version ending in a letter sorts before the re-release
    assert asyncio.run(version_lower("1.0+dfsg1", rerelease_version("1.0+dfsg", set())))


@pytest.mark.parametrize("state", ["scheduled", "needs_publish", "publishing"])
def test_rerelease_pending_build(db, pv, repo, state):
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0", state=state)
    [candidate] = rerelease_candidates(db, pv)
    assert candidate["new_version"] == "1.0+u1"


@pytest.mark.parametrize("state", ["build_failed", "needs_build"])
def test_rerelease_not_after_a_failed_or_new_latest_build(db, pv, repo, state):
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0")
    outdated_deb(db, pv, repo, "1.1", outdated=False, state=state)
    assert rerelease_candidates(db, pv) == []


def test_rerelease_only_the_latest_outdated_build(db, pv, repo):
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0")
    outdated_deb(db, pv, repo, "1.1", outdated=False)
    deb(db, pv, "1.2+git20260101120000.abcdef", repo, is_ci=True)
    assert rerelease_candidates(db, pv) == []


def test_rerelease_needs_the_commit_hash(db, pv, repo):
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0", git_ref="v1.0")
    [candidate] = rerelease_candidates(db, pv)
    assert candidate["new_version"] is None
    assert candidate["skipped"] == "no commit hash (git ref: v1.0)"


def test_rerelease_ci_build(db, pv, repo):
    pv.sourcerepositories.append(repo)
    db.commit()
    ci = "a" * 40
    outdated_deb(db, pv, repo, "1.0+git20260101120000.aaaaaa", git_ref="b" * 40, is_ci=True)  # before the release
    outdated_deb(db, pv, repo, "1.0")
    for architecture in ("amd64", "arm64"):
        outdated_deb(db, pv, repo, "1.0+git20260201120000.aaaaaa", git_ref=ci, is_ci=True, architecture=architecture)
    release, ci_build = rerelease_candidates(db, pv)
    assert (release["is_ci"], release["force_version"]) == (False, "1.0+u1")
    # a CI build of the re-released version: newer than 1.0+u1
    assert (ci_build["is_ci"], ci_build["commit"], ci_build["force_version"], ci_build["new_version"]) == \
        (True, ci, "1.0+u1", "1.0+u1+git<timestamp>.aaaaaa")


def test_release_flags_the_older_ci_builds(db, pv, repo):
    old_ci = deb(db, pv, "1.0+git20260101120000.aaaaaa", repo, is_ci=True)
    other_arch = deb(db, pv, "1.0+git20260101120000.aaaaaa", repo, is_ci=True, architecture="arm64")
    release = deb(db, pv, "1.1", repo)
    new_ci = deb(db, pv, "1.1+git20260201120000.bbbbbb", repo, is_ci=True)  # a CI build of the release: newer
    assert asyncio.run(mark_replaced_ci_builds(db, release)) == [old_ci.id]
    assert (old_ci.outdated, other_arch.outdated, new_ci.outdated) == (True, False, False)
    assert asyncio.run(mark_replaced_ci_builds(db, new_ci)) == []  # a CI build flags nothing


def test_auto_rerelease_after_the_last_mirror_update(db, pv, repo):
    base = ProjectVersion(name="13", project=Project(name="trixie", is_mirror=True), mirror_state="ready")
    security = ProjectVersion(name="13-security", project=base.project, mirror_state="updating")
    db.add_all([base, security])
    pv.basemirror = base
    pv.auto_rerelease = True
    pv.sourcerepositories.append(repo)
    db.commit()
    db.add(ProjectVersionDependency(projectversion_id=pv.id, dependency_id=security.id))
    db.commit()
    outdated_deb(db, pv, repo, "1.0")

    # the base mirror is updated, security is still updating: the re-release waits
    with patch.object(rerelease, "maintenance_active", return_value=False):
        assert asyncio.run(rerelease.auto_rerelease(db, base.id)) == 0
        security.mirror_state = "ready"
        db.commit()
        with patch.object(Build, "build_added", AsyncMock()), patch.object(Build, "log", AsyncMock()), \
                patch.object(Build, "log_state"), patch("molior.model.build.notify", AsyncMock()), \
                patch("molior.molior.scheduler.scheduler.pickup", AsyncMock()):
            assert asyncio.run(rerelease.auto_rerelease(db, security.id)) == 1
            # its round has not ended yet: no new round after the next mirror update, the manual one is refused
            outdated_deb(db, pv, repo, "1.0", architecture="arm64")
            assert asyncio.run(rerelease.auto_rerelease(db, base.id)) == 0
            with pytest.raises(rerelease.RoundRunning):
                rerelease.create_rerelease_builds(db, pv, "user")
    [round_build] = db.query(Build).filter(Build.buildtype == "rerelease_projectversion").all()
    [build] = db.query(Build).filter(Build.buildtype == "build").all()
    assert (round_build.buildstate, round_build.projectversion, round_build.requested_by) == \
        ("building", pv, "auto-rerelease")
    assert (build.force_version, build.requested_by, build.rerelease_id) == ("1.0+u1", "auto-rerelease", round_build.id)


def test_end_of_the_rerelease_round_starts_the_next_one(db, pv, repo):
    pv.auto_rerelease = True
    pv.sourcerepositories.append(repo)
    db.commit()
    outdated_deb(db, pv, repo, "1.0")
    session = MagicMock(wraps=db)
    session.__enter__ = MagicMock(return_value=db)
    session.__exit__ = MagicMock(return_value=False)
    with patch.object(rerelease, "maintenance_active", return_value=False), \
            patch.object(Build, "build_added", AsyncMock()), patch.object(Build, "log", AsyncMock()), \
            patch.object(Build, "logtitle", AsyncMock()), patch.object(Build, "logdone", AsyncMock()), \
            patch.object(Build, "log_state"), patch("molior.model.build.notify", AsyncMock()), \
            patch("molior.molior.scheduler.scheduler.pickup", AsyncMock()), \
            patch("molior.model.database.Session", return_value=session):
        assert asyncio.run(rerelease.auto_rerelease_enabled(db, pv)) == 1
        [first] = db.query(Build).filter(Build.buildtype == "rerelease_projectversion").all()
        [top] = db.query(Build).filter(Build.rerelease_id == first.id).all()
        asyncio.run(rerelease.finish_rounds())  # its top build runs: the round runs
        assert first.buildstate == "building"
        # the top build fails; a mirror update during the round flagged the build of the version before it
        top.buildstate = "build_failed"
        db.commit()
        asyncio.run(rerelease.finish_rounds())
        assert first.buildstate == "build_failed"
        second = db.query(Build).filter(Build.buildtype == "rerelease_projectversion", Build.id != first.id).one()
        assert (second.buildstate, db.query(Build).filter(Build.rerelease_id == second.id).one().force_version) == \
            ("building", "1.0+u2")


def build_tree(db, pv, repo, version, source_state="successful", deb_states=()):
    """A top build with its source build (for pv) and one deb build per state (amd64, arm64, ...)."""
    top = Build(buildtype="build", buildstate="building", version=version, sourcerepository=repo)
    db.add(top)
    db.commit()
    source = Build(buildtype="source", buildstate=source_state, version=version, sourcerepository=repo,
                   parent_id=top.id, projectversions="{%d}" % pv.id)
    db.add(source)
    db.commit()
    debs = []
    for arch, state in zip(["amd64", "arm64"], deb_states):
        build = Build(buildtype="deb", buildstate=state, version=version, sourcerepository=repo, projectversion=pv,
                      architecture=arch, parent_id=source.id)
        db.add(build)
        debs.append(build)
    db.commit()
    return top, source, debs


def test_retry_only_the_failed_builds_of_the_latest_build_of_each_repository(db, pv, repo):
    other = SourceRepository(name="other", url="https://git.example.com/other.git")
    db.add(other)
    db.commit()
    build_tree(db, pv, repo, "1.0", deb_states=["build_failed", "build_failed"])  # old: not retried
    _, _, latest = build_tree(db, pv, repo, "1.1", deb_states=["successful", "build_failed"])
    # the source build failed, its deb build too (it was not built): the retry of the source builds it
    _, other_source, _ = build_tree(db, pv, other, "2.0", source_state="build_failed", deb_states=["build_failed"])
    # a newer top build without a source build (its preparation failed): the 1.1 builds are still the latest
    db.add(Build(buildtype="build", buildstate="build_failed", sourcerepository=repo))
    db.commit()

    debs, sources = latest_failed_builds(db, pv.id)
    assert [b.id for b in debs] == [latest[1].id]
    assert [b.id for b in sources] == [other_source.id]
