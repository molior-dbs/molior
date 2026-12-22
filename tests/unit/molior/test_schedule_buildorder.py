"""
Build order dependencies (build_after in debian/molior.yml) in the scheduler (ScheduleBuilds, molior/ops/deb_build.py).

A dependency is the name of a source repository (the last part of its URL) or the source package name of a deb build
in the projectversion or its dependencies. Without such a repository the deb build fails; with one it waits for the
dependency to be built. The scheduler runs often: a message is written to the build log only once.
When a build fails (by itself or aborted), the builds waiting on it are aborted (abort task of the aptly worker),
unless the repository has a successful build for them.
Per architecture: a deb build waits for the builds of the dependency on its own architecture, and for the build which
builds the Architecture: all packages (the first target architecture, amd64) if the dependency has some.

Runs on an in-memory SQLite database, the build log calls are recorded.
"""
import asyncio
import contextlib
import importlib
import pkgutil

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.orm import sessionmaker

import molior.model
from molior.model.database import Base

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.mirror import Mirror, MirrorVersion  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.model.sourepprover import SouRepProVer  # noqa: E402
from molior.molior import scheduler as scheduler_module  # noqa: E402
from molior.molior.aptly_build import AbortTask  # noqa: E402
from molior.ops import deb_build  # noqa: E402


# SQLite needs a datetime (the column default is the SQL now())
NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture(autouse=True)
def no_scheduler_messages():
    """the build ids of the SQLite databases repeat, the messages of a test are not seen by the next one"""
    getattr(deb_build, "scheduler_messages", {}).clear()


@pytest.fixture
def logs():
    """build log calls per build id: [(kind, text)]; notifications and states are not sent"""
    written = {}

    async def log(build_id, msg):
        written.setdefault(build_id, []).append(("log", msg))

    async def title(build_id, title, *args, **kwargs):
        written.setdefault(build_id, []).append(("title", title))

    async def done(build_id):
        written.setdefault(build_id, []).append(("done", None))

    with patch("molior.model.build.buildlog", log), patch("molior.model.build.buildlogtitle", title), \
         patch("molior.model.build.buildlogdone", done), patch("molior.model.build.notify", AsyncMock()), \
         patch.object(deb_build, "buildlog", log), patch.object(deb_build, "buildlogtitle", title), \
         patch.object(deb_build, "buildlogdone", done):
        yield written


def make_projectversion(db):
    trixie = Project(name="trixie", is_mirror=True)
    base = ProjectVersion(name="13", project=trixie)
    db.add(MirrorVersion(mirror=Mirror(project=trixie), projectversion=base, is_basemirror=True))
    dep = ProjectVersion(name="1", project=Project(name="dep"), basemirror=base)
    pv = ProjectVersion(name="1", project=Project(name="proj"), basemirror=base, dependencies=[dep])
    db.add(pv)
    db.commit()
    return pv, dep


def make_deb_build(db, pv, builddeps, sourcename="pkg", state="needs_build", arch="amd64"):
    top = Build(createdstamp=NOW, buildtype="build", buildstate="building", sourcename=sourcename)
    src = Build(createdstamp=NOW, buildtype="source", buildstate="successful", sourcename=sourcename, parent=top)
    deb = Build(createdstamp=NOW, buildtype="deb", buildstate=state, sourcename=sourcename, architecture=arch,
                projectversion=pv, parent=src)
    db.add(deb)
    db.commit()
    # varchar[] in PostgreSQL, read as a list; not written (the model column is a String). The session keeps
    # objects only weakly, so the source build is kept on the deb build, else it is loaded again without the value.
    db.refresh(src)
    set_committed_value(src, "builddeps", builddeps)
    deb.keep = src
    return deb


def run_scheduler(db, times=1):
    @contextlib.contextmanager
    def session():
        yield db

    schedule = AsyncMock()
    with patch.object(deb_build, "Session", session), \
         patch.object(deb_build, "chroot_ready", AsyncMock(return_value=True)), \
         patch.object(deb_build, "schedule_build", schedule):
        for _ in range(times):
            asyncio.run(deb_build.ScheduleBuilds())
    return schedule


def texts(entries):
    return [text for kind, text in entries if kind == "log"]


