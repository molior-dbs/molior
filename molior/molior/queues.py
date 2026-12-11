import asyncio
import heapq
import itertools

from datetime import datetime
from aiofile import AIOFile, Writer
from pathlib import Path
from concurrent.futures._base import CancelledError

from ..logger import logger
from ..tools import get_local_tz
from ..molior.configuration import Configuration

# worker queues: the tasks of the workers (the task classes with run() are in the worker modules)
task_queue = asyncio.Queue()
notification_queue = asyncio.Queue()
backend_queue = asyncio.Queue()

# build log queues
buildlogs = {}


class BuildQueue:
    """
    The build queue of an architecture, fair between projectversions: one list per projectversion and a round robin of
    the projectversions with waiting builds. A free build slot takes the next projectversion, from it the build with
    the highest priority (same priority: first queued), and moves the projectversion to the end of the round robin.
    A build of another projectversion gets the next free slot, it does not wait behind all builds of a copy.
    The builds without a projectversion (resumed builds, their Job runs already) are taken before all others.
    """

    def __init__(self):
        self.lists = {}  # projectversion -> heap of (-priority, order, task)
        self.order = []  # the projectversions round robin
        self.event = asyncio.Event()

    def put(self, projectversion, task, priority=0):
        if projectversion not in self.lists:
            self.lists[projectversion] = []
            if projectversion is not None:
                self.order.append(projectversion)
        heapq.heappush(self.lists[projectversion], (-priority, next(buildtask_order), task))
        self.event.set()

    def get_nowait(self):
        """The next task, or None if no build waits."""
        if self.lists.get(None):
            return self._pop(None)
        if not self.order:
            return None
        projectversion = self.order.pop(0)
        task = self._pop(projectversion)
        if projectversion in self.lists:
            self.order.append(projectversion)
        return task

    def _pop(self, projectversion):
        heap = self.lists[projectversion]
        task = heapq.heappop(heap)[2]
        if not heap:
            del self.lists[projectversion]
        return task

    async def get(self):
        while True:
            task = self.get_nowait()
            if task is not None:
                return task
            self.event.clear()
            await self.event.wait()


# buildtask queues: one per architecture (consumers: the build slots of the backend)
buildtask_order = itertools.count()
buildtasks = {"amd64": BuildQueue(), "arm64": BuildQueue()}


async def enqueue(queue, item):
    return await queue.put(item)


async def dequeue(queue):
    ret = None
    try:
        ret = await queue.get()
        queue.task_done()
    except (RuntimeError, CancelledError):
        pass
    return ret


async def enqueue_task(task):
    await task_queue.put(task)


async def dequeue_task():
    return await dequeue(task_queue)


async def enqueue_aptly(task):
    """Adds an aptly task (aptly_queue.AptlyTask) to the lists of the projectversions it works on."""
    from .aptly_queue import aptly_queue  # the models import this module
    aptly_queue.put(task)


async def enqueue_notification(msg):
    await notification_queue.put(msg)


async def dequeue_notification():
    return await dequeue(notification_queue)


async def enqueue_backend(msg):
    await backend_queue.put(msg)


async def dequeue_backend():
    return await dequeue(backend_queue)


def get_log_file_path(build_id):
    buildout_path = Path(Configuration().working_dir) / "buildout"
    dir_path = buildout_path / str(build_id)
    if not dir_path.is_dir():
        try:
            dir_path.mkdir(parents=True)
        except Exception as exc:
            logger.exception(exc)
            return None
    full_path = dir_path / "build.log"
    return str(full_path)


async def buildlog_writer(build_id):
    filename = get_log_file_path(build_id)
    if not filename:
        logger.error("buildlog_writer: cannot get path for build %s", str(build_id))
        del buildlogs[build_id]
        return
    try:
        async with AIOFile(filename, 'a') as afp:
            writer = Writer(afp)
            while True:
                msg = await dequeue(buildlogs[build_id])
                if msg is None:
                    from .scheduler import scheduler  # the scheduler imports this module
                    await scheduler.build_logging_done(build_id)
                    continue
                elif msg is False:
                    break
                await writer(msg)
                await afp.fsync()
    except Exception as exc:
        logger.exception(exc)

    del buildlogs[build_id]


async def enqueue_buildlog(build_id, msg):
    if build_id not in buildlogs:
        buildlogs[build_id] = asyncio.Queue()
        asyncio.ensure_future(buildlog_writer(build_id))
    await buildlogs[build_id].put(msg)


def enqueue_buildlog_nowait(loop, build_id, msg):
    if build_id not in buildlogs:
        buildlogs[build_id] = asyncio.Queue()
        asyncio.run_coroutine_threadsafe(buildlog_writer(build_id), loop)
    buildlogs[build_id].put_nowait(msg)


async def buildlogdone(build_id):
    await enqueue_buildlog(build_id, False)


async def buildlog(build_id, msg):
    await enqueue_buildlog(build_id, msg)


def format_logtitle(title, no_footer_newline=False, no_header_newline=True, error=False):
    now = get_local_tz().localize(datetime.now(), is_dst=None)
    date = datetime.strftime(now, "%a, %d %b %Y %H:%M:%S %z")

    header_newline = "\n"
    if no_header_newline:
        header_newline = ""

    footer_newline = "\n"
    if no_footer_newline:
        footer_newline = ""

    color = 36
    if error:
        color = 31

    BORDER = 80 * "+"

    return "{}\x1b[{}m\x1b[1m{}\x1b[0m\n".format(header_newline, color, BORDER) + \
           "\x1b[{}m\x1b[1m| molior: {:36} {} |\x1b[0m\n".format(color, title, date) + \
           "\x1b[{}m\x1b[1m{}\x1b[0m\n{}".format(color, BORDER, footer_newline)


async def buildlogtitle(build_id, title, no_footer_newline=False, no_header_newline=True, error=False):
    await buildlog(build_id, format_logtitle(title, no_footer_newline, no_header_newline, error))


def buildlog_header(build_id, title, lines=()):
    """
    Starts a new build log with the given title and lines below it (an existing log is replaced). Written directly,
    not by the build log queue: called when a build is created or a retry starts a new log, before anything else is
    logged.
    """
    filename = get_log_file_path(build_id)
    if not filename:
        logger.error("buildlog_header: cannot get path for build %s", str(build_id))
        return
    with open(filename, "w") as f:
        f.write(format_logtitle(title))
        for line in lines:
            f.write(line + "\n")


async def enqueue_buildtask(arch, task, priority=0):
    """
    priority: higher is taken first within the projectversion of the task (the scheduler uses the number of builds
    waiting for the build). The projectversions take turns (BuildQueue); a task without "project" and
    "projectversion" (a resumed build) is taken first.
    """
    if arch not in buildtasks:
        return
    projectversion = None
    if task.get("project") and task.get("projectversion"):
        projectversion = f"{task['project']}/{task['projectversion']}"
    buildtasks[arch].put(projectversion, task, priority)


async def dequeue_buildtask(arch):
    try:
        return await buildtasks[arch].get()
    except (RuntimeError, CancelledError):
        return None
