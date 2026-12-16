"""
Tests for continuing a mirror after a molior restart (molior/molior/aptly_mirror.py):
mirror_resume_state, mirror_pending_tasks and finalize_mirror.

Case: restart while trixie/13.8 is downloading. aptly has the update tasks of 4 components, 2 of them
done, 2 still running, and queued snapshot tasks (state 0). molior must wait for all of them before the
snapshots and the publish, and must not delete the mirror.
"""
import asyncio

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from molior.molior import scheduler as scheduler_module
from molior.molior import aptly_mirror
from molior.molior.aptly_mirror import finalize_mirror, mirror_aptly_names, mirror_pending_tasks, mirror_resume_state

COMPONENTS = ["main", "contrib", "non-free", "non-free-firmware"]
NAMES = mirror_aptly_names("", "", "trixie", "13.8", COMPONENTS)

# aptly task list after a restart during the download
RESTART_TASKS = [
    {"ID": 1, "State": 1, "Name": "Update mirror trixie-13.8-main"},
    {"ID": 2, "State": 2, "Name": "Update mirror trixie-13.8-contrib"},
    {"ID": 3, "State": 1, "Name": "Update mirror trixie-13.8-non-free"},
    {"ID": 4, "State": 2, "Name": "Update mirror trixie-13.8-non-free-firmware"},
    {"ID": 5, "State": 0, "Name": "Create snapshot of mirror trixie-13.8-main"},
    {"ID": 6, "State": 2, "Name": "Create snapshot of mirror trixie-13.8-contrib"},
    {"ID": 7, "State": 0, "Name": "Create snapshot of mirror trixie-13.8-non-free"},
    {"ID": 8, "State": 2, "Name": "Create snapshot of mirror trixie-13.8-non-free-firmware"},
    {"ID": 9, "State": 0, "Name": "Delete mirror trixie-13.8-main"},
]


def test_aptly_names():
    assert NAMES == ["trixie-13.8-main", "trixie-13.8-contrib", "trixie-13.8-non-free", "trixie-13.8-non-free-firmware"]
    assert mirror_aptly_names("bookworm", "12.5", "docker", "1", ["stable"]) == ["bookworm-12.5-docker-1-stable"]
    assert mirror_aptly_names("bookworm", "12.5", "flat", "1", [""]) == ["bookworm-12.5-flat-1"]


def test_resume_follows_all_update_tasks():
    assert mirror_resume_state(RESTART_TASKS, NAMES) == ("updating", [1, 2, 3, 4])


def test_resume_ignores_other_mirrors():
    tasks = [{"ID": 1, "State": 1, "Name": "Update mirror trixie-13.8-1-main"},
             {"ID": 2, "State": 1, "Name": "Update mirror bookworm-12.5-trixie-13.8-main"}]
    assert mirror_resume_state(tasks, NAMES) == (None, [])
    assert mirror_resume_state([], NAMES) == (None, [])


def test_resume_takes_latest_update_run():
    tasks = [{"ID": 1, "State": 3, "Name": "Update mirror trixie-13.8-main"},
             {"ID": 2, "State": 3, "Name": "Update mirror trixie-13.8-contrib"},
             {"ID": 10, "State": 1, "Name": "Update mirror trixie-13.8-main"},
             {"ID": 11, "State": 0, "Name": "Update mirror trixie-13.8-contrib"}]
    assert mirror_resume_state(tasks, NAMES[:2]) == ("updating", [10, 11])


def test_resume_publishing():
    publish = "Publish snapshot: " + ", ".join(NAMES)
    tasks = RESTART_TASKS + [{"ID": 12, "State": 1, "Name": publish}]
    assert mirror_resume_state(tasks, NAMES) == ("publishing", [12])
    # an old publish task does not hide a newer update run
    tasks = [{"ID": 1, "State": 2, "Name": publish}, {"ID": 2, "State": 1, "Name": "Update mirror trixie-13.8-main"}]
    assert mirror_resume_state(tasks, NAMES) == ("updating", [2])


def test_pending_tasks():
    assert mirror_pending_tasks(RESTART_TASKS, NAMES) == [1, 3, 5, 7, 9]
    assert mirror_pending_tasks(RESTART_TASKS, ["trixie-13.8-contrib"]) == []
    assert mirror_pending_tasks([{"ID": 1, "State": 0, "Name": "Update mirror trixie-13.8-main-x"}], NAMES) == []


class Query:
    def __init__(self, result):
        self.result = result

    def join(self, *args):
        return self

    def order_by(self, *args):
        return self

    def filter(self, *args):
        return self

    def first(self):
        return self.result


