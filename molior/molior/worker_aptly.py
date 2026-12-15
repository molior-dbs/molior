"""
The aptly worker: continues the mirrors at startup, then runs the tasks of the aptly queue.
"""
import asyncio

from ..logger import logger
from .aptly_cleanup import retention_cleanup
from .aptly_mirror import startup_mirror
from .rerelease import auto_rerelease_startup
from .aptly_queue import aptly_queue, executor, MAX_PARALLEL_DEFAULT, PUBLISH_BATCH_SIZE_DEFAULT
from .publisher import Publisher
from .configuration import Configuration


class AptlyWorker:
    """
    Aptly worker: continues the mirrors at startup, then runs the tasks of the aptly queue (aptly_queue.AptlyQueue).
    """

    async def process(self, items):
        """
        Runs items of the aptly queue: a publish batch or one task. Returns the finalize_mirror task of a mirror
        update, the mirror stays busy until it ends.
        """
        if items[0].publish:
            await self.publisher.run_items(items)
            return None
        ret = await items[0].run()
        return ret if asyncio.isfuture(ret) else None

    async def run(self):
        """
        Runs the tasks of the aptly queue (aptly_queue.AptlyQueue): molior.yml max_parallel_aptly_tasks units in
        parallel, at most publish_batch_size builds in one publish batch.
        """
        config = Configuration()
        max_parallel = config.max_parallel_aptly_tasks
        if type(max_parallel) is not int or max_parallel <= 0:
            max_parallel = MAX_PARALLEL_DEFAULT
        batch_size = config.publish_batch_size
        if type(batch_size) is not int or batch_size <= 0:
            batch_size = PUBLISH_BATCH_SIZE_DEFAULT
        logger.info("aptly worker: at most %d tasks in parallel, %d builds per publish batch", max_parallel, batch_size)
        aptly_queue.configure(max_parallel, batch_size)
        self.publisher = Publisher(retention_cleanup, executor)

        finalizing = {}
        try:
            finalizing = await startup_mirror()
        except Exception as exc:
            logger.exception(exc)
        for mirror_id, future in finalizing.items():
            aptly_queue.hold({mirror_id}, future)
        # the projectversions of the continued mirrors are busy, the end of their update re-releases them
        await auto_rerelease_startup()

        try:
            await aptly_queue.run(self.process)
        finally:
            logger.info("aptly task terminated")
