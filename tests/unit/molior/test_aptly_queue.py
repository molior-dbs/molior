"""The queue of the aptly worker (molior/molior/aptly_queue.py): one list of tasks per projectversion."""
import asyncio

from dataclasses import dataclass

import pytest

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
from molior.molior.aptly_queue import AptlyTask, AptlyQueue  # noqa: E402


@dataclass
class Task(AptlyTask):
    """A task with the given keys (no database)."""

    name: str
    task_keys: tuple = ()
    free: bool = False

    def find_keys(self):
        return set(self.task_keys)


@dataclass
class Publish(AptlyTask):
    build_id: int
    pv: int

    publish = True

    def find_keys(self):
        return {self.pv}


def publish(build_id, pv):
    return Publish(build_id, pv)


def task(name, *keys):
    return Task(name, keys)


def names(unit):
    items, _ = unit
    return [item.name if not item.publish else item.build_id for item in items]


def test_publishes_at_the_head_of_a_projectversion_are_one_batch():
    queue = AptlyQueue(max_parallel=4, publish_batch_size=3)
    for build_id in (1, 2, 3, 4):
        queue.put(publish(build_id, 10))
    queue.put(task("delete_build", 10))
    queue.put(publish(5, 10))
    first = queue.next()
    assert names(first) == [1, 2, 3]  # at most publish_batch_size
    assert queue.next() is None       # the projectversion is busy
    queue.done(first)
    second = queue.next()
    assert names(second) == [4]       # the delete ends the batch
    queue.done(second)
    third = queue.next()
    assert names(third) == ["delete_build"]
    queue.done(third)
    assert names(queue.next()) == [5]


def test_projectversions_are_served_round_robin_and_in_parallel():
    queue = AptlyQueue(max_parallel=2)
    queue.put(publish(1, 10))
    queue.put(publish(2, 20))
    queue.put(publish(3, 30))
    a, b = queue.next(), queue.next()
    assert (names(a), names(b)) == ([1], [2])
    assert queue.next() is None  # max_parallel
    queue.put(publish(4, 10))
    queue.done(a)
    assert names(queue.next()) == [3]  # pv 30 waited longer than the next batch of pv 10
    queue.done(b)
    assert names(queue.next()) == [4]


def test_message_of_several_projectversions_waits_for_all_of_them():
    queue = AptlyQueue(max_parallel=4)
    queue.put(publish(1, 10))
    queue.put(task("snapshot_repository", 10, 30))
    queue.put(publish(2, 30))
    queue.put(publish(3, 20))
    first = queue.next()
    assert names(first) == [1]
    # the snapshot waits for pv 10, the publish to pv 30 waits for the snapshot, pv 20 is free
    assert names(queue.next()) == [3]
    assert queue.next() is None
    queue.done(first)
    snapshot = queue.next()
    assert names(snapshot) == ["snapshot_repository"]
    assert queue.next() is None
    queue.done(snapshot)
    assert names(queue.next()) == [2]


def test_cleanup_runs_alone_after_the_running_units():
    queue = AptlyQueue(max_parallel=4)
    queue.put(publish(1, 10))
    running = queue.next()
    queue.put(task("cleanup"))
    queue.put(publish(2, 20))   # arrived after the cleanup
    assert queue.next() is None  # waits for the running publish
    queue.done(running)
    cleanup = queue.next()
    assert names(cleanup) == ["cleanup"]
    assert queue.next() is None  # nothing runs with it
    queue.done(cleanup)
    assert names(queue.next()) == [2]


def test_abort_runs_at_once():
    queue = AptlyQueue(max_parallel=1)
    queue.put(publish(1, 10))
    queue.next()
    queue.put(Task("abort", free=True))
    assert names(queue.next()) == ["abort"]


def test_build_queued_twice_is_published_once():
    queue = AptlyQueue()
    queue.put(publish(1, 10))
    queue.put(publish(1, 10))
    assert names(queue.next()) == [1]


def test_mirror_stays_busy_until_it_is_published():
    async def run():
        queue = AptlyQueue()
        queue.put(task("update_mirror", 7))
        update = queue.next()
        published = asyncio.get_running_loop().create_future()
        queue.done(update, hold=published)
        queue.put(task("delete_mirror", 7))
        assert queue.next() is None
        published.set_result(None)
        await asyncio.sleep(0)
        assert names(queue.next()) == ["delete_mirror"]

    asyncio.run(run())


def test_run_publishes_the_waiting_builds_together():
    async def run():
        queue = AptlyQueue()
        batches = []
        gate = asyncio.Event()

        async def process(items):
            batches.append([item.build_id for item in items])
            await gate.wait()

        for build_id in (1, 2):
            queue.put(publish(build_id, 10))
        queue.put(publish(3, 20))
        runner = asyncio.ensure_future(queue.run(process))
        for _ in range(5):
            await asyncio.sleep(0)
        queue.put(publish(4, 10))  # the batch of pv 10 runs: next batch
        gate.set()
        for _ in range(20):
            await asyncio.sleep(0)
        queue.stop()
        await asyncio.wait_for(runner, 5)
        assert batches == [[1, 2], [3], [4]]
        assert not queue.pending()

    asyncio.run(run())
