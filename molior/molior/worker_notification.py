from dataclasses import dataclass

from ..logger import logger

from .queues import dequeue_notification


@dataclass
class NotifyTask:
    """A notification for the web clients."""

    subject: str
    event: str
    data: dict

    async def run(self, broadcast):
        await broadcast({"subject": self.subject, "event": self.event, "data": self.data})


class NotificationWorker:
    """
    Notification task

    """

    async def run(self, broadcast):
        """
        Run the worker task.

        broadcast: async callable(dict) that fans the notification out to
                   all connected clients (SSE subscribers, etc.).
        """

        while True:
            try:
                task = await dequeue_notification()
                if task is None:
                    break
                await task.run(broadcast)

            except Exception as exc:
                logger.exception(exc)

        logger.info("notification task terminated")
