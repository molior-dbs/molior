"""
Tests for cleanup_builds() (molior/molior/worker.py), which runs at every molior start.

The heavy imports of worker.py (sqlalchemy models, ops) are replaced by stubs,
and the Build "columns" evaluate their filters against fake builds, so the filter
conditions of cleanup_builds() are really tested.
"""
import asyncio
import importlib
import sys

from dataclasses import dataclass, fields

import pytest

from unittest.mock import MagicMock, patch


@dataclass
class PublishTask:
    """stands in for publisher.PublishTask (publisher.py imports the real models)"""

    build_id: int


class Col:
    def __init__(self, name):
        self.name = name

    def __eq__(self, value):
        return lambda b: getattr(b, self.name) == value

    def in_(self, values):
        return lambda b: getattr(b, self.name) in values


class StubBuild:
    id = Col("id")
    buildstate = Col("buildstate")
    buildtype = Col("buildtype")


class FakeBuild:
    def __init__(self, id, buildstate, buildtype="deb", buildtask=None):
        self.id = id
        self.buildstate = buildstate
        self.buildtype = buildtype
        self.buildtask = buildtask
        self.children = []
        self.parent = None

    async def set_failed(self):
        self.buildstate = "build_failed"
        if self.buildtype == "deb" and getattr(self, "parent", None) and self.parent.parent.buildstate != "build_failed":
            await self.parent.parent.set_failed()  # as Build.set_failed: the top build fails with its deb

    async def set_publish_failed(self):
        self.buildstate = "publish_failed"

    async def set_needs_build(self):
        self.buildstate = "needs_build"


class FakeSession:
    def __init__(self, builds):
        self.builds = builds
        self.deleted = []
        self.commits = 0

    def query(self, _model):
        return FakeQuery(self.builds)

    def delete(self, obj):
        self.deleted.append(obj)

    def commit(self):
        self.commits += 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeQuery:
    def __init__(self, builds, preds=()):
        self.builds = builds
        self.preds = preds

    def filter(self, *preds):
        return FakeQuery(self.builds, self.preds + preds)

    def order_by(self, key):
        return self

    def all(self):
        return sorted((b for b in self.builds if all(p(b) for p in self.preds)), key=lambda b: b.id)

    def first(self):
        found = self.all()
        return found[0] if found else None


def run_worker(function, builds):
    """Runs worker.<function>() on the fake builds. Returns the fake session and the queued tasks."""
    session = FakeSession(builds)
    queued = []

    async def enqueue_aptly(task):
        queued.append(("aptly", task))

    async def enqueue_task(task):
        queued.append(("task", task))

    stubs = {
        "molior.logger": MagicMock(),
        "molior.ops": MagicMock(),
        "molior.molior.configuration": MagicMock(),
        "molior.molior.queues": MagicMock(enqueue_aptly=enqueue_aptly, enqueue_task=enqueue_task),
        "molior.molior.publisher": MagicMock(PublishTask=PublishTask),
        "molior.model.database": MagicMock(Session=lambda: session),
        "molior.model.build": MagicMock(Build=StubBuild),
        "molior.model.chroot": MagicMock(),
        "molior.model.sourcerepository": MagicMock(),
        "molior.model.sourepprover": MagicMock(),
    }
    with patch.dict(sys.modules, stubs):
        sys.modules.pop("molior.molior.worker", None)
        sys.modules.pop("molior.molior.scheduler", None)  # imported again with the stubbed queues
        worker = importlib.import_module("molior.molior.worker")
        asyncio.run(getattr(worker, function)())
        sys.modules.pop("molior.molior.worker", None)
    return session, queued


def run_cleanup(builds):
    """Runs cleanup_builds() on the given fake builds, returns the fake session."""
    return run_worker("cleanup_builds", builds)[0]


def test_needs_publish_is_kept():
    """Builds waiting for their publish are not lost: they keep their state and their buildtask."""
    task = object()
    src = FakeBuild(1, "needs_publish", "source", buildtask=task)
    deb = FakeBuild(2, "needs_publish", "deb")
    session = run_cleanup([src, deb])
    assert src.buildstate == "needs_publish"
    assert deb.buildstate == "needs_publish"
    assert session.deleted == []
    assert session.commits == 0


