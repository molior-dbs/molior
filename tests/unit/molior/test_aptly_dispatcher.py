"""The dispatcher of the aptly tasks (molior/molior/aptly_dispatcher.py)."""
import asyncio

from molior.molior.aptly_dispatcher import AptlyTask, AptlyDispatcher


class Recorder:
    """Tasks that wait until the test releases them, and the order in which they start and end."""

    def __init__(self):
        self.events = []
        self.gates = {}

    def task(self, name, resources=(), exclusive=False, background=False):
        self.gates[name] = asyncio.Event()

        async def run():
            self.events.append(("start", name))
            await self.gates[name].wait()
            self.events.append(("end", name))

        return AptlyTask(name, run, resources, exclusive=exclusive, background=background)

    def started(self):
        return [name for event, name in self.events if event == "start"]

    async def release(self, name):
        self.gates[name].set()
        for _ in range(5):
            await asyncio.sleep(0)


async def settle():
    for _ in range(5):
        await asyncio.sleep(0)


def test_tasks_on_different_resources_run_in_parallel_up_to_the_maximum():
    async def run():
        rec = Recorder()
        dispatcher = AptlyDispatcher(max_parallel=2)
        dispatcher.submit(rec.task("publish pv 1", {"pv:1"}))
        dispatcher.submit(rec.task("publish pv 2", {"pv:2"}))
        dispatcher.submit(rec.task("init mirror 5", {"mirror:5"}))
        await settle()
        assert rec.started() == ["publish pv 1", "publish pv 2"]

        await rec.release("publish pv 2")
        assert rec.started() == ["publish pv 1", "publish pv 2", "init mirror 5"]

        await rec.release("publish pv 1")
        await rec.release("init mirror 5")
        await dispatcher.join()

    asyncio.run(run())


def test_tasks_on_the_same_resource_run_in_arrival_order():
    async def run():
        rec = Recorder()
        dispatcher = AptlyDispatcher(max_parallel=4)
        dispatcher.submit(rec.task("publish pv 1", {"pv:1"}))
        dispatcher.submit(rec.task("delete pv 1", {"pv:1"}))
        dispatcher.submit(rec.task("snapshot pv 1 to pv 3", {"pv:1", "pv:3"}))
        dispatcher.submit(rec.task("publish pv 3", {"pv:3"}))
        dispatcher.submit(rec.task("publish pv 2", {"pv:2"}))
        await settle()
        # pv 2 passes the waiting tasks of pv 1; pv 3 waits for the snapshot that arrived before it
        assert rec.started() == ["publish pv 1", "publish pv 2"]

        await rec.release("publish pv 1")
        assert rec.started()[2:] == ["delete pv 1"]
        await rec.release("delete pv 1")
        assert rec.started()[3:] == ["snapshot pv 1 to pv 3"]
        await rec.release("snapshot pv 1 to pv 3")
        assert rec.started()[4:] == ["publish pv 3"]

        await rec.release("publish pv 2")
        await rec.release("publish pv 3")
        await dispatcher.join()

    asyncio.run(run())


def test_exclusive_task_runs_alone():
    async def run():
        rec = Recorder()
        dispatcher = AptlyDispatcher(max_parallel=4)
        dispatcher.submit(rec.task("update mirror 5", {"mirror:5"}, background=True))
        dispatcher.submit(rec.task("publish pv 1", {"pv:1"}))
        dispatcher.submit(rec.task("cleanup", exclusive=True))
        dispatcher.submit(rec.task("publish pv 2", {"pv:2"}))
        await settle()
        # the cleanup waits for the publish, and nothing that arrived after it starts before it;
        # it does not wait for the mirror download
        assert rec.started() == ["update mirror 5", "publish pv 1"]

        await rec.release("publish pv 1")
        assert rec.started()[2:] == ["cleanup"]
        dispatcher.submit(rec.task("init mirror 6", {"mirror:6"}, background=True))
        await settle()
        assert rec.started()[3:] == []

        await rec.release("cleanup")
        assert sorted(rec.started()[3:]) == ["init mirror 6", "publish pv 2"]

        for name in ("update mirror 5", "publish pv 2", "init mirror 6"):
            await rec.release(name)
        await dispatcher.join()

    asyncio.run(run())