class FakeSession:
    def __init__(self, build, mirror):
        self.build = build
        self.mirror = mirror
        self.commits = 0

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def query(self, model):
        return Query(self.build if model is aptly_mirror.Build else self.mirror)

    def commit(self):
        self.commits += 1

    def refresh(self, obj):
        pass


class FakeAptly:
    """aptly with the tasks of RESTART_TASKS: the downloads 1 and 3 run for `polls` polls, then succeed."""

    def __init__(self, polls=2, snapshots=(), publish_error=None):
        self.session = None
        self.commits_at_first_poll = None
        self.polls = {1: polls, 3: polls}
        self.snapshots = set(snapshots)
        self.publish_error = publish_error
        self.tasks = [dict(t) for t in RESTART_TASKS]
        self.snapshot_calls = []
        self.mirror_delete = AsyncMock()
        self.publish_progress = []

    def task(self, task_id):
        return next(t for t in self.tasks if t["ID"] == task_id)

    async def mirror_get_progress(self, task_id):
        if self.commits_at_first_poll is None:
            self.commits_at_first_poll = self.session.commits
        if task_id in self.polls:
            self.polls[task_id] -= 1
            if self.polls[task_id] <= 0:
                self.task(task_id)["State"] = 2
        if task_id == 20:
            return {"State": 2, "TotalNumberOfPackages": 1, "RemainingNumberOfPackages": 0}
        done = self.task(task_id)["State"] == 2
        return {"State": self.task(task_id)["State"], "TotalNumberOfPackages": 10,
                "RemainingNumberOfPackages": 0 if done else 5,
                "TotalDownloadSize": 100, "RemainingDownloadSize": 0 if done else 50}

    async def get_tasks(self):
        # the queued snapshots 5, 7 and the delete 9 run once the downloads are done
        if all(self.task(i)["State"] == 2 for i in (1, 3)):
            for t in self.tasks:
                if t["ID"] in (5, 7):
                    t["State"] = 2
                    self.snapshots.add(t["Name"].split()[-1])
                if t["ID"] == 9:
                    t["State"] = 3  # aptly refuses: the mirror has snapshots
        return self.tasks

    async def snapshot_exists(self, name):
        return name in self.snapshots

    async def mirror_snapshot(self, base_mirror, base_mirror_version, mirror, version, components):
        self.snapshot_calls.append(list(components))
        ids = []
        for i, name in enumerate(mirror_aptly_names(base_mirror, base_mirror_version, mirror, version, components)):
            self.snapshots.add(name)
            self.tasks.append({"ID": 30 + i, "State": 0, "Name": f"Create snapshot of mirror {name}"})
            ids.append(30 + i)
        return ids

    async def get_task_state(self, task_id):
        task = self.task(task_id)
        state = task["State"]
        task["State"] = 2  # queued on the first poll, done on the next
        return {"State": state}

    async def mirror_publish(self, *args):
        if self.publish_error:
            raise Exception(self.publish_error)
        self.tasks.append({"ID": 20, "State": 1, "Name": "Publish snapshot: " + ", ".join(NAMES)})
        return 20

    # not published, see RollingAptly
    async def mirror_publish_sources(self, *args):
        return None


class RollingAptly(FakeAptly):
    """a published (rolling) mirror: its snapshots are published, a new update switches the publish point"""

    def __init__(self, published):
        super().__init__(polls=1)
        self.tasks = [t for t in self.tasks if t["ID"] not in (5, 7, 9)]
        self.published = list(published)
        self.snapshots = set(published)
        self.calls = []

    async def mirror_publish_sources(self, *args):
        return [{"Component": component, "Name": name} for component, name in zip(COMPONENTS, self.published)]

    async def mirror_snapshot_as(self, mirrorname, snapshot_name):
        self.calls.append(("snapshot", mirrorname, snapshot_name))
        self.snapshots.add(snapshot_name)
        task_id = 40 + len(self.calls)
        self.tasks.append({"ID": task_id, "State": 0, "Name": f"Create snapshot {snapshot_name}"})
        return task_id

    async def mirror_publish_switch(self, *args):
        sources = args[5]
        self.calls.append(("switch", [s["Name"] for s in sources]))
        self.published = [s["Name"] for s in sources]
        self.tasks.append({"ID": 20, "State": 1, "Name": "Update published snapshot repository"})
        return 20

    async def mirror_publish(self, *args):
        raise AssertionError("a published mirror is switched, not published again")

    async def DELETE(self, path):
        name = path.split("/")[-1]
        assert name not in self.published, f"published snapshot {name} deleted"
        self.calls.append(("delete", name))
        self.snapshots.discard(name)
        return {"ID": 60}

    async def snapshot_rename(self, name, new_name):
        self.calls.append(("rename", name, new_name))
        self.snapshots.discard(name)
        self.snapshots.add(new_name)
        self.published = [new_name if n == name else n for n in self.published]
        return 61

    async def wait_task(self, task_id):
        return True