def test_missing_dependency_fails_the_build(db, logs):
    pv, _ = make_projectversion(db)
    deb = make_deb_build(db, pv, ["unknown"])
    schedule = run_scheduler(db)
    assert deb.buildstate == "build_failed"
    schedule.assert_not_called()
    entries = logs[deb.id]
    assert ("log", "E: dependency unknown not found in projectversion proj/1 nor dependencies\n") in entries
    # no "Done" title before the error, the log is closed after it
    assert ("title", "Done") not in entries[:entries.index(("log", texts(entries)[0]))]
    assert entries[-1] == ("done", None)


@pytest.mark.parametrize("url", ["https://git.example.com/test/test-track.git", "https://git.example.com/test-track"])
def test_dependency_matches_the_repository_url(db, logs, url):
    pv, _ = make_projectversion(db)
    db.add(SourceRepository(name="test-track", url=url, projectversions=[pv]))
    db.commit()
    deb = make_deb_build(db, pv, ["test-track"])
    run_scheduler(db)
    assert deb.buildstate == "needs_build"
    assert texts(logs[deb.id]) == ["W: waiting for repo test-track to be built in projectversion proj/1 or dependencies\n"]


def test_dependency_matches_the_source_package_name(db, logs):
    """build_after names the source package (track), the repository is test-track.git; found by its deb builds"""
    pv, dep = make_projectversion(db)
    repo = SourceRepository(name="test-track", url="https://git.example.com/test/test-track.git", projectversions=[dep])
    db.add(Build(createdstamp=NOW, buildtype="deb", buildstate="building", sourcename="track", architecture="amd64",
                 projectversion=dep, sourcerepository=repo))
    db.commit()
    deb = make_deb_build(db, pv, ["track"])
    run_scheduler(db)
    assert deb.buildstate == "needs_build"
    assert texts(logs[deb.id])[0].startswith("W: waiting for repo test-track to finish building")


def test_source_package_of_another_projectversion_does_not_match(db, logs):
    pv, _ = make_projectversion(db)
    other = ProjectVersion(name="2", project=Project(name="other"), basemirror=pv.basemirror)
    repo = SourceRepository(name="test-track", url="https://git.example.com/test/test-track.git", projectversions=[other])
    db.add(Build(createdstamp=NOW, buildtype="deb", buildstate="successful", sourcename="track", architecture="amd64",
                 projectversion=other, sourcerepository=repo))
    db.commit()
    deb = make_deb_build(db, pv, ["track"])
    run_scheduler(db)
    assert deb.buildstate == "build_failed"


def test_successful_dependency_schedules_the_build(db, logs):
    pv, _ = make_projectversion(db)
    repo = SourceRepository(name="test-track", url="https://git.example.com/test/test-track.git", projectversions=[pv])
    db.add(Build(createdstamp=NOW, buildtype="deb", buildstate="successful", sourcename="track", architecture="amd64",
                 projectversion=pv, sourcerepository=repo))
    db.commit()
    deb = make_deb_build(db, pv, ["track"])
    schedule = run_scheduler(db)
    schedule.assert_awaited_once()
    assert deb.buildstate == "needs_build"


def test_waiting_message_is_written_once(db, logs):
    pv, _ = make_projectversion(db)
    db.add(SourceRepository(name="test-track", url="https://git.example.com/test-track.git", projectversions=[pv]))
    db.commit()
    deb = make_deb_build(db, pv, ["test-track"])
    run_scheduler(db, times=3)
    assert len(texts(logs[deb.id])) == 1


def make_dependency(db, pv, name="test-track", deb_state="building", src_state="successful"):
    """a repository and a build of it (top, source and deb build)"""
    repo = SourceRepository(name=name, url="https://git.example.com/test/%s.git" % name, projectversions=[pv])
    top = Build(createdstamp=NOW, buildtype="build", buildstate="building", sourcename=name, sourcerepository=repo)
    src = Build(createdstamp=NOW, buildtype="source", buildstate=src_state, sourcename=name, parent=top,
                sourcerepository=repo)
    deb = Build(createdstamp=NOW, buildtype="deb", buildstate=deb_state, sourcename=name, architecture="amd64",
                projectversion=pv, parent=src, sourcerepository=repo)
    db.add(deb)
    db.commit()
    return deb


def fail(build, method="set_failed"):
    """fails the build, returns the queued aptly tasks"""
    enqueue = AsyncMock()
    with patch.object(scheduler_module, "enqueue_aptly", enqueue):
        asyncio.run(getattr(build, method)())
    return [c.args[0] for c in enqueue.await_args_list]


