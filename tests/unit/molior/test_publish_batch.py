"""
Publish batches per projectversion (molior/molior/publisher.py): the builds waiting for their publish to a
projectversion are added to the repository in one go and republished once, the projectversions in parallel.

Runs on an in-memory SQLite database with the real models and the real aptly queue; aptly, the file preparation and
the build logs are mocked.
"""
import asyncio
import importlib
import pkgutil

from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
import molior.model  # noqa: E402
from molior.model.database import Base  # noqa: E402

for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.molior import publisher as publisher_module  # noqa: E402
from molior.molior import worker_aptly  # noqa: E402
from molior.molior.aptly_queue import AptlyQueue  # noqa: E402

NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


class FakeRepo:
    """The aptly repository of a projectversion; republish can be held to add builds while a batch runs."""

    def __init__(self, name):
        self.name = name
        self.added = []        # the files of each add
        self.republished = []  # the files added before each republish
        self.log = []
        self.fail_add = False
        self.fail_republish = False
        self.hold = None

    async def add_packages(self, files, ci_build=False):
        self.added.append(list(files))
        self.log.append("add")
        return not self.fail_add

    async def republish(self, ci_build=False):
        if self.hold:
            await self.hold.wait()
        self.republished.append([f for files in self.added for f in files])
        self.log.append("republish")
        return not self.fail_republish

    async def remove_packages(self, packages, ci_build=False):
        self.log.append("remove")
        return True


class DbSession:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self.db

    def __exit__(self, *args):
        pass


class Publishing:
    """A Publisher with the aptly queue running as in the aptly worker; the repositories by projectversion name."""

    def __init__(self, publisher, queue, repos):
        self.publisher = publisher
        self.queue = queue
        self.repos = repos
        self.fail_prepare = set()
        self.events = []  # the other tasks, with the number of republishes before them
        self.runner = None

    def repo(self, name):
        return self.repos.setdefault(name, FakeRepo(name))

    async def process(self, items):
        if items[0].publish:
            await self.publisher.run_items(items)
        else:
            self.events.append((items[0], sum(len(r.republished) for r in self.repos.values())))

    def start(self):
        self.runner = asyncio.ensure_future(self.queue.run(self.process))

    def publish(self, build_id):
        """As scheduler.publish: the publish task in the lists of its projectversions."""
        self.queue.put(publisher_module.PublishTask(build_id))

    async def join(self):
        await until(lambda: not self.queue.pending())
        self.queue.stop()
        await asyncio.wait_for(self.runner, 5)


def delete_build(build_id, pv_id):
    """A DeleteBuildTask in the list of the projectversion (the test does not run it)."""
    task = worker_aptly.DeleteBuildTask(build_id)
    task.keys = frozenset({pv_id})
    task.find_keys = lambda: task.keys
    return task


@contextmanager
def publishing(db, batch_size=50):
    repos = {}

    def repository(pv):
        return repos.setdefault(pv.name, FakeRepo(pv.name))

    async def prepare_deb(build_id, sourcename, version, architecture):
        if build_id in ctx.fail_prepare:
            return None
        return ["%d.deb" % build_id], "%d.changes" % build_id

    async def prepare_source(build_id, repo_id, sourcename, version):
        return ["%d.dsc" % build_id], None

    schedule = AsyncMock()
    with patch.object(publisher_module, "Session", lambda: DbSession(db)), \
         patch.object(worker_aptly, "Session", lambda: DbSession(db)), \
         patch.object(publisher_module, "repository", repository), \
         patch.object(publisher_module, "prepare_deb", prepare_deb), \
         patch.object(publisher_module, "prepare_source", prepare_source), \
         patch.object(publisher_module, "remove_files", MagicMock()), \
         patch.object(publisher_module, "delete_buildtask", MagicMock()), \
         patch.object(publisher_module, "buildlog", AsyncMock()), \
         patch.object(publisher_module, "buildlogtitle", AsyncMock()), \
         patch.object(publisher_module, "buildlogdone", AsyncMock()), \
         patch.object(publisher_module.scheduler, "schedule", schedule), \
         patch.object(worker_aptly, "buildlog", AsyncMock()), \
         patch("molior.ops.aptly.buildlog", AsyncMock()), \
         patch.object(Build, "abort_waiting_builds", AsyncMock()), \
         patch("molior.model.build.buildlog_header"), patch("molior.model.build.notify", AsyncMock()), \
         patch("molior.model.build.buildlog", AsyncMock()), patch("molior.model.build.buildlogtitle", AsyncMock()), \
         patch("molior.model.build.buildlogdone", AsyncMock()):
        publisher = publisher_module.Publisher(AsyncMock(return_value=([], [])))
        ctx = Publishing(publisher, AptlyQueue(max_parallel=4, publish_batch_size=batch_size), repos)
        ctx.schedule = schedule
        yield ctx