RELEASE_DATE = datetime(2026, 11, 8, 10, 42, 55, tzinfo=timezone.utc)


def make_build_and_mirror(mirror_state):
    build = MagicMock()
    for method in ("log", "logtitle", "logdone", "set_publishing", "set_publish_failed", "set_failed", "set_successful"):
        setattr(build, method, AsyncMock())
    mirror = MagicMock()
    mirror.mirror_state = mirror_state
    mirror.is_basemirror = False
    mirror.mirror_distribution = "trixie"
    mirror.mirror_slash_workaround = False

    async def set_mirror_state(state):
        mirror.mirror_state = state
    mirror.set_mirror_state = AsyncMock(side_effect=set_mirror_state)
    return build, mirror


def run_finalize(aptly, mirror_state, task_ids, components=COMPONENTS, release_date=None, mirrorversion=None,
                 mark=None):
    """
    release_date: the Date of the Release file of the update, stored in mirrorversion once published
    mark: mark_outdated_builds, called after the update of a rolling mirror (mirror.is_locked False)
    """
    build, mirror = make_build_and_mirror(mirror_state)
    if mark:
        mirror.is_locked = False
    aptly.session = FakeSession(build, mirror)
    with patch.object(aptly_mirror, "Session", aptly.session), \
            patch.object(aptly_mirror, "get_aptly_connection", return_value=aptly), \
            patch.object(aptly_mirror, "notify", AsyncMock()), \
            patch.object(aptly_mirror, "get_mirrorversion", MagicMock(return_value=mirrorversion)), \
            patch.object(aptly_mirror, "mark_outdated_builds", mark or MagicMock(return_value=[])), \
            patch.object(aptly_mirror, "auto_rerelease_after_mirror", AsyncMock()), \
            patch.object(aptly_mirror.asyncio, "sleep", AsyncMock()):
        asyncio.run(finalize_mirror(1, "", "", "trixie", "13.8", components, ["amd64"], task_ids, release_date))
    return build, mirror


def test_finalize_after_restart_waits_for_all_downloads_and_queued_snapshots():
    # snapshots of the 2 finished components exist already (tasks 6 and 8)
    aptly = FakeAptly(polls=3, snapshots={"trixie-13.8-contrib", "trixie-13.8-non-free-firmware"})
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4])

    assert aptly.task(1)["State"] == 2 and aptly.task(3)["State"] == 2
    # the queued snapshots 5 and 7 made the rest: nothing to create, nothing deleted
    assert aptly.snapshot_calls == []
    aptly.mirror_delete.assert_not_called()
    build.set_publish_failed.assert_not_called()
    build.set_successful.assert_awaited_once()
    assert mirror.mirror_state == "ready"


def test_finalize_rolling_mirror_switches_the_publish():
    """the second update of a published mirror: new snapshots, publish switch, the old ones deleted"""
    aptly = RollingAptly(NAMES)
    mirrorversion = SimpleNamespace(last_update=None)
    mark = MagicMock(return_value=[100, 101])
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4], release_date=RELEASE_DATE,
                                 mirrorversion=mirrorversion, mark=mark)

    assert aptly.calls[:4] == [("snapshot", name, f"{name}-tmp") for name in NAMES]
    assert aptly.calls[4] == ("switch", [f"{name}-tmp" for name in NAMES])
    assert aptly.calls[5:] == [c for name in NAMES for c in (("delete", name), ("rename", f"{name}-tmp", name))]
    assert aptly.published == NAMES
    assert aptly.snapshots == set(NAMES)
    build.set_publish_failed.assert_not_called()
    build.set_successful.assert_awaited_once()
    assert mirror.mirror_state == "ready"
    assert mirrorversion.last_update == RELEASE_DATE
    assert "I: switching the published mirror to the new snapshots\n" in build_log(build)
    # the deb builds using the updated rolling mirror are outdated
    mark.assert_called_once_with(aptly.session, mirror.id)
    assert "I: 2 deb build(s) using this mirror are outdated now\n" in build_log(build)


def test_finalize_rolling_mirror_after_interrupted_switch():
    """the tmp snapshots are published (rename not done): the new snapshots get the mirror names"""
    aptly = RollingAptly([f"{name}-tmp" for name in NAMES])
    aptly.snapshots |= {NAMES[0]}  # an old unpublished snapshot left
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4])

    assert aptly.calls[0] == ("delete", NAMES[0])
    assert ("switch", NAMES) in aptly.calls
    assert not [c for c in aptly.calls if c[0] == "rename"]
    assert aptly.published == NAMES
    assert aptly.snapshots == set(NAMES)
    build.set_successful.assert_awaited_once()


