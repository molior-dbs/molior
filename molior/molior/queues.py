import asyncio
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

# buildtask queues: one per architecture, the build slots (consumers of the backend) take the build with the highest
# priority first, builds of the same priority in the order they were queued
buildtasks = {"amd64": asyncio.PriorityQueue(), "arm64": asyncio.PriorityQueue()}
buildtask_order = itertools.count()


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


def buildlog_header(build_id, title):
    """
    Starts a new build log with the given title (an existing log is replaced). Written directly, not by the
    build log queue: called when a build is created or a retry starts a new log, before anything else is logged.
    """
    filename = get_log_file_path(build_id)
    if not filename:
        logger.error("buildlog_header: cannot get path for build %s", str(build_id))
        return
    with open(filename, "w") as f:
        f.write(format_logtitle(title))


async def enqueue_buildtask(arch, task, priority=0):
    """priority: higher is taken first (the scheduler uses the number of builds waiting for the build)"""
    if arch not in buildtasks:
        return
    await enqueue(buildtasks[arch], (-priority, next(buildtask_order), task))


async def dequeue_buildtask(arch):
    item = await dequeue(buildtasks[arch])
    if item is None:
        return None
    return item[2]