def test_publishing_becomes_publish_failed():
    build = FakeBuild(1, "publishing")
    run_cleanup([build])
    assert build.buildstate == "publish_failed"


def test_buildtask_of_publishing_build_is_deleted():
    task = object()
    build = FakeBuild(1, "publishing", buildtask=task)
    session = run_cleanup([build])
    assert session.deleted == [task]


def test_building_becomes_build_failed():
    build = FakeBuild(1, "building")
    run_cleanup([build])
    assert build.buildstate == "build_failed"


def test_other_states_are_not_touched():
    builds = [FakeBuild(i, state, "source") for i, state in enumerate(
        ["new", "needs_build", "successful", "build_failed", "publish_failed", "already_exists"])]
    states = [b.buildstate for b in builds]
    session = run_cleanup(builds)
    assert [b.buildstate for b in builds] == states
    assert session.commits == 0


def test_scheduled_deb_goes_back_to_needs_build():
    deb = FakeBuild(1, "scheduled", "deb")
    run_cleanup([deb])
    assert deb.buildstate == "needs_build"


def test_needs_build_deb_is_not_touched():
    """Regression: the filters used Python 'and', which dropped the first condition."""
    deb = FakeBuild(1, "needs_build", "deb")
    session = run_cleanup([deb])
    assert deb.buildstate == "needs_build"
    assert session.commits == 0


def test_needs_build_chroot_becomes_build_failed():
    chroot = FakeBuild(1, "needs_build", "chroot")
    run_cleanup([chroot])
    assert chroot.buildstate == "build_failed"


# ---------------------------------------------------------------- top level builds with pending work

def tree(source_state, deb_states, top_state="building"):
    """A top level build with one source build and deb builds. Returns top, source, debs."""
    top = FakeBuild(100, top_state, "build")
    source = FakeBuild(101, source_state, "source")
    debs = [FakeBuild(102 + n, state, "deb") for n, state in enumerate(deb_states)]
    top.children = [source]
    source.children = debs
    return top, source, debs


def test_top_build_with_pending_debs_is_not_failed():
    """The needs_build and needs_publish debs are continued after the start, so the top build stays building."""
    top, source, debs = tree("successful", ["needs_build", "needs_publish", "successful"])
    session = run_cleanup([top])
    assert top.buildstate == "building"
    assert session.commits == 0


def test_top_build_with_source_waiting_for_publish_is_not_failed():
    top, source, debs = tree("needs_publish", ["new"])
    run_cleanup([top, source, *debs])
    assert top.buildstate == "building"


def test_top_build_with_source_waiting_for_its_build_is_not_failed():
    """A retried source build (needs_build, debs still new) is started again after the start (queue_pending_builds)."""
    top, source, debs = tree("needs_build", ["new"])
    session = run_cleanup([top, source, *debs])
    assert top.buildstate == "building"
    assert source.buildstate == "needs_build"
    assert session.commits == 0


def test_top_build_with_new_source_is_not_failed():
    """A source build not started yet (e.g. waiting for a source build slot) is started after the start."""
    top, source, debs = tree("new", ["new"])
    run_cleanup([top, source, *debs])
    assert top.buildstate == "building"


def test_top_build_with_scheduled_deb_is_not_failed_and_deb_goes_back_to_needs_build():
    top, source, debs = tree("successful", ["scheduled"])
    run_cleanup([top, *debs])
    assert top.buildstate == "building"
    assert debs[0].buildstate == "needs_build"


def test_top_build_without_pending_work_is_failed():
    top, source, debs = tree("successful", ["successful", "build_failed", "new"])
    run_cleanup([top])
    assert top.buildstate == "build_failed"


def test_building_deb_still_fails_and_its_top_build_with_it():
    """
    A deb that was building has lost its build (no build Job left to follow): it fails. As in the model (Build.set_failed),
    the failure of a deb fails its top build, also if another deb of it waits for its build.
    """
    top, source, debs = tree("successful", ["building", "needs_build"])
    source.parent = top
    for deb in debs:
        deb.parent = source
    run_cleanup([top, *debs])
    assert debs[0].buildstate == "build_failed"
    assert debs[1].buildstate == "needs_build"
    assert top.buildstate == "build_failed"