def test_finalize_creates_only_missing_snapshots():
    aptly = FakeAptly(polls=1, snapshots={"trixie-13.8-contrib"})
    aptly.tasks = [t for t in aptly.tasks if t["ID"] not in (5, 7, 9)]
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4])

    assert aptly.snapshot_calls == [["main", "non-free", "non-free-firmware"]]
    build.set_successful.assert_awaited_once()


def test_finalize_flat_mirror_creates_its_snapshot():
    """A flat mirror (no components) has one aptly mirror: its snapshot is created before the publish."""
    aptly = FakeAptly(polls=1)
    aptly.tasks = [{"ID": 1, "State": 1, "Name": "Update mirror trixie-13.8"},
                   {"ID": 3, "State": 2, "Name": "Update mirror other-1"}]
    build, mirror = run_finalize(aptly, "updating", [1], components=[])

    assert aptly.snapshot_calls == [[None]]
    assert "trixie-13.8" in aptly.snapshots
    build.set_publish_failed.assert_not_called()
    build.set_successful.assert_awaited_once()


def test_finalize_queued_update_is_not_taken_as_done():
    aptly = FakeAptly(polls=2)
    aptly.task(1)["State"] = 0
    aptly.task(3)["State"] = 0
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4])

    assert aptly.polls == {1: 0, 3: 0}  # polled until done
    build.set_successful.assert_awaited_once()


def test_finalize_publish_error_keeps_the_mirror():
    aptly = FakeAptly(polls=1, publish_error="unable to publish: snapshot with name trixie-13.8-main not found")
    mirrorversion = SimpleNamespace(last_update=None)
    build, mirror = run_finalize(aptly, "updating", [1, 2, 3, 4], release_date=RELEASE_DATE,
                                 mirrorversion=mirrorversion)

    aptly.mirror_delete.assert_not_called()
    build.set_publish_failed.assert_awaited_once()
    build.logdone.assert_awaited_once()
    assert mirror.mirror_state == "error"
    assert mirrorversion.last_update is None


@pytest.mark.parametrize("state", [1, 2])
def test_finalize_continues_publishing(state):
    aptly = FakeAptly()
    aptly.tasks.append({"ID": 20, "State": state, "Name": "Publish snapshot: " + ", ".join(NAMES)})
    build, mirror = run_finalize(aptly, "publishing", [20])

    build.set_successful.assert_awaited_once()
    assert mirror.mirror_state == "ready"


@pytest.mark.parametrize("state,task_ids", [("updating", [1, 2, 3, 4]), ("publishing", [20])])
def test_finalize_no_transaction_open_while_waiting(state, task_ids):
    """the session reads build and mirror, then commits before polling aptly (postgres may restart meanwhile)"""
    aptly = FakeAptly(polls=1)
    if state == "publishing":
        aptly.tasks.append({"ID": 20, "State": 1, "Name": "Publish snapshot: " + ", ".join(NAMES)})
    run_finalize(aptly, state, task_ids)
    assert aptly.commits_at_first_poll == 1


# publish task name of aptly 1.6
PUBLISH_1_6_3 = ('Publish snapshot repository trixie/13.8/trixie with components "main", "contrib", "non-free", '
                 '"non-free-firmware" and sources "trixie-13.8-main", "trixie-13.8-contrib", "trixie-13.8-non-free", '
                 '"trixie-13.8-non-free-firmware"')

# aptly task list of a published mirror: all tasks ended
PUBLISHED_TASKS = [dict(t, State=3 if t["ID"] in (1, 5) else 2) for t in RESTART_TASKS] + [
    {"ID": 13, "State": 2, "Name": "Update mirror trixie-13.8-main"},
    {"ID": 14, "State": 2, "Name": "Update mirror trixie-13.8-contrib"},
    {"ID": 15, "State": 2, "Name": "Update mirror trixie-13.8-non-free"},
    {"ID": 16, "State": 2, "Name": "Update mirror trixie-13.8-non-free-firmware"},
    {"ID": 21, "State": 2, "Name": PUBLISH_1_6_3},
]


def test_publish_task_name_of_aptly_1_6_3():
    assert aptly_mirror.is_mirror_publish_task(PUBLISH_1_6_3, NAMES)
    assert aptly_mirror.is_mirror_publish_task("Publish snapshot: " + ", ".join(NAMES), NAMES)
    # another mirror, or only some of the components
    assert not aptly_mirror.is_mirror_publish_task(PUBLISH_1_6_3.replace("13.8", "13.9"), NAMES)
    assert not aptly_mirror.is_mirror_publish_task(PUBLISH_1_6_3, NAMES[:2])
    assert not aptly_mirror.is_mirror_publish_task("Update mirror trixie-13.8-main", NAMES)


