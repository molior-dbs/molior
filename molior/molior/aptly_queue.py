"""
The queue of the aptly worker: one list of messages per projectversion (mirrors are projectversions too).

A worker takes the messages of one projectversion: all publishes waiting one after the other at the head of its list
(at most publish_batch_size), published together in one batch, or the next other message. The projectversions are
served round robin, so a projectversion with many builds does not hold back the others. A projectversion is busy
while a worker works on it, the messages arriving meanwhile wait in its list.
"""

import asyncio

from itertools import count

from sqlalchemy import func

from ..logger import logger
from ..tools import db2array
from ..model.database import Session
from ..model.build import Build
from ..model.project import Project
from ..model.projectversion import ProjectVersion

MAX_PARALLEL_DEFAULT = 4
PUBLISH_BATCH_SIZE_DEFAULT = 50

PUBLISH = ("publish", "src_publish")
FREE = ("abort", "abort_projectversion")  # database only: they run at once, the publish batch checks the states again
ALONE = ("cleanup",)


class AptlyItem:
    """
    One message of the aptly queue.

    keys: the ids of the projectversions (or mirrors) it works on; none: it runs alone (no other message at the same
        time), unless it is free (runs at once, without a key).
    build_id, source, projectversions: a publish of a deb build (source False) or a source build (source True; one
        item per projectversion, projectversions: all projectversions of the source build).
    """

    def __init__(self, name, args, keys=(), build_id=None, source=False, projectversions=()):
        self.name = name
        self.args = args
        self.keys = frozenset(keys)
        self.free = name in FREE
        self.build_id = build_id
        self.source = source
        self.projectversions = list(projectversions)
        self.number = None  # arrival order

    @property
    def publish(self):
        return self.name in PUBLISH

    def __repr__(self):
        return "<AptlyItem %s %s keys %s>" % (self.name, self.args, sorted(self.keys))


class AptlyQueue:
    """
    keys: projectversion id -> list of the items waiting for it, in arrival order. An item of several
        projectversions (a snapshot, the delete of a source build) is in the list of each of them and starts when it is
        first in all of them and none of them is busy (all lists have the same arrival order, they cannot block each
        other).
    busy: the projectversions a worker works on (or a mirror being published after its update).
    alone: the items without a key (cleanup): one starts when no other item runs, no item that arrived after it starts
        before it, nothing starts while it runs.
    free: the items that run at once (abort).
    At most max_parallel units run at the same time.
    """

    def __init__(self, max_parallel=MAX_PARALLEL_DEFAULT, publish_batch_size=PUBLISH_BATCH_SIZE_DEFAULT):
        self.max_parallel = max_parallel
        self.publish_batch_size = publish_batch_size
        self.keys = {}
        self.order = []  # the keys round robin, a key goes to the end when a worker took its items
        self.busy = set()
        self.alone = []
        self.free = []
        self.running = 0
        self.alone_running = False
        self.stopped = False
        self._numbers = count()
        self._event = None

    def configure(self, max_parallel, publish_batch_size):
        self.max_parallel = max_parallel
        self.publish_batch_size = publish_batch_size

    # ------------------------------------------------------------ adding

    def put(self, item):
        item.number = next(self._numbers)
        if item.free:
            self.free.append(item)
        elif not item.keys:
            self.alone.append(item)
        else:
            if item.publish and all(self._waiting(key, item) for key in item.keys):
                return  # queued twice
            for key in item.keys:
                if key not in self.keys:
                    self.keys[key] = []
                    if key not in self.order:
                        self.order.append(key)
                self.keys[key].append(item)
        self._trigger()

    def _waiting(self, key, item):
        """True if a publish of the build of item waits in the list of key."""
        return any(other.publish and other.build_id == item.build_id for other in self.keys.get(key, []))

    def stop(self):
        self.stopped = True
        self._trigger()

    # ------------------------------------------------------------ taking

    def next(self):
        """
        Takes the next items to run, marks their keys busy. Returns (items, keys) or None if nothing can start now.
        A free item is returned alone, it does not count as running.
        """
        if self.stopped:
            return None
        if self.free:
            return [self.free.pop(0)], frozenset()
        if self.alone_running or self.running >= self.max_parallel:
            return None
        first_alone = self.alone[0].number if self.alone else None
        if first_alone is not None and not self.running and not self._waiting_before(first_alone):
            return self._start([self.alone[0]], frozenset())
        for key in list(self.order):
            if key in self.busy or key not in self.keys:
                continue
            items = self._unit(key)
            if not items:
                continue
            if first_alone is not None and items[0].number > first_alone:
                continue  # waits for the cleanup that arrived before it
            self.order.remove(key)
            self.order.append(key)
            return self._start(items, frozenset().union(*[i.keys for i in items]))
        return None

    def _waiting_before(self, number):
        return any(items[0].number < number for items in self.keys.values())

    def _unit(self, key):
        """The items a worker takes from the list of key: the publishes at the head, or the head item."""
        waiting = self.keys[key]
        head = waiting[0]
        if head.publish:
            items = []
            for item in waiting:
                if not item.publish or len(items) >= self.publish_batch_size:
                    break
                items.append(item)
            return items
        if all(k not in self.busy and self.keys.get(k, [None])[0] is head for k in head.keys):
            return [head]
        return None

    def _start(self, items, keys):
        for item in items:
            if item in self.alone:
                self.alone.remove(item)
                self.alone_running = True
            for key in item.keys:
                self.keys[key].remove(item)
                if not self.keys[key]:
                    del self.keys[key]
                    self.order.remove(key)
        self.busy.update(keys)
        self.running += 1
        return items, keys

    def done(self, unit, hold=None):
        """A unit ended. hold: a future, the keys stay busy until it ends (the publish of a mirror)."""
        items, keys = unit
        self.running -= 1
        if not keys:
            self.alone_running = False
        if hold is not None:
            self.hold(keys, hold)
        else:
            self.busy.difference_update(keys)
        self._trigger()

    def hold(self, keys, future):
        """The keys are busy until the future ends (also for the mirrors still publishing at startup)."""
        keys = frozenset(keys)
        self.busy.update(keys)

        def release(_):
            self.busy.difference_update(keys)
            self._trigger()
        future.add_done_callback(release)

    def pending(self):
        return bool(self.keys or self.alone or self.free or self.running or self.busy)

    # ------------------------------------------------------------ running

    def _trigger(self):
        if self._event:
            self._event.set()

    async def run(self, process):
        """
        Runs the items until the queue is stopped. process(items) is a coroutine function, it may return a future:
        the keys stay busy until it ends.
        """
        self._event = asyncio.Event()
        tasks = set()

        async def run_unit(unit):
            items, keys = unit
            hold = None
            try:
                hold = await process(items)
            except Exception as exc:
                logger.error("aptly worker: %s failed", items[0].name)
                logger.exception(exc)
            finally:
                if not items[0].free:
                    self.done(unit, hold if asyncio.isfuture(hold) else None)

        try:
            while not self.stopped:
                self._event.clear()  # a change after this sets it again
                unit = self.next()
                if not unit:
                    await self._event.wait()
                    continue
                task = asyncio.ensure_future(run_unit(unit))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            for task in list(tasks):
                task.cancel()
            for task in list(tasks):
                try:
                    await task
                except BaseException:
                    pass