# ---------------------------------------------------------------- queue at the start

def test_needs_publish_builds_are_queued_in_id_order_then_the_scheduler_runs():
    builds = [
        FakeBuild(30, "needs_publish", "deb"),
        FakeBuild(10, "needs_publish", "source"),
        FakeBuild(20, "needs_publish", "deb"),
        FakeBuild(5, "needs_publish", "source"),   # old rows are queued too: no age limit
        FakeBuild(40, "successful", "deb"),
        FakeBuild(41, "needs_build", "deb"),
        FakeBuild(42, "needs_publish", "chroot"),  # chroot builds do not use the aptly queue
        FakeBuild(51, "needs_build", "source"),    # retried source builds are rebuilt, in id order
        FakeBuild(50, "needs_build", "source"),
        FakeBuild(52, "new", "source"),            # a new source build of a failed (or no) top build is not queued
        FakeBuild(53, "needs_build", "chroot"),    # chroot builds in needs_build are failed by cleanup_builds
        FakeBuild(54, "new", "source"),            # not started yet, its top build is running: queued
    ]
    builds[-1].parent = FakeBuild(99, "building", "build")
    builds[-5].parent = FakeBuild(98, "build_failed", "build")
    session, queued = run_worker("queue_pending_builds", builds)
    assert [(queue, repr(task)) for queue, task in queued] == [
        ("aptly", "PublishTask(build_id=5)"),
        ("aptly", "PublishTask(build_id=10)"),
        ("aptly", "PublishTask(build_id=20)"),
        ("aptly", "PublishTask(build_id=30)"),
        ("task", "RebuildTask(build_id=50, oldstate='build_failed', schedule=False)"),
        ("task", "RebuildTask(build_id=51, oldstate='build_failed', schedule=False)"),
        ("task", "RebuildTask(build_id=54, oldstate='build_failed', schedule=False)"),
        ("task", "ScheduleTask()"),
    ]
    assert session.commits == 0
    assert all(b.buildstate in ["needs_publish", "successful", "needs_build", "new"] for b in builds)


def test_scheduler_runs_also_if_nothing_waits_for_publishing():
    session, queued = run_worker("queue_pending_builds", [FakeBuild(1, "needs_build", "deb")])
    assert [(queue, repr(task)) for queue, task in queued] == [("task", "ScheduleTask()")]


# ---------------------------------------------------------------- retry of a failed source build (RebuildTask)

class FakeRepo:
    def __init__(self, state):
        self.id = 7
        self.state = state


class FakeLogBuild(FakeBuild):
    def __init__(self, *args, repo_state="ready", **kwargs):
        super().__init__(*args, **kwargs)
        self.sourcerepository = FakeRepo(repo_state)
        self.logs = []

    async def reset_log(self):
        self.logs = ["header"]

    async def log(self, text):
        self.logs.append(text)

    async def logdone(self):
        pass


class StubChroot:
    build_id = Col("build_id")


class ChrootSession(FakeSession):
    """A session that returns the given chroot entry for a query that is not for builds."""
    def __init__(self, builds, chroot):
        super().__init__(builds)
        self.chroot = chroot

    def query(self, model):
        return FakeQuery(self.builds) if model is StubBuild else FakeQuery([self.chroot])