def test_resume_finds_the_publish_of_aptly_1_6_3():
    """the publish (21) is newer than the updates 13 to 16"""
    assert mirror_resume_state(PUBLISHED_TASKS, NAMES) == ("publishing", [21])


def test_finalize_failed_publish_keeps_the_snapshots():
    """the snapshots may be published already (aptly refuses to drop them)"""
    aptly = FakeAptly()
    aptly.mirror_snapshot_delete = AsyncMock()
    aptly.tasks.append({"ID": 25, "State": 3, "Name": PUBLISH_1_6_3})
    build, mirror = run_finalize(aptly, "publishing", [25])

    aptly.mirror_snapshot_delete.assert_not_called()
    build.set_publish_failed.assert_awaited_once()
    build.logdone.assert_awaited_once()
    assert mirror.mirror_state == "error"


class ListQuery:
    """query(...).join/filter(...).all()/first(): returns the next result of the list given for the model"""

    def __init__(self, results):
        self.results = results

    def join(self, *args):
        return self

    def order_by(self, *args):
        return self

    def filter(self, *args):
        return self

    def all(self):
        return self.results.pop(0)

    def first(self):
        found = self.results.pop(0)
        return found[0] if found else None

    def scalar(self):
        """query(func.now()).scalar(): the start time of startup_mirror (the filters are ignored)"""
        return datetime(2026, 1, 1, tzinfo=timezone.utc)


class StartupSession(FakeSession):
    def __init__(self, results):
        super().__init__(None, None)
        self.results = results

    def query(self, model):
        return ListQuery(self.results["build" if model is aptly_mirror.Build else "mirror"])


def make_mirror_build(build_id, buildstate):
    build = MagicMock()
    build.id = build_id
    build.buildstate = buildstate
    for method in ("log", "logdone", "set_building", "set_publishing", "set_failed", "set_publish_failed"):
        setattr(build, method, AsyncMock())
    return build


def run_startup(tasks, mirrors, builds):
    """mirrors: [(mirror, its build or None if it has no task on aptly: then its build is not looked up)],
    builds: the mirror builds in building/publishing"""
    results = {"mirror": [[m for m, _ in mirrors]], "build": [[b] for _, b in mirrors if b] + [builds]}
    aptly = MagicMock()
    aptly.get_tasks = AsyncMock(side_effect=tasks)
    loop = MagicMock()
    with patch.object(aptly_mirror, "Session", StartupSession(results)), \
            patch.object(aptly_mirror, "get_aptly_connection", return_value=aptly), \
            patch.object(aptly_mirror, "finalize_mirror", MagicMock()) as finalize, \
            patch.object(aptly_mirror.asyncio, "get_event_loop", return_value=loop), \
            patch.object(aptly_mirror.asyncio, "sleep", AsyncMock()):
        asyncio.run(aptly_mirror.startup_mirror())
    return finalize, loop


def make_mirror(name, version, state):
    _, mirror = make_build_and_mirror(state)
    mirror.project.name = name
    mirror.is_basemirror = True
    mirror.name = version
    mirror.id = 30879
    mirror.mirror_components = ",".join(COMPONENTS)
    mirror.mirror_architectures = "{amd64}"
    mirror.mirror_with_sources = True
    return mirror


def test_startup_continues_running_mirror_and_fails_orphans():
    trixie = make_mirror("trixie", "13.8", "updating")
    trixie_build = make_mirror_build(100, "building")
    old = make_mirror("jessie", "8.11", "error")
    orphan = make_mirror_build(17, "publishing")

    # aptly answers on the second attempt
    finalize, loop = run_startup([Exception("aptly not up"), RESTART_TASKS],
                                 [(trixie, trixie_build), (old, None)], [trixie_build, orphan])

    assert finalize.call_args.args[0] == 100
    assert finalize.call_args.args[-1] == [1, 2, 3, 4]
    assert loop.create_task.call_count == 1
    trixie_build.set_building.assert_awaited_once()
    trixie_build.set_failed.assert_not_called()
    assert trixie.mirror_state == "updating"
    old.set_mirror_state.assert_not_called()  # error without tasks stays error, no log line
    orphan.set_publish_failed.assert_awaited_once()
    orphan.logdone.assert_awaited_once()


def test_startup_without_tasks_fails_the_mirror_build():
    trixie = make_mirror("trixie", "13.8", "updating")
    build = make_mirror_build(100, "building")
    finalize, loop = run_startup([[]], [(trixie, None)], [build])

    finalize.assert_not_called()
    assert trixie.mirror_state == "error"
    build.set_failed.assert_awaited_once()


# missing aptly mirrors (e.g. trixie-13.8-main was deleted after its update failed, the other components are kept):
# update and init of the mirror create the missing ones

