"""
Tests for AbortTask / AbortProjectversionTask (molior/molior/worker_aptly.py).

The heavy imports are replaced by stubs, the real source file is loaded.
"""
import asyncio
import importlib.util
import sys
import types

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[3] / "molior"


class FakeBuild:
    def __init__(self, id, buildstate, buildtype="deb"):
        self.id = id
        self.buildstate = buildstate
        self.buildtype = buildtype
        self.parent_id = id - 1
        self.log = []

    async def set_publish_failed(self):
        self.buildstate = "publish_failed"

    async def set_publishing(self):
        self.buildstate = "publishing"

    async def set_failed(self):
        self.buildstate = "build_failed"

    async def set_successful(self):
        self.buildstate = "successful"


class Col:
    def __eq__(self, value):
        return value


class StubBuildModel:
    id = Col()


class FakeSession:
    def __init__(self, builds):
        self.builds = builds
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def query(self, *args):
        return self

    def filter(self, build_id):
        self.build_id = build_id
        return self

    def first(self):
        return self.builds.get(self.build_id)

    def commit(self):
        self.commits += 1


@pytest.fixture
def env():
    """The module molior.molior.worker_aptly with stubbed dependencies."""
    state = SimpleState()

    def coro_mock(name):
        async def func(*args, **kwargs):
            state.calls.append((name,) + args)
        return func

    queues = MagicMock(
        enqueue_task=coro_mock("enqueue_task"), buildlog=coro_mock("buildlog"),
        buildlogtitle=coro_mock("buildlogtitle"), buildlogdone=coro_mock("buildlogdone"),
        enqueue_backend=coro_mock("enqueue_backend"))
    session = FakeSession(state.builds)
    stubs = {
        "sqlalchemy": MagicMock(),
        "molior.logger": MagicMock(),
        "molior.tools": MagicMock(),
        "molior.ops": MagicMock(),
        "molior.ops.aptly": MagicMock(),
        "molior.aptly": MagicMock(),
        "molior.aptly.errors": MagicMock(),
        "molior.molior.debianrepository": MagicMock(),
        "molior.molior.notifier": MagicMock(),
        "molior.molior.queues": queues,
        "molior.molior.configuration": MagicMock(),
        "molior.model.database": MagicMock(Session=lambda: session),
        "molior.model.build": MagicMock(Build=StubBuildModel),
        "molior.model.project": MagicMock(),
        "molior.model.projectversion": MagicMock(),
        "molior.model.chroot": MagicMock(),
        "molior.model.mirrorkey": MagicMock(),
        "molior.model.buildtask": MagicMock(),
        "molior.model.sourepprover": MagicMock(),
        "molior.model.metadata": MagicMock(),
    }
    molior_pkg = types.ModuleType("molior.molior")
    molior_pkg.__path__ = [str(ROOT / "molior")]
    stubs["molior.molior"] = molior_pkg
    with patch.dict(sys.modules, stubs):
        # imported again with the stubbed queues
        sys.modules.pop("molior.molior.scheduler", None)
        sys.modules.pop("molior.molior.publisher", None)
        sys.modules.pop("molior.molior.aptly_queue", None)
        spec = importlib.util.spec_from_file_location("molior.molior.worker_aptly", ROOT / "molior" / "worker_aptly.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["molior.molior.worker_aptly"] = module
        spec.loader.exec_module(module)
        state.session = session
        state.module = module
        yield state


class SimpleState:
    def __init__(self):
        self.builds = {}
        self.calls = []

    def names(self):
        return [c[0] for c in self.calls]


# ---------------------------------------------------------------- abort

class AbortSession:
    """Session for _abort_projectversion: all() returns the prepared lists in order."""
    def __init__(self, results, building=0):
        self.results = list(results)
        self.building = building
        self.deleted = []
        self.commits = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def query(self, *args):
        return self

    def filter(self, *args):
        return self

    def all(self):
        return self.results.pop(0)

    def count(self):
        return self.building

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1


def abortable(id, state, buildtype="deb"):
    build = FakeBuild(id, state, buildtype)
    build.buildtask = None
    build.children = []
    topbuild = FakeBuild(id - 100, "building", "build")
    topbuild.logs = []

    async def log(msg):
        topbuild.logs.append(msg)

    topbuild.log = log
    build.parent = types.SimpleNamespace(parent=topbuild, log=log)
    return build


def test_abort_projectversion_needs_publish_becomes_publish_failed(env):
    """Aborting a build that waits for its publish or is publishing: it is built, only the publish is aborted."""
    debs = [abortable(1, "needs_publish"), abortable(2, "new"), abortable(3, "needs_build"),
            abortable(4, "building"), abortable(5, "publishing")]
    sources = [abortable(11, "needs_publish", "source"), abortable(12, "new", "source"),
               abortable(13, "publishing", "source")]
    env.module.Build = MagicMock()
    env.module.Session = lambda: AbortSession([debs, sources])

    asyncio.run(env.module.AbortProjectversionTask(7).run())

    assert [d.buildstate for d in debs] == ["publish_failed", "build_failed", "build_failed",
                                            "build_failed", "publish_failed"]
    assert [s.buildstate for s in sources] == ["publish_failed", "build_failed", "publish_failed"]
    # only the build on a node is aborted there
    assert backend_tasks(env) == ["AbortBuildJobTask(build_id=4)"]


def backend_tasks(env):
    """the tasks queued for the backend worker"""
    return [repr(c[1]) for c in env.calls if c[0] == "enqueue_backend"]


def srcbuild_with_debs(states, src_state="successful"):
    src = abortable(50, src_state, "source")
    src.children = [abortable(60 + n, state) for n, state in enumerate(states)]
    top = FakeBuild(40, "building", "build")
    top.children = [src]
    top.buildtask = None
    return top, src


def abort_single(env, top):
    session = FakeSession({40: top})
    session.delete = lambda obj: None
    env.module.Session = lambda: session
    asyncio.run(env.module.AbortTask(40).run())


def test_abort_top_build_needs_publish_becomes_publish_failed(env):
    top, src = srcbuild_with_debs(["needs_publish", "needs_build", "building", "successful"])
    abort_single(env, top)
    assert [d.buildstate for d in src.children] == ["publish_failed", "build_failed", "building", "successful"]
    assert top.buildstate == "build_failed"
    assert backend_tasks(env) == ["AbortBuildJobTask(build_id=62)"]


def test_abort_top_build_source_waiting_for_publish(env):
    top, src = srcbuild_with_debs(["new"], src_state="needs_publish")
    abort_single(env, top)
    assert src.buildstate == "publish_failed"
    assert src.children[0].buildstate == "build_failed"


@pytest.mark.parametrize("state", ["needs_build", "scheduled"])
def test_abort_of_a_waiting_build_logs_the_reason(env, state):
    """abort task of a build waiting on a failed build order dependency"""
    top, src = srcbuild_with_debs([state])
    session = FakeSession({40: top})
    session.delete = lambda obj: None
    env.module.Session = lambda: session
    asyncio.run(env.module.AbortTask(40, "E: aborting build: build order dependency dep failed (build 9)\n").run())
    assert src.children[0].buildstate == "build_failed"
    assert top.buildstate == "build_failed"
    assert ("buildlog", 40, "E: aborting build: build order dependency dep failed (build 9)\n") in env.calls
    assert not any(c[0] == "buildlog" and "user request" in c[2] for c in env.calls)


def test_abort_of_a_build_which_does_not_wait_any_more_is_skipped(env):
    """the build was aborted already (another failed build of the dependency) or does not wait any more"""
    top, src = srcbuild_with_debs(["build_failed", "building"])
    session = FakeSession({40: top})
    session.delete = lambda obj: None
    env.module.Session = lambda: session
    asyncio.run(env.module.AbortTask(40, "E: aborting build: build order dependency dep failed (build 9)\n").run())
    assert [d.buildstate for d in src.children] == ["build_failed", "building"]
    assert top.buildstate == "building"
    assert env.calls == []


def test_abort_top_build_leaves_finished_states_alone(env):
    top, src = srcbuild_with_debs(["successful", "publish_failed", "build_failed"])
    abort_single(env, top)
    assert [d.buildstate for d in src.children] == ["successful", "publish_failed", "build_failed"]
    assert src.buildstate == "successful"