def projectversion(db, name):
    base = ProjectVersion(name="13", project=Project(name="trixie-" + name, is_mirror=True))
    pv = ProjectVersion(name=name, project=Project(name="proj-" + name), basemirror=base)
    db.add(pv)
    db.commit()
    return pv


def builds(db, debs, source_state="successful", projectversions=None, sourcename="pkg", version="1.0"):
    """A top build, its source build and deb builds, debs: list of (projectversion, arch)."""
    common = dict(createdstamp=NOW, sourcename=sourcename, version=version)
    top = Build(buildtype="build", buildstate="building", **common)
    src = Build(buildtype="source", buildstate=source_state, parent=top, **common)
    if projectversions:
        src.projectversions = "{%s}" % ",".join(str(pv.id) for pv in projectversions)
    result = [Build(buildtype="deb", buildstate="needs_publish", parent=src, projectversion=pv, architecture=arch,
                    **common) for pv, arch in debs]
    db.add(top)
    db.commit()
    return src, result


async def until(condition):
    """Waits until the condition is true, fails after a while (a bug must not hang the test run)."""
    for _ in range(5000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition not reached")


def states(db, items):
    for item in items:
        db.refresh(item)
    return [item.buildstate for item in items]


def deb_files(debs):
    return ["%d.deb" % deb.id for deb in debs]


def test_waiting_builds_are_published_in_one_batch_per_projectversion(db):
    pv1 = projectversion(db, "1")
    pv2 = projectversion(db, "2")
    _, debs = builds(db, [(pv1, "amd64"), (pv1, "arm64"), (pv2, "amd64")])
    src, _ = builds(db, [(pv1, "amd64")], source_state="needs_publish", projectversions=[pv1], sourcename="other")

    async def run(ctx):
        for deb in debs:
            ctx.publish(deb.id)
        ctx.publish(src.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        # one add with the files of all builds (the source first), one republish
        assert ctx.repos["1"].added == [["%d.dsc" % src.id] + deb_files(debs[:2])]
        assert ctx.repos["1"].log == ["add", "republish"]
        assert ctx.repos["2"].added == [deb_files(debs[2:])]
        assert ctx.schedule.await_count == 2  # once per batch
        assert ctx.publisher.retention.await_count == 2  # once per source and projectversion
    assert states(db, debs + [src]) == ["successful"] * 4
    assert debs[0].parent.parent.buildstate == "successful"


def test_build_arriving_while_a_batch_runs_forms_the_next_batch(db):
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "amd64"), (pv, "arm64"), (pv, "armhf")])

    async def run(ctx):
        repo = ctx.repo("1")
        repo.hold = asyncio.Event()
        ctx.start()
        ctx.publish(debs[0].id)
        await until(lambda: repo.added)
        ctx.publish(debs[1].id)  # the projectversion is busy: they wait in its list
        ctx.publish(debs[2].id)
        repo.hold.set()
        await ctx.join()
        return repo

    with publishing(db) as ctx:
        repo = asyncio.run(run(ctx))
    assert repo.added == [deb_files(debs[:1]), deb_files(debs[1:])]
    assert states(db, debs) == ["successful"] * 3


def test_batch_size_is_limited(db):
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "a%d" % i) for i in range(5)])

    async def run(ctx):
        for deb in debs:
            ctx.publish(deb.id)
        ctx.start()
        await ctx.join()

    with publishing(db, batch_size=2) as ctx:
        asyncio.run(run(ctx))
        assert ctx.repos["1"].added == [deb_files(debs[:2]), deb_files(debs[2:4]), deb_files(debs[4:])]
    assert states(db, debs) == ["successful"] * 5