class RecreateAptly:
    """aptly with the mirrors in `existing`; records creates and updates."""

    def __init__(self, existing, create_error=None, published=(), dry_run=None):
        self.existing = set(existing)
        self.create_error = create_error
        self.created = []
        self.updated = []
        self.published = published  # the sources of the publish point (a published mirror)
        self.dry_run = dry_run      # (packages, size) of mirror_dry_run
        self.dry_runs = 0

    async def mirror_exists(self, name):
        return name in self.existing

    async def mirror_create(self, mirror, version, base_mirror, base_mirror_version, url, dist, components,
                            architectures, mirror_filter, skip_existing=False, **kwargs):
        if self.create_error:
            raise Exception(self.create_error)
        created = []
        for name in mirror_aptly_names(base_mirror, base_mirror_version, mirror, version, components):
            if skip_existing and name in self.existing:
                continue
            if name in self.existing:
                raise Exception(f"mirror with name {name} already exists")
            self.existing.add(name)
            created.append(name)
        self.created += created
        return created

    async def snapshot_exists(self, name):
        return False

    async def mirror_publish_sources(self, *args):
        return [{"Name": name} for name in self.published]

    async def mirror_dry_run(self, base_mirror, base_mirror_version, mirror, version, components):
        self.dry_runs += 1
        return self.dry_run

    async def mirror_update(self, base_mirror, base_mirror_version, mirror, version, components):
        names = mirror_aptly_names(base_mirror, base_mirror_version, mirror, version, components)
        missing = [name for name in names if name not in self.existing]
        if missing:
            raise aptly_mirror.AptlyError(f"mirror {missing[0]} not found")
        self.updated = names
        return [1, 2, 3, 4]

    async def gpg_add_key(self, **kwargs):
        return True, "key added"


def make_trixie_mirror(mirror_state):
    build, mirror = make_build_and_mirror(mirror_state)
    build.id = 100
    build.set_building = AsyncMock()
    mirror.external_repo = False
    mirror.basemirror = None
    mirror.project.name = "trixie"
    mirror.name = "13.8"
    mirror.mirror_url = "https://deb.debian.org/debian/"
    mirror.mirror_components = ",".join(COMPONENTS)
    mirror.mirror_architectures = "{amd64,i386,arm64,armhf}"
    mirror.mirror_with_sources = True
    mirror.mirror_with_installer = False
    mirror.mirror_filter = ""
    mirror.mirror_filter_with_deps = False
    return build, mirror


def run_worker(task, aptly, build, mirror, mirrorkey=None, release_date=None, mirrorversion=None, finalize=None):
    """release_date: the Date of the upstream Release (None: not available, no network in the tests)"""
    session = FakeSession(build, mirror)
    orig_query = session.query

    def query(model):
        if model is aptly_mirror.MirrorKey:
            return Query(mirrorkey)
        return orig_query(model)
    session.query = query
    enqueued = AsyncMock()
    with patch.object(aptly_mirror, "Session", session), \
            patch.object(aptly_mirror, "get_aptly_connection", return_value=aptly), \
            patch.object(scheduler_module, "enqueue_aptly", enqueued), \
            patch.object(aptly_mirror, "finalize_mirror", finalize or AsyncMock()), \
            patch.object(aptly_mirror, "fetch_mirror_release_date", AsyncMock(return_value=release_date)), \
            patch.object(aptly_mirror, "auto_rerelease_after_mirror", AsyncMock()), \
            patch.object(aptly_mirror, "get_mirrorversion",
                         MagicMock(return_value=mirrorversion or SimpleNamespace(last_update=None))):
        asyncio.run(task(1).run())
    return enqueued


def build_log(build):
    return "".join(c.args[0] for c in build.log.call_args_list)


def test_update_creates_missing_mirror_first():
    aptly = RecreateAptly(NAMES[1:])
    build, mirror = make_trixie_mirror("error")
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror)
    assert aptly.created == ["trixie-13.8-main"]
    assert aptly.updated == NAMES
    assert mirror.mirror_state == "updating"
    build.set_failed.assert_not_called()
    assert "I: mirror missing on aptly, created again: trixie-13.8-main\n" in build_log(build)


def test_update_with_all_mirrors_creates_nothing():
    aptly = RecreateAptly(NAMES)
    build, mirror = make_trixie_mirror("error")
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror)
    assert aptly.created == []
    assert aptly.updated == NAMES
    assert "created again" not in build_log(build)


def test_update_fails_the_build_if_the_create_fails():
    aptly = RecreateAptly(NAMES[1:], create_error="unable to fetch Release")
    build, mirror = make_trixie_mirror("error")
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror)
    assert aptly.updated == []
    assert mirror.mirror_state == "error"
    build.set_failed.assert_called_once()
    build.logdone.assert_called_once()
    assert "unable to fetch Release" in build_log(build)


