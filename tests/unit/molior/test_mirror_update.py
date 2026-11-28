"""
Start of a mirror init or update from the API (molior/molior/mirror_update.py): an update of a ready (rolling)
mirror gets a new mirror build, a new or failed mirror continues its mirror build.
"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from molior.molior import mirror_update


class FakeBuild:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.id = None

    def log_state(self, state):
        pass

    async def build_added(self):
        pass


def start(mirror_state, build=None, **kwargs):
    mirror = SimpleNamespace(id=7, name="1", mirror_state=mirror_state, project=SimpleNamespace(name="docker"))
    db = MagicMock()

    def commit():
        for call in db.add.call_args_list:
            call.args[0].id = 200
    db.commit.side_effect = commit
    enqueue_aptly = AsyncMock()
    with patch.object(mirror_update, "Build", FakeBuild), patch.object(mirror_update, "enqueue_aptly", enqueue_aptly):
        build_id = asyncio.run(mirror_update.start_mirror_update(db, mirror, build, **kwargs))
    return build_id, db, enqueue_aptly


def test_update_of_a_ready_mirror_creates_a_build():
    build_id, db, enqueue_aptly = start("ready")
    assert build_id == 200
    new = db.add.call_args.args[0]
    assert (new.buildtype, new.sourcename, new.version, new.projectversion_id, new.buildstate) == (
        "mirror", "docker", "1", 7, "new")
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 200]})


@pytest.mark.parametrize("state,task", [("error", "update_mirror"), ("init_error", "init_mirror"),
                                        ("new", "init_mirror")])
def test_failed_mirror_continues_its_build(state, task):
    build_id, db, enqueue_aptly = start(state)
    assert build_id is None
    db.add.assert_not_called()
    enqueue_aptly.assert_called_once_with({task: [7]})


def test_given_build():
    build_id, db, enqueue_aptly = start("error", SimpleNamespace(id=100))
    assert build_id == 100
    db.add.assert_not_called()
    enqueue_aptly.assert_called_once_with({"update_mirror": [7, 100]})


def test_edit_inits_only_after_init_error():
    """the mirror edit (PUT /api2/mirror) updates a new mirror, 1.4 behaviour"""
    _, _, enqueue_aptly = start("new", init_states=("init_error",))
    enqueue_aptly.assert_called_once_with({"update_mirror": [7]})
