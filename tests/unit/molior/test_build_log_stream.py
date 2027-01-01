"""_BuildLogger streams a build log until the log writer has written all of it."""
import asyncio
import importlib.util
import json
import sys
import types
from enum import Enum
from unittest.mock import MagicMock, patch

import pytest


class FakeRouter:
    def get(self, *args, **kwargs):
        return lambda f: f

    websocket = post = put = delete = get


class Subject(Enum):
    websocket = 1
    build = 7
    buildlog = 8


class Event(Enum):
    changed = 2
    connected = 4
    done = 5
    added = 1


class Action(Enum):
    start = 1
    stop = 2


BUILD_ID = 42


class FakeBuild:
    buildstate = "successful"


def fake_session():
    session = MagicMock()
    session.__enter__.return_value.query.return_value.filter.return_value.first.return_value = FakeBuild()
    return session


@pytest.fixture
def ws(tmp_path):
    package = types.ModuleType("molior.fastapi")
    package.__path__ = ["molior/fastapi"]
    database = MagicMock()
    database.Session = fake_session
    queues = types.ModuleType("molior.molior.queues")
    queues.buildlogs = {}
    stubs = {
        "fastapi": MagicMock(APIRouter=FakeRouter, WebSocket=object, WebSocketDisconnect=Exception),
        "fastapi.responses": MagicMock(),
        "starlette": MagicMock(),
        "starlette.requests": MagicMock(),
        "molior.fastapi": package,
        "molior.fastapi.auth": MagicMock(),
        "molior.logger": MagicMock(),
        "molior.model": MagicMock(),
        "molior.model.build": MagicMock(),
        "molior.model.database": database,
        "molior.molior": MagicMock(),
        "molior.molior.notifier": MagicMock(Subject=Subject, Event=Event, Action=Action),
        "molior.molior.queues": queues,
    }
    with patch.dict(sys.modules, stubs):
        spec = importlib.util.spec_from_file_location("molior.fastapi.ws", "molior/fastapi/ws.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules["molior.fastapi.ws"] = module
        spec.loader.exec_module(module)
        module.BUILD_OUT_PATH = tmp_path
        module.queues_stub = queues
        yield module
        sys.modules.pop("molior.fastapi.ws", None)


def test_stream_keeps_going_until_the_log_writer_has_finished(ws, tmp_path):
    """The build has ended, but its log writer still has lines to write."""
    logdir = tmp_path / str(BUILD_ID)
    logdir.mkdir()
    logfile = logdir / "build.log"
    logfile.write_text("first line\n")
    ws.queues_stub.buildlogs[BUILD_ID] = object()  # the writer of this build is still running

    sent = []

    async def send(text):
        sent.append(json.loads(text))

    async def main():
        logger = ws._BuildLogger(send, BUILD_ID)
        task = asyncio.create_task(logger.run())
        # longer than the interval between two checks of the build state (about 10 seconds)
        await asyncio.sleep(12)
        with open(logfile, "a") as f:
            f.write("last line\n")
        await asyncio.sleep(1)
        del ws.queues_stub.buildlogs[BUILD_ID]  # the writer has written everything and ended
        await asyncio.wait_for(task, timeout=15)

    asyncio.run(main())

    data = "".join(m["data"] for m in sent if m.get("event") == Event.added.value)
    assert "first line" in data
    assert "last line" in data
    assert sent[-1]["event"] == Event.done.value