def test_update_flat_mirror_has_no_components():
    """A flat mirror (distribution "./", no components) is updated and published without components, not with [""]."""
    name = mirror_aptly_names("", "", "trixie", "13.8", [])[0]
    aptly = RecreateAptly([name])
    build, mirror = make_trixie_mirror("ready")
    mirror.mirror_distribution = "./"
    mirror.mirror_components = ""
    update_mirror = AsyncMock(return_value=None)
    with patch.object(aptly_mirror, "update_mirror", update_mirror):
        run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror)
    assert update_mirror.call_args.args[5] == []
    build.set_failed.assert_not_called()


def test_update_skipped_when_the_release_date_is_unchanged():
    """a ready mirror whose upstream Release has the date of the last update is not updated again"""
    aptly = RecreateAptly(NAMES)
    build, mirror = make_trixie_mirror("ready")
    mirrorversion = SimpleNamespace(last_update=RELEASE_DATE)
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror, release_date=RELEASE_DATE, mirrorversion=mirrorversion)
    assert aptly.updated == []
    assert mirror.mirror_state == "ready"
    build.set_successful.assert_called()
    build.set_failed.assert_not_called()
    build.logdone.assert_called_once()
    assert "already up to date" in build_log(build)


def test_update_runs_when_the_release_date_changed():
    aptly = RecreateAptly(NAMES)
    build, mirror = make_trixie_mirror("ready")
    mirrorversion = SimpleNamespace(last_update=datetime(2026, 11, 1, tzinfo=timezone.utc))
    finalize = AsyncMock()
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror, release_date=RELEASE_DATE, mirrorversion=mirrorversion,
               finalize=finalize)
    assert aptly.updated == NAMES
    assert mirror.mirror_state == "updating"
    # stored by finalize_mirror once the mirror is published
    assert mirrorversion.last_update == datetime(2026, 11, 1, tzinfo=timezone.utc)
    assert finalize.call_args.args[-1] == RELEASE_DATE
    build.set_successful.assert_not_called()
    assert ("I: last update: 2026-11-01T00:00:00+00:00, mirror date (Release file): " + RELEASE_DATE.isoformat()
            + "\n") in build_log(build)


def test_update_of_a_failed_mirror_runs_with_an_unchanged_release_date():
    """a mirror in error whose last update has the same date (e.g. its build environments failed) is updated again"""
    aptly = RecreateAptly(NAMES)
    build, mirror = make_trixie_mirror("error")
    mirrorversion = SimpleNamespace(last_update=RELEASE_DATE)
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror, release_date=RELEASE_DATE, mirrorversion=mirrorversion)
    assert aptly.updated == NAMES
    assert mirror.mirror_state == "updating"


@pytest.mark.parametrize("packages", [0, 3])
def test_update_of_a_published_mirror_after_a_dry_run(packages):
    """a published ready mirror is updated only if the dry run has packages to download, else only last_update"""
    aptly = RecreateAptly(NAMES, published=NAMES, dry_run=(packages, packages * 1024))
    build, mirror = make_trixie_mirror("ready")
    build.buildstate = "building"
    build.set_nothing_done = AsyncMock(side_effect=lambda: setattr(build, "buildstate", "nothing_done"))
    mirrorversion = SimpleNamespace(last_update=datetime(2026, 11, 1, tzinfo=timezone.utc))
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror, release_date=RELEASE_DATE,
               mirrorversion=mirrorversion)
    assert aptly.dry_runs == 1
    assert f"I: dry run: {packages} package(s) to download" in build_log(build)
    if packages:
        assert aptly.updated == NAMES
        assert mirror.mirror_state == "updating"
        build.set_nothing_done.assert_not_called()
    else:
        assert aptly.updated == []
        assert mirror.mirror_state == "ready"
        assert mirrorversion.last_update == RELEASE_DATE
        assert build.buildstate == "nothing_done"
        build.set_successful.assert_not_called()
        build.logdone.assert_called_once()


def test_update_runs_without_a_release_date():
    aptly = RecreateAptly(NAMES)
    build, mirror = make_trixie_mirror("ready")
    mirrorversion = SimpleNamespace(last_update=RELEASE_DATE)
    run_worker(aptly_mirror.UpdateMirrorTask, aptly, build, mirror, release_date=None, mirrorversion=mirrorversion)
    assert aptly.updated == NAMES
    assert mirrorversion.last_update == RELEASE_DATE


class FakeResponse:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def text(self):
        return self._text


class FakeClientSession:
    """aiohttp.ClientSession with one answer; records the requested URLs"""
    urls = []

    def __init__(self, status, text):
        self.status = status
        self.text = text

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def get(self, url, **kwargs):
        self.urls.append(url)
        return FakeResponse(self.status, self.text)