def run_rebuild(build, oldstate, chroot=None):
    """Runs RebuildTask(id, oldstate) for one build. Returns the queued tasks and the started source builds.
    chroot: the chroot entry of a chroot build."""
    session = ChrootSession([build], chroot) if chroot else FakeSession([build])
    queued = []
    started = []

    async def enqueue_aptly(task):
        queued.append(("aptly", task))

    async def enqueue_task(task):
        queued.append(("task", task))

    async def build_source_package(build_id):
        started.append(build_id)

    async def no_sleep(_):
        pass

    stubs = {
        "molior.logger": MagicMock(),
        "molior.ops": MagicMock(BuildSourcePackage=build_source_package),
        "molior.molior.configuration": MagicMock(Configuration=lambda *a: MagicMock(max_parallel_source_builds=2)),
        "molior.molior.queues": MagicMock(enqueue_aptly=enqueue_aptly, enqueue_task=enqueue_task),
        "molior.molior.publisher": MagicMock(PublishTask=PublishTask),
        "molior.model.database": MagicMock(Session=lambda: session),
        "molior.model.build": MagicMock(Build=StubBuild),
        "molior.model.chroot": MagicMock(Chroot=StubChroot),
        "molior.model.sourcerepository": MagicMock(),
        "molior.model.sourepprover": MagicMock(),
    }
    with patch.dict(sys.modules, stubs):
        sys.modules.pop("molior.molior.worker", None)
        sys.modules.pop("molior.molior.scheduler", None)  # imported again with the stubbed queues
        worker = importlib.import_module("molior.molior.worker")
        real_sleep = asyncio.sleep

        async def run():
            with patch.object(worker.asyncio, "sleep", no_sleep):
                await worker.RebuildTask(build.id, oldstate).run(session)
            for _ in range(5):
                await real_sleep(0)  # let the ensure_future task (run_source_build) run

        asyncio.run(run())
        sys.modules.pop("molior.molior.worker", None)
    return queued, started


def test_retry_of_failed_source_starts_the_source_build():
    """
    The retry API sets the source to needs_build before it queues the rebuild; a source build task would drop it (it
    only accepts new and build_failed): the rebuild starts the source build itself.
    """
    src = FakeLogBuild(1, "needs_build", "source")
    queued, started = run_rebuild(src, "build_failed")
    assert started == [1]
    assert queued == []           # no src_build task any more
    assert src.logs == ["header"]  # a new build log


def test_retry_of_source_with_repo_in_error_fails():
    src = FakeLogBuild(1, "needs_build", "source", repo_state="error")
    src.set_failed = MagicMock(side_effect=lambda: asyncio.sleep(0))
    queued, started = run_rebuild(src, "build_failed")
    assert started == []
    src.set_failed.assert_called_once()
    assert src.logs == ["header", "E: git repo is in error state\n"]


def test_retry_of_source_with_busy_repo_is_requeued():
    src = FakeLogBuild(1, "needs_build", "source", repo_state="busy")
    queued, started = run_rebuild(src, "build_failed")
    assert started == []
    assert [(queue, repr(task)) for queue, task in queued] == [
        ("task", "RebuildTask(build_id=1, oldstate='build_failed', schedule=True)")]
    assert src.logs == []         # the log is started again when the retry runs


def test_retry_of_publish_failed_source_only_publishes():
    src = FakeLogBuild(1, "needs_build", "source")
    src.parent = FakeLogBuild(0, "build_failed", "build")

    async def set_needs_publish():
        src.buildstate = "needs_publish"
    src.set_needs_publish = set_needs_publish
    queued, started = run_rebuild(src, "publish_failed")
    assert started == []
    assert [(queue, repr(task)) for queue, task in queued] == [("aptly", "PublishTask(build_id=1)")]
    assert src.buildstate == "needs_publish"


class FakeBaseMirror:
    def __init__(self):
        self.mirror_state = "ready"
        self.mirror_distribution = "trixie"
        self.mirror_components = "main"
        self.name = "13"
        self.project = MagicMock()

    async def set_mirror_state(self, state):
        self.mirror_state = state


class FakeChroot:
    def __init__(self):
        self.id = 5
        self.build_id = 1
        self.architecture = "amd64"
        self.basemirror = FakeBaseMirror()
        self.ready = True

    def get_mirror_url(self):
        return "http://aptly/trixie/13"

    def get_mirror_keys(self):
        return "http://aptly/molior.asc"


