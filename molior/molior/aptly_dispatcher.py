"""
Runs the aptly tasks: in parallel where they do not work on the same thing, in arrival order where they do.
"""

import asyncio

from ..logger import logger

MAX_PARALLEL_DEFAULT = 4


class AptlyTask:
    """
    One job of the aptly worker.

    resources: the things the task works on, e.g. {"pv:12"} (a projectversion with its aptly repositories and publish
        point) or {"mirror:5"}. The tasks on the same resource run one after the other, in arrival order.
    exclusive: the task runs alone, no other task runs at the same time.
    background: the task does not take a parallel slot, and an exclusive task does not wait for it (it waits for an
        aptly task, e.g. a mirror download, that can take hours). It keeps its resources until it ends.
    run: the coroutine function doing the work, called without arguments.
    """

    def __init__(self, name, run, resources=(), exclusive=False, background=False):
        self.name = name
        self.run = run
        self.resources = frozenset(resources)
        self.exclusive = exclusive
        self.background = background

    def __repr__(self):
        flags = " exclusive" if self.exclusive else " background" if self.background else ""
        return "<AptlyTask %s %s%s>" % (self.name, ",".join(sorted(self.resources)), flags)


class AptlyDispatcher:
    """
    Starts the waiting tasks when they may run:
    1. no exclusive task is running;
    2. none of its resources is used by a running task;
    3. none of its resources is used by a task that arrived earlier and is still waiting;
    4. an exclusive task starts only when no task is running (background tasks aside) and none arrived before it,
       and no task that arrived after it starts before it;
    5. fewer than max_parallel tasks run (background tasks are not counted).
    """

    def __init__(self, max_parallel=MAX_PARALLEL_DEFAULT):
        self.max_parallel = max_parallel
        self.waiting = []      # in arrival order
        self.running = {}      # task -> asyncio task
        self._idle = asyncio.Event()
        self._idle.set()

    def submit(self, task):
        self.waiting.append(task)
        self._idle.clear()
        self._start_ready()

    def _start_ready(self):
        if any(task.exclusive for task in self.running):
            return
        slots = self.max_parallel - len([task for task in self.running if not task.background])
        used = set()
        for task in self.running:
            used |= task.resources
        for task in list(self.waiting):
            if task.exclusive:
                if not any(not t.background for t in self.running) and task is self.waiting[0] \
                        and not task.resources & used:
                    self._start(task)
                break  # nothing that arrived after an exclusive task starts before it
            ready = not task.resources & used and (task.background or slots > 0)
            used |= task.resources  # later tasks on the same resources wait for this one
            if ready:
                self._start(task)
                if not task.background:
                    slots -= 1

    def _start(self, task):
        self.waiting.remove(task)
        self.running[task] = asyncio.ensure_future(self._run(task))

    async def _run(self, task):
        try:
            await task.run()
        except Exception as exc:
            logger.error("aptly task %s failed", task.name)
            logger.exception(exc)
        finally:
            self.running.pop(task, None)
            self._start_ready()
            if not self.waiting and not self.running:
                self._idle.set()

    async def join(self):
        """Waits until no task is waiting or running."""
        await self._idle.wait()

    async def stop(self):
        """Cancels the running tasks, drops the waiting ones."""
        self.waiting.clear()
        running = list(self.running.values())
        for future in running:
            future.cancel()
        for future in running:
            try:
                await future
            except BaseException:
                pass
