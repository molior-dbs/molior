"""
Start of a mirror init or update (molior/molior/mirror_update.py): the mirror update, the mirror edit and the mirror
watchdog get a new mirror build, a retry continues the retried mirror build.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from molior.molior import mirror_update
from molior.molior import scheduler as scheduler_module
from molior.molior.aptly_mirror import InitMirrorTask, UpdateMirrorTask


class FakeBuild:
    def __init__(self, **kwargs):
        self.id = None
        self.__dict__.update(kwargs)
        self.states = []
        self.log_reset = False

    def log_state(self, state):
        self.states.append(state)

    async def reset_log(self):
        self.log_reset = True

    async def build_added(self):
        pass

    async def build_changed(self):
        pass


def start(mirror_state, build=None, **kwargs):
    mirror = SimpleNamespace(id=7, name="1", mirror_state=mirror_state, project=SimpleNamespace(name="docker"))
    db = MagicMock()

    def commit():
        for call in db.add.call_args_list:
            call.args[0].id = 200
    db.commit.side_effect = commit
    enqueue_aptly = AsyncMock()
    with patch.object(mirror_update, "Build", FakeBuild), \
            patch.object(scheduler_module, "enqueue_aptly", enqueue_aptly):
        build_id = asyncio.run(mirror_update.start_mirror_update(db, mirror, build, **kwargs))
    return build_id, db, enqueue_aptly


def test_update_of_a_ready_mirror_creates_a_build():
    build_id, db, enqueue_aptly = start("ready")
    assert build_id == 200
    new = db.add.call_args.args[0]
    assert (new.buildtype, new.title, new.sourcename, new.version, new.projectversion_id, new.buildstate) == (
        "mirror", "Update Mirror", "Update Mirror docker/1", "1", 7, "new")
    assert new.states == ["created"]
    enqueue_aptly.assert_called_once_with(UpdateMirrorTask(7, 200))


@pytest.mark.parametrize("state,task,title", [("error", UpdateMirrorTask, "Update Mirror"),
                                              ("init_error", InitMirrorTask, "Create Mirror"),
                                              ("new", InitMirrorTask, "Create Mirror")])
def test_failed_mirror_gets_a_new_build(state, task, title):
    build_id, db, enqueue_aptly = start(state)
    assert build_id == 200
    db.add.assert_called_once()
    assert db.add.call_args.args[0].title == title
    enqueue_aptly.assert_called_once_with(task(7, 200))


def test_retry_continues_the_given_build():
    """the retried build keeps its title (the header of the new log), its log is replaced (Build.reset_log)"""
    build = FakeBuild(id=100, startstamp="start", endstamp="end", title="Copy Mirror")
    build_id, db, enqueue_aptly = start("error", build)
    assert build_id == 100
    db.add.assert_not_called()
    assert (build.startstamp, build.endstamp, build.states, build.log_reset) == (None, None, ["resumed"], True)
    assert build.title == "Copy Mirror"
    enqueue_aptly.assert_called_once_with(UpdateMirrorTask(7, 100))


def test_edit_inits_only_after_init_error():
    """the mirror edit (PUT /api2/mirror) updates a new mirror, 1.4 behaviour"""
    _, _, enqueue_aptly = start("new", init_states=("init_error",))
    enqueue_aptly.assert_called_once_with(UpdateMirrorTask(7, 200))