def abort_task(waiting, dep):
    return AbortTask(waiting.parent.parent.id,
                     "E: aborting build: build order dependency test-track failed (build %d)\n" % dep.id)


@pytest.mark.parametrize("method", ["set_failed", "set_publish_failed"])
@pytest.mark.parametrize("state", ["needs_build", "scheduled"])
def test_failed_deb_build_aborts_the_waiting_builds(db, logs, method, state):
    pv, _ = make_projectversion(db)
    dep = make_dependency(db, pv)
    waiting = make_deb_build(db, pv, ["test-track"], state=state)
    assert fail(dep, method) == [abort_task(waiting, dep)]


@pytest.mark.parametrize("method", ["set_failed", "set_publish_failed"])
def test_failed_source_build_aborts_the_waiting_builds(db, logs, method):
    """the deb builds of a failed source build are failed with it, they are never built"""
    pv, _ = make_projectversion(db)
    dep = make_dependency(db, pv, deb_state="new", src_state="building")
    waiting = make_deb_build(db, pv, ["test-track"])
    assert fail(dep.parent, method) == [abort_task(waiting, dep.parent)]
    assert dep.buildstate == "build_failed"


def test_waiting_build_of_a_projectversion_depending_on_it_is_aborted(db, logs):
    """the build waits in a projectversion which depends on the projectversion of the failed build"""
    pv, dep_pv = make_projectversion(db)
    dep = make_dependency(db, dep_pv)
    waiting = make_deb_build(db, pv, ["test-track"])
    assert fail(dep) == [abort_task(waiting, dep)]


def test_successful_build_of_the_dependency_keeps_the_waiting_build(db, logs):
    """a successful build of the repository is there, the waiting build is built with it (as before)"""
    pv, _ = make_projectversion(db)
    dep = make_dependency(db, pv)
    db.add(Build(createdstamp=NOW, buildtype="deb", buildstate="successful", sourcename="test-track",
                 architecture="amd64", projectversion=pv, sourcerepository=dep.sourcerepository))
    db.commit()
    make_deb_build(db, pv, ["test-track"])
    assert fail(dep) == []


@pytest.mark.parametrize("state", ["new", "building", "needs_publish", "successful", "build_failed"])
def test_builds_which_do_not_wait_are_not_aborted(db, logs, state):
    pv, _ = make_projectversion(db)
    dep = make_dependency(db, pv)
    make_deb_build(db, pv, ["test-track"], state=state)
    assert fail(dep) == []


def test_builds_of_other_repositories_and_projectversions_are_not_aborted(db, logs):
    pv, _ = make_projectversion(db)
    other_pv = ProjectVersion(name="2", project=Project(name="other"), basemirror=pv.basemirror)
    dep = make_dependency(db, pv)
    make_dependency(db, pv, name="other-repo")
    make_deb_build(db, pv, ["other-repo"])
    make_deb_build(db, other_pv, ["test-track"])
    assert fail(dep) == []


def test_build_without_a_session_does_not_look_for_waiting_builds():
    build = Build(id=1, buildtype="deb", buildstate="building")
    with patch("molior.model.build.notify", AsyncMock()), patch("molior.model.build.buildlog", AsyncMock()):
        assert fail(build) == []
    assert build.buildstate == "build_failed"


def make_arch_dependency(db, pv, states, has_arch_all=None, name="test-track"):
    """
    A repository with a deb build per architecture (states: architecture -> state) of one source build. The
    projectversion has the architectures amd64 and arm64, the repository the architectures of states.
    """
    pv.mirror_architectures = "{amd64,arm64}"
    repo = SourceRepository(name=name, url="https://git.example.com/test/%s.git" % name)
    db.add(repo)
    db.flush()
    db.add(SouRepProVer(sourcerepository_id=repo.id, projectversion_id=pv.id, architectures="{%s}" % ",".join(states)))
    top = Build(createdstamp=NOW, buildtype="build", buildstate="building", sourcename=name, sourcerepository=repo)
    src = Build(createdstamp=NOW, buildtype="source", buildstate="successful", sourcename=name, parent=top,
                sourcerepository=repo, has_arch_all=has_arch_all)
    debs = {arch: Build(createdstamp=NOW, buildtype="deb", buildstate=state, sourcename=name, architecture=arch,
                        projectversion=pv, parent=src, sourcerepository=repo) for arch, state in states.items()}
    db.add_all(debs.values())
    db.commit()
    return debs


