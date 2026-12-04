"""
FastAPI application factory.

Replaces cirrina/aiohttp as the HTTP layer.  Owns the full server lifecycle:
workers, backend init, and cron scheduling (previously in MoliorServer).

Only /api2/ routes are active.  /api/ v1 and WebSockets will be added in
later iterations.
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from starlette.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from launchy import Launchy

from ..auth.auth import Auth
from ..cron import WEEKDAYS, parse_time, run_weekly
from ..logger import logger
from ..model.database import Session
from ..model.metadata import MetaData
from ..molior.backend import Backend
from ..molior.queues import enqueue_aptly
from ..molior.worker import Worker
from ..molior.worker_aptly import AptlyWorker
from ..molior.mirror_watchdog import run_mirror_watchdog
from ..molior.worker_backend import BackendWorker
from ..molior.worker_notification import NotificationWorker
from ..version import MOLIOR_VERSION


class WebSocketAcceptedFilter(logging.Filter):
    """Drops the INFO line of uvicorn for every accepted WebSocket ('... "WebSocket /api/websocket" [accepted]')."""

    def filter(self, record):
        return not (record.levelno == logging.INFO and record.getMessage().endswith("[accepted]"))


def quiet_websocket_logs():
    """
    uvicorn logs every accepted WebSocket at INFO on "uvicorn.error" (not the access log), the websockets library
    logs "connection open" and "connection closed". Errors stay visible; molior logs refused logins itself ("ws: ...").
    """
    uvicorn_error = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, WebSocketAcceptedFilter) for f in uvicorn_error.filters):
        uvicorn_error.addFilter(WebSocketAcceptedFilter())
    logging.getLogger("websockets").setLevel(logging.WARNING)


class DebootstrapFiles(StaticFiles):
    """StaticFiles that answers 404 instead of an error while the directory does not exist (no base mirror yet)."""

    async def check_config(self) -> None:
        if not os.path.isdir(self.directory):
            raise HTTPException(status_code=404)
        await super().check_config()


@asynccontextmanager
async def lifespan(app: FastAPI):
    from .auth import assert_secret_configured
    assert_secret_configured()
    logger.info("starting molior v%s (fastapi)", MOLIOR_VERSION)

    backend = Backend().init()
    if not backend:
        raise RuntimeError("Backend init failed")
    if not Auth().init():
        raise RuntimeError("Auth init failed")

    # Launchy.attach_loop() calls asyncio.SafeChildWatcher() which needs a
    # running loop.  We're inside the lifespan coroutine so the loop is live.
    Launchy.attach_loop(asyncio.get_running_loop())

    task_worker = asyncio.ensure_future(Worker().run())
    task_aptly = asyncio.ensure_future(AptlyWorker().run())
    task_backend = asyncio.ensure_future(BackendWorker().run())
    from .ws import broadcast
    task_notification = asyncio.ensure_future(NotificationWorker().run(broadcast))
    # updates the mirrors that are updated automatically
    task_watchdog = asyncio.ensure_future(run_mirror_watchdog())

    task_cron = None
    with Session() as session:
        cleanup_active = session.query(MetaData).filter_by(name="cleanup_active").first()
        cleanup_weekdays = session.query(MetaData).filter_by(name="cleanup_weekdays").first()
        cleanup_time = session.query(MetaData).filter_by(name="cleanup_time").first()

        if cleanup_active and cleanup_weekdays and cleanup_time:
            if cleanup_active.value.lower() == "true":
                weekdays = set()
                for weekday in cleanup_weekdays.value.split(","):
                    if weekday.strip() in WEEKDAYS:
                        weekdays.add(WEEKDAYS[weekday.strip()])
                    else:
                        logger.error("cleanup job: unknown weekday '%s'", weekday)
                try:
                    at = parse_time(cleanup_time.value)
                except ValueError as exc:
                    logger.error("cleanup job: %s", exc)
                    weekdays = set()
                if weekdays:
                    logger.info("cleanup job: every %s at %s", cleanup_weekdays.value, cleanup_time.value)
                    task_cron = asyncio.ensure_future(run_weekly(
                        weekdays, at, lambda: asyncio.ensure_future(enqueue_aptly({"cleanup": []}))))
            else:
                logger.info("cleanup job disabled")
        else:
            logger.error("cleanup job metadata not set")

    yield  # ---- application is running ----

    logger.info("shutting down molior")
    for task in [task_worker, task_aptly, task_backend, task_notification, task_watchdog]:
        task.cancel()
    if task_cron:
        task_cron.cancel()

    for task in [task_worker, task_aptly, task_backend, task_notification, task_watchdog]:
        with suppress(asyncio.CancelledError):
            await task
    if task_cron:
        with suppress(asyncio.CancelledError):
            await task_cron

    try:
        await backend.stop()
    except asyncio.CancelledError:
        pass

    try:
        await Launchy.stop()
    except asyncio.CancelledError:
        pass

    logger.info("molior shutdown complete")


def create_app() -> FastAPI:
    quiet_websocket_logs()
    app = FastAPI(
        title="Molior REST API",
        description="Molior Debian build system REST API.",
        version=MOLIOR_VERSION,
        lifespan=lifespan,
        docs_url="/api2/docs",
        redoc_url="/api2/redoc",
        openapi_url="/api2/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    from .routers.api_v1 import router as v1_router
    from .routers.api_v2 import router as v2_router
    from .ws import router as ws_router
    app.include_router(v1_router)
    app.include_router(v2_router)
    app.include_router(ws_router)

    mount_static_files(app)

    return app


def mount_static_files(app: FastAPI) -> None:
    """Files and the web UI, after the API routes (the SPA catch-all would answer them)."""
    # Root file systems of the base mirrors (mirror hook 02-create-debootstrap), downloaded by molior-deploy, which
    # runs debootstrap itself when the file is missing (404). Mounted before the SPA catch-all, which answers every
    # other path with index.html.
    app.mount("/debootstrap",
              DebootstrapFiles(directory=os.environ.get("MOLIOR_DEBOOTSTRAP_DIR", "/var/lib/molior/debootstrap"),
                               check_dir=False),
              name="debootstrap")

    # Serve the React SPA from /usr/lib/molior/web (installed by the Debian package).
    # Strategy:
    #   - /assets/* → StaticFiles (webpack bundle: main.<hash>.js, main.<hash>.css, fonts, images)
    #   - / and everything else → index.html so react-router handles client-side routing
    # The API routes (registered by create_app before this) always win because FastAPI matches them first.
    web_dir = os.environ.get("MOLIOR_WEB_DIR", "/usr/lib/molior/web")
    if os.path.isdir(web_dir):
        assets_dir = os.path.join(web_dir, "assets")
        if os.path.isdir(assets_dir):
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")
        index_path = os.path.join(web_dir, "index.html")

        # Pre-render index.html once: replace `./` with an absolute base path so
        # assets resolve correctly at any URL depth (e.g. /project/foo/1.0/repos).
        base_path = os.environ.get("MOLIOR_BASE_PATH", "/").rstrip("/") or "/"
        if base_path != "/":
            base_path += "/"
        _index_html = ""
        if os.path.isfile(index_path):
            with open(index_path, encoding="utf-8") as fh:
                _index_html = fh.read().replace('href="./"', f'href="{base_path}"', 1)

        @app.get("/", include_in_schema=False)
        @app.get("/{full_path:path}", include_in_schema=False)
        async def serve_spa(full_path: str = ""):
            if _index_html:
                return HTMLResponse(_index_html)
            raise HTTPException(status_code=404)
    else:
        logger.warning("web UI directory not found: %s (web UI will not be served)", web_dir)