def test_a_build_whose_files_cannot_be_prepared_fails_alone(db):
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "amd64"), (pv, "arm64")])

    async def run(ctx):
        ctx.fail_prepare.add(debs[0].id)
        for deb in debs:
            ctx.publish(deb.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        assert ctx.repos["1"].added == [deb_files(debs[1:])]
    assert states(db, debs) == ["publish_failed", "successful"]
    assert debs[0].parent.parent.buildstate == "build_failed"


def test_add_error_fails_the_batch(db):
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "amd64"), (pv, "arm64")])

    async def run(ctx):
        ctx.repo("1").fail_add = True
        for deb in debs:
            ctx.publish(deb.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        assert ctx.repos["1"].republished == []
    assert states(db, debs) == ["publish_failed", "publish_failed"]


def test_republish_error_fails_the_batch(db):
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "amd64"), (pv, "arm64")])

    async def run(ctx):
        ctx.repo("1").fail_republish = True
        for deb in debs:
            ctx.publish(deb.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        ctx.publisher.retention.assert_awaited_once()  # the selection runs before the republish
    assert states(db, debs) == ["publish_failed", "publish_failed"]


def test_obsolete_versions_are_removed_before_the_single_republish(db):
    pv = projectversion(db, "1")
    _, old = builds(db, [(pv, "amd64")], version="0.9")
    _, debs = builds(db, [(pv, "amd64")])
    old[0].buildstate = "successful"
    db.commit()

    async def run(ctx):
        ctx.publisher.retention.return_value = ([old[0].id], [("pkg", "0.9", "amd64")])
        ctx.publish(debs[0].id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        assert ctx.repos["1"].log == ["add", "remove", "republish"]
        published = ctx.publisher.retention.call_args.args[2]
        assert published == {debs[0].id}
    assert states(db, debs) == ["successful"]
    assert db.get(Build, old[0].id) is None  # deleted after the republish


def test_abort_while_the_batch_runs_wins(db):
    pv = projectversion(db, "1")
    src, debs = builds(db, [(pv, "amd64")])
    top_id = src.parent.id

    async def run(ctx):
        repo = ctx.repo("1")
        repo.hold = asyncio.Event()
        ctx.start()
        ctx.publish(debs[0].id)
        await until(lambda: repo.added)
        await worker_aptly.AbortTask(top_id).run()
        repo.hold.set()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
    assert states(db, debs) == ["publish_failed"]
    assert src.parent.buildstate == "build_failed"


def test_source_of_several_projectversions_is_successful_when_all_are_done(db):
    pv1 = projectversion(db, "1")
    pv2 = projectversion(db, "2")
    src, debs = builds(db, [(pv1, "amd64"), (pv2, "amd64")], source_state="needs_publish", projectversions=[pv1, pv2])
    for deb in debs:
        deb.buildstate = "new"
    db.commit()

    async def run(ctx):
        ctx.publish(src.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
        assert ctx.repos["1"].added == [["%d.dsc" % src.id]]
        assert ctx.repos["2"].added == [["%d.dsc" % src.id]]
    assert states(db, [src]) == ["successful"]
    assert states(db, debs) == ["needs_build", "needs_build"]


def test_source_fails_if_one_projectversion_fails(db):
    pv1 = projectversion(db, "1")
    pv2 = projectversion(db, "2")
    src, debs = builds(db, [(pv1, "amd64")], source_state="needs_publish", projectversions=[pv1, pv2])

    async def run(ctx):
        ctx.repo("2").fail_republish = True
        ctx.publish(src.id)
        ctx.start()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
    assert states(db, [src]) == ["publish_failed"]
    assert src.parent.buildstate == "build_failed"


def test_projectversions_are_published_in_parallel(db):
    pv1 = projectversion(db, "1")
    pv2 = projectversion(db, "2")
    _, debs = builds(db, [(pv1, "amd64"), (pv2, "amd64")])

    async def run(ctx):
        repo1 = ctx.repo("1")
        repo1.hold = asyncio.Event()
        ctx.publish(debs[0].id)
        ctx.publish(debs[1].id)
        ctx.start()
        await until(lambda: ctx.repo("2").republished)  # while pv 1 waits
        repo1.hold.set()
        await ctx.join()

    with publishing(db) as ctx:
        asyncio.run(run(ctx))
    assert states(db, debs) == ["successful", "successful"]


def test_publish_after_another_message_of_the_projectversion_keeps_the_order(db):
    """A delete of the projectversion between two publishes: they are not published in the same batch."""
    pv = projectversion(db, "1")
    _, debs = builds(db, [(pv, "amd64"), (pv, "arm64"), (pv, "armhf")])

    async def run(ctx):
        repo = ctx.repo("1")
        repo.hold = asyncio.Event()
        ctx.start()
        ctx.publish(debs[0].id)
        await until(lambda: repo.added)
        # while the first batch runs: publish, delete, publish
        ctx.publish(debs[1].id)
        ctx.queue.put(delete_build(100, pv.id))
        ctx.publish(debs[2].id)
        repo.hold.set()
        await ctx.join()
        return repo

    with publishing(db) as ctx:
        repo = asyncio.run(run(ctx))
        assert ctx.events == [(delete_build(100, pv.id), 2)]
    assert repo.added == [deb_files(debs[:1]), deb_files(debs[1:2]), deb_files(debs[2:])]