def test_amd64_build_does_not_wait_for_the_arm64_build_of_the_dependency(db, logs):
    pv, _ = make_projectversion(db)
    make_arch_dependency(db, pv, {"amd64": "successful", "arm64": "building"})
    deb = make_deb_build(db, pv, ["test-track"], arch="amd64")
    run_scheduler(db).assert_awaited_once()
    assert not logs.get(deb.id)


@pytest.mark.parametrize("has_arch_all", [True, None])
def test_arm64_build_waits_for_the_amd64_build_with_the_all_packages(db, logs, has_arch_all):
    pv, _ = make_projectversion(db)
    dep = make_arch_dependency(db, pv, {"amd64": "building", "arm64": "successful"}, has_arch_all)
    deb = make_deb_build(db, pv, ["test-track"], arch="arm64")
    run_scheduler(db).assert_not_called()
    assert texts(logs[deb.id]) == ["W: waiting for repo test-track to finish building (%d) in projectversion proj/1 "
                                   "or dependencies\n" % dep["amd64"].id]


def test_arm64_build_waits_for_the_arm64_build_of_the_dependency(db, logs):
    pv, _ = make_projectversion(db)
    make_arch_dependency(db, pv, {"amd64": "successful", "arm64": "building"}, has_arch_all=True)
    deb = make_deb_build(db, pv, ["test-track"], arch="arm64")
    run_scheduler(db).assert_not_called()
    assert deb.buildstate == "needs_build"


def test_dependency_without_all_packages_does_not_hold_back_the_arm64_build(db, logs):
    pv, _ = make_projectversion(db)
    make_arch_dependency(db, pv, {"amd64": "building", "arm64": "successful"}, has_arch_all=False)
    deb = make_deb_build(db, pv, ["test-track"], arch="arm64")
    run_scheduler(db).assert_awaited_once()
    assert deb.buildstate == "needs_build"


@pytest.mark.parametrize("has_arch_all, scheduled", [(True, False), (False, True)])
def test_dependency_without_an_arm64_target(db, logs, has_arch_all, scheduled):
    """only an amd64 build of the dependency: the arm64 build needs it only for the Architecture: all packages"""
    pv, _ = make_projectversion(db)
    make_arch_dependency(db, pv, {"amd64": "building"}, has_arch_all)
    deb = make_deb_build(db, pv, ["test-track"], arch="arm64")
    assert run_scheduler(db).await_count == (1 if scheduled else 0)
    assert deb.buildstate == "needs_build"


def test_failed_arm64_build_does_not_abort_the_waiting_amd64_build(db, logs):
    pv, _ = make_projectversion(db)
    dep = make_arch_dependency(db, pv, {"amd64": "building", "arm64": "building"})
    amd64 = make_deb_build(db, pv, ["test-track"], arch="amd64")
    waiting = make_deb_build(db, pv, ["test-track"], sourcename="other", arch="arm64")
    assert fail(dep["arm64"]) == [abort_task(waiting, dep["arm64"])]
    assert amd64.buildstate == "needs_build"


def test_failed_amd64_build_aborts_the_waiting_arm64_build(db, logs):
    pv, _ = make_projectversion(db)
    dep = make_arch_dependency(db, pv, {"amd64": "building", "arm64": "building"})
    waiting = make_deb_build(db, pv, ["test-track"], arch="arm64")
    assert fail(dep["amd64"]) == [abort_task(waiting, dep["amd64"])]


def test_failed_amd64_build_without_all_packages_does_not_abort_the_arm64_build(db, logs):
    pv, _ = make_projectversion(db)
    dep = make_arch_dependency(db, pv, {"amd64": "building", "arm64": "building"}, has_arch_all=False)
    waiting = make_deb_build(db, pv, ["test-track"], arch="arm64")
    assert fail(dep["amd64"]) == []
    assert waiting.buildstate == "needs_build"


@pytest.mark.parametrize("architecture, expected", [("any all", True), ("all", True), ("amd64 arm64", False),
                                                    ("any", False)])
def test_all_packages_are_read_from_the_dsc(tmp_path, architecture, expected):
    (tmp_path / "pkg_1.0-1.dsc").write_text("Format: 3.0 (native)\nSource: pkg\nArchitecture: %s\n" % architecture)
    assert deb_build.dsc_has_arch_all(tmp_path, "pkg", "1:1.0-1") is expected