def fetch_date(status, text, url="https://deb.example.com/debian/", dist="trixie"):
    client = FakeClientSession(status, text)
    client.urls = []
    with patch.object(aptly_mirror.aiohttp, "ClientSession", client):
        date = asyncio.run(aptly_mirror.fetch_mirror_release_date(url, dist))
    return date, client.urls


@pytest.mark.parametrize("value", ["Sun, 08 Nov 2026 10:42:55 UTC", "Sun, 08 Nov 2026 10:42:55 GMT",
                                   "Sun, 08 Nov 2026 10:42:55 +0000"])
def test_fetch_release_date(value):
    date, urls = fetch_date(200, "Origin: Debian\nSuite: stable\nDate: " + value + "\nArchitectures: amd64\n")
    assert date == RELEASE_DATE
    assert urls == ["https://deb.example.com/debian/dists/trixie/InRelease"]


@pytest.mark.parametrize("status,text", [(404, "not found"), (200, "Origin: Debian\n"), (200, "Date: yesterday\n")])
def test_fetch_release_date_not_available(status, text):
    assert fetch_date(status, text)[0] is None


@pytest.mark.parametrize("components,expected", [("", []), (None, []), ("main", ["main"]),
                                                 ("main,contrib", ["main", "contrib"])])
def test_mirror_components(components, expected):
    mirror = MagicMock()
    mirror.mirror_components = components
    assert aptly_mirror.mirror_components(mirror) == expected


def test_init_skips_existing_mirrors():
    """A retry of an init that created only some of the components (before: 'already exists', init_error)."""
    aptly = RecreateAptly(NAMES[1:])
    build, mirror = make_trixie_mirror("init_error")
    mirrorkey = MagicMock(keyurl="", keyids="{}", keyserver="")
    enqueued = run_worker(aptly_mirror.InitMirrorTask, aptly, build, mirror, mirrorkey)
    assert aptly.created == ["trixie-13.8-main"]
    assert mirror.mirror_state == "created"
    build.set_failed.assert_not_called()
    # the update continues the mirror build of the init
    enqueued.assert_called_once_with(aptly_mirror.UpdateMirrorTask(1, 100))
    assert "I: mirror exists already on aptly: " + ", ".join(NAMES[1:]) + "\n" in build_log(build)


def test_startup_leaves_a_mirror_in_error_whose_tasks_ended():
    """a published mirror in error (a build environment failed) is not published again"""
    trixie = make_mirror("trixie", "13.8", "error")
    finalize, loop = run_startup([PUBLISHED_TASKS], [(trixie, None)], [])

    finalize.assert_not_called()
    trixie.set_mirror_state.assert_not_called()


def test_startup_continues_a_mirror_in_error_with_a_running_task():
    trixie = make_mirror("trixie", "13.8", "error")
    build = make_mirror_build(100, "build_failed")
    tasks = [dict(t) for t in PUBLISHED_TASKS]
    tasks[-1]["State"] = 1  # the publish still runs
    finalize, loop = run_startup([tasks], [(trixie, build)], [])

    assert finalize.call_args.args[-1] == [21]
    assert trixie.mirror_state == "publishing"


def test_mirror_switch_names():
    """
    Update of a published (rolling) mirror: the new snapshot gets the name that is not published
    """
    from molior.molior.aptly_mirror import mirror_switch_names

    names = ["trixie-13.8-main", "trixie-13.8-contrib"]
    sources = [{"Component": "main", "Name": "trixie-13.8-main"},
               {"Component": "contrib", "Name": "trixie-13.8-contrib"}]
    assert mirror_switch_names(sources, names) == [
        ("main", "trixie-13.8-main", "trixie-13.8-main", "trixie-13.8-main-tmp"),
        ("contrib", "trixie-13.8-contrib", "trixie-13.8-contrib", "trixie-13.8-contrib-tmp"),
    ]
    # an interrupted update left the tmp snapshot published: the new one gets the mirror name
    sources = [{"Component": "main", "Name": "trixie-13.8-main-tmp"}]
    assert mirror_switch_names(sources, names) == [
        ("main", "trixie-13.8-main", "trixie-13.8-main-tmp", "trixie-13.8-main")]
    # flat mirror, published with component main
    assert mirror_switch_names([{"Component": "main", "Name": "bookworm-12.5-flat-1"}], ["bookworm-12.5-flat-1"]) == [
        ("main", "bookworm-12.5-flat-1", "bookworm-12.5-flat-1", "bookworm-12.5-flat-1-tmp")]
    # a snapshot of something else is published
    assert mirror_switch_names([{"Component": "main", "Name": "other"}], names) is None