@pytest.mark.parametrize("oldstate", ["successful", "build_failed", "publish_failed"])
def test_retry_of_a_chroot_build_makes_the_build_environment_not_ready(oldstate):
    """While a build environment builds, the builds of its base mirror wait (the scheduler skips them)."""
    build = FakeLogBuild(1, "needs_build", "chroot")
    chroot = FakeChroot()
    queued, _ = run_rebuild(build, oldstate, chroot)
    assert chroot.ready is False
    assert chroot.basemirror.mirror_state == "updating"
    args = [5, 1, "trixie", chroot.basemirror.project.name, "13", "amd64", "main", "http://aptly/trixie/13",
            "http://aptly/molior.asc"]
    assert [(type(task).__name__, [getattr(task, f.name) for f in fields(task)]) for _, task in queued] == [
        ("BuildEnvTask", args)]


# ---------------------------------------------------------------- source build slots (max_parallel_source_builds)

def run_slots(limit, builds, abort=None):
    """
    Starts run_source_build for all builds at once with max_parallel_source_builds = limit.
    BuildSourcePackage blocks until released; returns the highest number of builds running at the same time
    and the started build ids. abort: build ids set to build_failed while they wait.
    """
    session = FakeSession(builds)
    running = []
    started = []
    peak = [0]

    async def build_source_package(build_id):
        started.append(build_id)
        running.append(build_id)
        peak[0] = max(peak[0], len(running))
        await asyncio.sleep(0.01)
        running.remove(build_id)

    stubs = {
        "molior.logger": MagicMock(),
        "molior.ops": MagicMock(BuildSourcePackage=build_source_package),
        "molior.molior.configuration": MagicMock(Configuration=lambda *a: MagicMock(max_parallel_source_builds=limit)),
        "molior.molior.queues": MagicMock(),
        "molior.model.database": MagicMock(Session=lambda: session),
        "molior.model.build": MagicMock(Build=StubBuild),
        "molior.model.chroot": MagicMock(),
        "molior.model.sourcerepository": MagicMock(),
        "molior.model.sourepprover": MagicMock(),
    }
    with patch.dict(sys.modules, stubs):
        sys.modules.pop("molior.molior.worker", None)
        sys.modules.pop("molior.molior.scheduler", None)  # imported again with the stubbed queues
        worker = importlib.import_module("molior.molior.worker")

        async def run():
            tasks = [asyncio.ensure_future(worker.run_source_build(b.id)) for b in builds]
            await asyncio.sleep(0)          # the first builds hold the slots, the others wait
            for b in builds:
                if abort and b.id in abort:
                    b.buildstate = "build_failed"
            await asyncio.gather(*tasks)

        asyncio.run(run())
        sys.modules.pop("molior.molior.worker", None)
    return peak[0], started


def sources(n, state="new"):
    return [FakeBuild(i, state, "source") for i in range(1, n + 1)]


def test_source_builds_are_limited():
    peak, started = run_slots(2, sources(6))
    assert peak == 2
    assert sorted(started) == [1, 2, 3, 4, 5, 6]


def test_source_builds_without_limit_run_all_at_once():
    for limit in (0, None, {}):     # 0, missing key (Configuration returns {}) or no int: no limit
        peak, started = run_slots(limit, sources(5))
        assert peak == 5


def test_source_build_aborted_while_waiting_is_not_started():
    """The abort sets a waiting source build (new) to build_failed: it must not start when it gets a slot."""
    builds = sources(4)
    peak, started = run_slots(1, builds, abort={2, 4})
    assert sorted(started) == [1, 3]


def test_retried_source_waits_for_a_slot_too():
    """needs_build (retry) and build_failed (src_build of a failed build) are started when they get a slot."""
    builds = [FakeBuild(1, "needs_build", "source"), FakeBuild(2, "build_failed", "source"), FakeBuild(3, "new", "source")]
    peak, started = run_slots(1, builds)
    assert peak == 1
    assert sorted(started) == [1, 2, 3]


def test_mirror_builds_are_left_to_startup_mirror():
    """a mirror keeps downloading on aptly while molior restarts: startup_mirror continues or fails it"""
    building = FakeBuild(1, "building", "mirror")
    publishing = FakeBuild(2, "publishing", "mirror")
    session = run_cleanup([building, publishing])
    assert building.buildstate == "building"
    assert publishing.buildstate == "publishing"
    assert session.commits == 0