def test_all_packages_unknown_without_a_dsc(tmp_path):
    assert deb_build.dsc_has_arch_all(tmp_path, "pkg", "1.0") is None


def test_chroot_not_ready_is_written_once(logs):
    build = MagicMock(id=100)
    build.projectversion.basemirror.fullname = "trixie/13"
    build.log = AsyncMock()
    session = MagicMock()
    session.query().filter().first.return_value = None
    with patch.object(deb_build, "get_target_arch", return_value="amd64"):
        assert asyncio.run(deb_build.chroot_ready(build, session)) is False
        assert asyncio.run(deb_build.chroot_ready(build, session)) is False
    build.log.assert_awaited_once_with("E: build environment not found: amd64 trixie/13\n")


def test_builds_with_waiting_builds_are_scheduled_first(db, logs):
    """the build most builds wait for (directly or through other waiting builds) gets a build slot first; the number
    is its priority"""
    pv, _ = make_projectversion(db)
    leaf = make_deb_build(db, pv, None, sourcename="leaf")
    root = make_dependency(db, pv, name="root", deb_state="needs_build")
    mid = make_dependency(db, pv, name="mid", deb_state="new")  # waits for root, top waits for it
    mid.keep = mid.parent
    waiting = [make_deb_build(db, pv, ["root"], sourcename="waiting"),
               make_deb_build(db, pv, ["root"], sourcename="not-built-yet", state="new"),
               make_deb_build(db, pv, ["mid"], sourcename="top", state="new")]
    # builddeps is only in memory, the commit of the next build expired it
    for build, builddeps in zip(waiting + [mid], [["root"], ["root"], ["mid"], ["root"]]):
        set_committed_value(build.keep, "builddeps", builddeps)
    schedule = run_scheduler(db)
    assert [(c.args[0], c.args[2]) for c in schedule.await_args_list] == [(root, 4), (leaf, 0)]
    assert ("log", "I: 4 builds wait for this build\n") in logs[root.id]


def test_priority_counts_the_waiting_builds_of_the_architectures_which_need_the_build(db, logs):
    """the arm64 build of the dependency counts only the arm64 builds waiting for it"""
    pv, _ = make_projectversion(db)
    dep = make_arch_dependency(db, pv, {"amd64": "needs_build", "arm64": "needs_build"}, has_arch_all=True)
    waiting = [make_deb_build(db, pv, ["test-track"], sourcename="a", arch="amd64", state="new"),
               make_deb_build(db, pv, ["test-track"], sourcename="b", arch="arm64", state="new")]
    for build in waiting:
        set_committed_value(build.keep, "builddeps", ["test-track"])
    schedule = run_scheduler(db)
    assert [(c.args[0], c.args[2]) for c in schedule.await_args_list] == [(dep["amd64"], 2), (dep["arm64"], 1)]


def build_queue_order(tasks):
    """Queues the tasks (build_id, projectversion or None, priority) on a new amd64 queue, returns the build ids taken."""
    from molior.molior import queues

    async def order():
        queues.buildtasks["amd64"] = queues.BuildQueue()
        for build_id, projectversion, priority in tasks:
            task = {"build_id": build_id}
            if projectversion:
                task["project"], task["projectversion"] = projectversion.split("/")
            await queues.enqueue_buildtask("amd64", task, priority)
        return [(await queues.dequeue_buildtask("amd64"))["build_id"] for _ in tasks]

    return asyncio.run(order())


def test_build_queue_takes_the_highest_priority_first():
    assert build_queue_order([(1, "p/1", 0), (2, "p/1", 5), (3, "p/1", 0), (4, "p/1", 5)]) == [2, 4, 1, 3]


def test_build_queue_projectversions_take_turns():
    """a build of another projectversion does not wait behind all builds of a copy, whatever their priority"""
    copy = [(n, "p/copy", 5 if n == 3 else 0) for n in range(1, 5)]
    assert build_queue_order(copy + [(10, "p/1", 0), (11, "q/2", 0)]) == [3, 10, 11, 1, 2, 4]


def test_build_queue_takes_resumed_builds_first():
    assert build_queue_order([(1, "p/1", 9), (2, None, 0), (3, "q/2", 0)]) == [2, 1, 3]
