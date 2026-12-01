"""
Start of a mirror init or update from the API (molior/molior/mirror_update.py): an update of a ready (rolling)
mirror gets a new mirror build, a new or failed mirror continues its latest mirror build (a new one if it has
none).
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from molior.molior import mirror_update


class FakeBuild:
    # columns used in the query for the build to reuse (FakeQuery ignores the filter)
    id = projectversion_id = buildtype = MagicMock()
    buildstate = MagicMock()

    def __init__(self, **kwargs):
        self.id = None
        self.__dict__.update(kwargs)
        self.states = []

    def log_state(self, state):
        self.states.append(state)

    async def build_added(self):
        pass

    async def build_changed(self):
        pass


class FakeQuery:
    """db.query(Build).filter(...).order_by(...).first(): the latest reusable mirror build, or None"""

    def __init__(self, result):
        self.result = result

    def filter(self, *args):
        return self

    def order_by(self, *args):
        return self

    def first(self):
        return self.result


def start(mirror_state, build=None, reusable=None, working_dir="/nonexistent", **kwargs):
    mirror = SimpleNamespace(id=7, name="1", mirror_state=mirror_state, project=SimpleNamespace(name="docker"))
    db = MagicMock()
    db.query.return_value = FakeQuery(reusable)

    def commit():
        for call in db.add.call_args_list:
            call.args[0].id = 200
    db.commit.side_effect = commit
    enqueue_aptly = AsyncMock()
    configuration = MagicMock(return_value=SimpleNamespace(working_dir=working_dir))
    with patch.object(mirror_update, "Build", FakeBuild), \
            patch.object(mirror_update, "enqueue_aptly", enqueue_aptly), \
            patch.object(mirror_update, "Configuration", configuration):
        build_id = asyncio.run(mirror_update.start_mirror_update(db, mirror, build, **kwargs))
    return build_id, db, enqueue_aptly


def test_update_of_a_ready_mirror_creates_a_build():
    build_id, db, enqueue_aptly = start("ready")
    assert build_id == 200
    db.query.assert_not_called()
    new = db.add.call_args.args[0]
    assert (new.buildtype, new.sourcename, new.version, new.projectversion_id, new.buildstate) == (
        "mirror", "Update Mirror docker/1", "1", 7, "new")
    assert new.states == ["created"]
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 200]})


@pytest.mark.parametrize("state,task", [("error", "update_mirror"), ("init_error", "init_mirror"),
                                        ("new", "init_mirror")])
def test_failed_mirror_reuses_its_build(state, task):
    old = FakeBuild(id=100, startstamp="start", endstamp="end")
    build_id, db, enqueue_aptly = start(state, reusable=old)
    assert build_id == 100
    db.add.assert_not_called()
    assert (old.startstamp, old.endstamp, old.states) == (None, None, ["resumed"])
    enqueue_aptly.assert_called_once_with({task: [7, 100]})


def test_failed_mirror_without_a_build_gets_one():
    build_id, db, enqueue_aptly = start("error")
    assert build_id == 200
    db.add.assert_called_once()
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 200]})


def test_reuse_removes_the_old_build_log(tmp_path):
    log = tmp_path / "buildout" / "100" / "build.log"
    log.parent.mkdir(parents=True)
    log.write_text("old log")
    start("error", reusable=FakeBuild(id=100), working_dir=str(tmp_path))
    assert not log.exists()


def test_given_build():
    build = FakeBuild(id=100)
    build_id, db, enqueue_aptly = start("error", build)
    assert build_id == 100
    db.query.assert_not_called()
    db.add.assert_not_called()
    assert build.states == ["resumed"]
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 100]})


def test_edit_inits_only_after_init_error():
    """the mirror edit (PUT /api2/mirror) updates a new mirror, 1.4 behaviour"""
    _, _, enqueue_aptly = start("new", reusable=FakeBuild(id=100), init_states=("init_error",))
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 100]})