aptly_queue = AptlyQueue()


# ------------------------------------------------------------ the keys of the messages

def build_projectversions(build):
    """The ids of the projectversions a build (top, source or deb build) is published in, none if build is None."""
    pv_ids = set()
    if not build:
        return pv_ids
    builds = [build]
    while builds:
        build = builds.pop()
        if build.projectversion_id:
            pv_ids.add(build.projectversion_id)
        projectversions = build.projectversions
        if isinstance(projectversions, str):
            projectversions = db2array(projectversions)
        pv_ids.update(int(pv_id) for pv_id in projectversions or [])
        if build.buildtype in ("build", "source"):
            builds.extend(build.children)
    return pv_ids


def source_projectversions(build):
    """The ids of the projectversions a source build is published to (Build.projectversions)."""
    projectversions = build.projectversions
    if isinstance(projectversions, str):
        projectversions = db2array(projectversions)
    return [int(pv_id) for pv_id in projectversions or []]


def projectversion_id(session, project_name, project_version):
    """The id of a projectversion (not a mirror), raises if it does not exist."""
    pv = session.query(ProjectVersion).join(Project).filter(
        func.lower(Project.name) == project_name.lower(),
        func.lower(ProjectVersion.name) == project_version.lower(),
        Project.is_mirror.is_(False)).first()
    if not pv:
        raise Exception("projectversion %s/%s not found" % (project_name, project_version))
    return pv.id


def items_for(msg):
    """
    The queue items of an aptly message ({name: args}). If the keys cannot be found, the message runs alone (the
    handler finds the error).
    """
    name, args = next(iter(msg.items()), (None, None))
    if name is None:
        return []
    try:
        if name in PUBLISH:
            return publish_items(name, args)
        return [AptlyItem(name, args, message_keys(name, args))]
    except Exception as exc:
        logger.warning("aptly queue: projectversions of %s %s not found (%s), it runs alone", name, args, exc)
        return [AptlyItem(name, args)]


def publish_items(name, args):
    """A deb build: one item; a source build: one item per projectversion."""
    build_id = args[0]
    with Session() as session:
        build = session.query(Build).filter(Build.id == build_id).first()
        if not build:
            logger.error("aptly queue: build with id %d not found", build_id)
            return []
        if build.buildtype == "source":
            projectversions = source_projectversions(build)
            if not projectversions:
                return [AptlyItem(name, args, build_id=build_id, source=True)]
            return [AptlyItem(name, args, {pv_id}, build_id, True, projectversions) for pv_id in projectversions]
        if not build.projectversion_id:
            return [AptlyItem(name, args, build_id=build_id)]
        return [AptlyItem(name, args, {build.projectversion_id}, build_id, False, [build.projectversion_id])]


def message_keys(name, args):
    """The projectversions (or mirrors) a message works on; none: it runs alone."""
    if name in ALONE or name in FREE:
        return set()
    if name in ("init_mirror", "update_mirror", "delete_mirror", "delete_repository", "publish_s3", "remove_s3"):
        return {args[0]}
    with Session() as session:
        if name == "delete_build":
            build = session.query(Build).filter(Build.id == args[0]).first()
            return build_projectversions(build)
        if name == "init_repository":
            return {projectversion_id(session, args[2], args[3])}
        if name == "snapshot_repository":
            return {projectversion_id(session, args[2], args[3]), args[6]}
    raise Exception("unknown aptly message")
