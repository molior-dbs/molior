"""
Login through the auth proxy (molior/molior/auth_proxy.py, POST /api/login in molior/fastapi/routers/v1/auth.py): a
user without a password in molior logs in through the auth proxy, molior keeps the user with the name and email from
the proxy, not the password. A user with a password in molior logs in with it.

Runs with a small auth proxy on localhost and an in-memory SQLite database with only the websession and molioruser
tables.
"""
import asyncio
import importlib
import pkgutil
from unittest.mock import patch

import pytest

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
from aiohttp import web  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

import molior.model  # noqa: E402
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.user import User  # noqa: E402
from molior.model.websession import WebSession  # noqa: E402
from molior.fastapi.routers.v1 import auth as login_router  # noqa: E402

PROXY_USERS = {"jdoe": "secret"}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    WebSession.__table__.create(engine)
    User.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    session.add(User(username="local", password="hash", is_admin=False))
    session.commit()
    yield session
    session.close()


async def _proxy(request):
    data = await request.json()
    if PROXY_USERS.get(data.get("username")) != data.get("password"):
        return web.json_response({"error": "invalid credentials"}, status=401)
    return web.json_response({"username": "John.Doe", "firstname": "John", "lastname": "Doe",
                              "email": "jdoe@example.com"})


class Request:
    def __init__(self, body):
        self.body = body

    async def json(self):
        return self.body


class Response:
    def __init__(self):
        self.cookies = {}

    def set_cookie(self, name, value, **kwargs):
        self.cookies[name] = value


def _config(url):
    class Cfg:
        admin = {"admin_password": "admin-pw"}
        auth_proxy = {"url": url, "timeout": 5} if url else {}
    return Cfg()


async def _login(db, url, username, password, local_ok=False):
    """POST /api/login with an auth proxy at url (None: none); local_ok: result of the local password check."""
    with patch("molior.molior.auth_proxy.Configuration", lambda: _config(url)), \
         patch.object(login_router, "Configuration", lambda: _config(url)), \
         patch.object(login_router.Auth, "login", lambda self, u, p: local_ok):
        response = Response()
        await login_router.login(Request({"username": username, "password": password}), response, db)
        return response


def run_with_proxy(test):
    async def main():
        app = web.Application()
        app.router.add_post("/login", _proxy)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            await test(f"http://127.0.0.1:{port}/login")
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_proxy_login_creates_the_user(db):
    async def test(url):
        response = await _login(db, url, "JDoe", "secret")
        assert "molior_session" in response.cookies
        user = db.query(User).filter_by(username="jdoe").one()
        # the name of the request, not of the proxy; no password in molior
        assert (user.firstname, user.lastname, user.email) == ("John", "Doe", "jdoe@example.com")
        assert user.is_external is True and user.is_admin is False and user.password is None
        assert db.query(WebSession).filter_by(username="jdoe").count() == 1
    run_with_proxy(test)


def test_proxy_refuses_a_wrong_password(db):
    async def test(url):
        with pytest.raises(HTTPException) as exc:
            await _login(db, url, "jdoe", "wrong")
        assert exc.value.status_code == 400
        assert db.query(User).filter_by(username="jdoe").count() == 0
    run_with_proxy(test)


def test_local_password_does_not_use_the_proxy(db):
    async def test(url):
        assert "molior_session" in (await _login(db, url, "local", "pw", local_ok=True)).cookies
        with pytest.raises(HTTPException):
            # the proxy knows jdoe/secret, a local user is never sent to it
            await _login(db, url, "local", "secret", local_ok=False)
        assert db.query(User).filter_by(username="local").one().is_external is False
    run_with_proxy(test)


def test_no_proxy_or_proxy_down_fails(db):
    async def test(url):
        with pytest.raises(HTTPException):
            await _login(db, None, "jdoe", "secret")
        with pytest.raises(HTTPException):
            await _login(db, "http://127.0.0.1:1/login", "jdoe", "secret")
        assert db.query(User).filter_by(username="jdoe").count() == 0
    run_with_proxy(test)
