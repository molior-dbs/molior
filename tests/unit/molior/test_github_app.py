"""
GitHub App (molior/molior/github_app.py) and its use by the git commands (molior/ops/git.py).

Runs with a small GitHub API on localhost and a key pair made for the test.
"""
import asyncio
import base64
import logging
import os
import stat
import subprocess
import time

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import jwt
import pytest

from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from molior.molior import github_app
from molior.ops import git

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PEM = KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                        serialization.NoEncryption()).decode()
CLIENT_ID = "Iv23testclient"
TOKEN = "ghs_not-a-real-token"
APP = {"id": 7, "slug": "molior-test", "name": "Molior Test", "html_url": "https://github.com/apps/molior-test",
       "client_id": CLIENT_ID, "pem": PEM}


@pytest.fixture(autouse=True)
def config(tmp_path):
    class Cfg:
        working_dir = str(tmp_path)
        server = {"url": "http://molior.example.com/"}

    github_app._registrations.clear()
    with patch.object(github_app, "Configuration", Cfg):
        yield Cfg


class FakeGithub:
    """The App is installed on acme/private. Every request of the App needs a valid JWT."""

    def __init__(self):
        self.requests = []
        self.token_request = None
        self.token_status = 201

    def _authenticate(self, request):
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        assert scheme == "Bearer"
        jwt.decode(token, KEY.public_key(), algorithms=["RS256"], issuer=CLIENT_ID)

    async def installation(self, request):
        self.requests.append(request.path)
        self._authenticate(request)
        if request.match_info["owner"] == "broken":
            return web.json_response({"message": "Server Error"}, status=500)
        if (request.match_info["owner"], request.match_info["repo"]) != ("acme", "private"):
            return web.json_response({"message": "Not Found"}, status=404)
        return web.json_response({"id": 42})

    async def access_token(self, request):
        self.requests.append(request.path)
        self._authenticate(request)
        self.token_request = await request.json()
        return web.json_response({"token": TOKEN, "expires_at": "2026-01-01T00:00:00Z"}, status=self.token_status)

    async def conversion(self, request):
        self.requests.append(request.path)
        if request.match_info["code"] != "good-code":
            return web.json_response({"message": "Not Found"}, status=404)
        return web.json_response({**APP, "client_secret": "unused", "webhook_secret": None}, status=201)


def run_with_github(test):
    async def main():
        github = FakeGithub()
        app = web.Application()
        app.router.add_get("/repos/{owner}/{repo}/installation", github.installation)
        app.router.add_post("/app/installations/42/access_tokens", github.access_token)
        app.router.add_post("/app-manifests/{code}/conversions", github.conversion)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            with patch.object(github_app, "API_URL", f"http://127.0.0.1:{port}"):
                await test(github)
        finally:
            await runner.cleanup()
    asyncio.run(main())


# ---------------------------------------------------------------------------
# The stored App
# ---------------------------------------------------------------------------

def test_no_app():
    assert github_app.load_app() is None
    github_app.delete_app()  # nothing to delete: no error


def test_app_is_stored_for_molior_only():
    github_app.save_app({**APP, "client_secret": "unused"})
    assert github_app.load_app() == APP
    assert stat.S_IMODE(os.stat(github_app.app_path()).st_mode) == 0o600
    github_app.delete_app()
    assert github_app.load_app() is None


DAMAGED = ['{"id": 7, ', "[]", '{"id": 7}']


@pytest.mark.parametrize("content", DAMAGED)
def test_damaged_app_file(content):
    github_app.app_path().write_text(content)
    with pytest.raises(github_app.GithubAppError, match="github-app.json"):
        github_app.load_app()


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

def _state(registration):
    return parse_qs(urlparse(registration["url"]).query)["state"][0]


def test_registration_manifest():
    registration = github_app.start_registration()
    assert registration["url"].startswith("https://github.com/settings/apps/new?state=")
    assert registration["manifest"] == {
        "url": "http://molior.example.com",
        "redirect_url": "http://molior.example.com/integrations",
        "setup_url": "http://molior.example.com/repos",
        "public": False,
        "default_permissions": {"contents": "read"},
    }


def test_registration_for_an_organization():
    registration = github_app.start_registration("acme")
    assert registration["url"].startswith("https://github.com/organizations/acme/settings/apps/new?state=")
    for name in ("acme/../evil", "acme?x=1", "-acme", "a" * 40):
        with pytest.raises(github_app.GithubAppError):
            github_app.start_registration(name)


def test_registration_stores_the_app():
    async def test(github):
        state = _state(github_app.start_registration())
        await github_app.finish_registration("good-code", state)
        assert github_app.load_app() == APP
        with pytest.raises(github_app.GithubAppError):  # only one App
            github_app.start_registration()
    run_with_github(test)


def test_registration_needs_a_valid_state():
    async def test(github):
        with pytest.raises(github_app.GithubAppError):
            await github_app.finish_registration("good-code", "made-up")

        state = _state(github_app.start_registration())
        with patch.object(github_app.time, "monotonic", lambda: time.time() * 2):
            with pytest.raises(github_app.GithubAppError):  # expired
                await github_app.finish_registration("good-code", state)
        assert github.requests == []

        state = _state(github_app.start_registration())
        with pytest.raises(github_app.GithubAppError):  # refused by GitHub
            await github_app.finish_registration("bad-code", state)
        with pytest.raises(github_app.GithubAppError):  # valid once
            await github_app.finish_registration("good-code", state)
        assert github_app.load_app() is None
    run_with_github(test)


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def test_api():
    # fastapi is in the molior image (molior:dev), not in molior-base:dev
    pytest.importorskip("fastapi")
    from molior.fastapi.auth import authenticated, require_admin
    from molior.fastapi.routers.v2 import integration

    for route in integration.router.routes:
        # every user sees where to install the App, only administrators change it
        expected = authenticated if route.methods == {"GET"} else require_admin
        assert [dependency.call for dependency in route.dependant.dependencies] == [expected], route.path

    assert integration._app_info(None) == {"configured": False}
    assert integration._app_info(APP) == {
        "configured": True,
        "name": "Molior Test",
        "url": "https://github.com/apps/molior-test",
        "install_url": "https://github.com/apps/molior-test/installations/new",
    }


def test_api_removes_a_damaged_app():
    pytest.importorskip("fastapi")
    from molior.fastapi.routers.v2 import integration

    github_app.app_path().write_text("damaged")
    info = integration.get_github_app(None)
    assert info["configured"] is False and "github-app.json" in info["error"]
    integration.delete_github_app(None)
    assert integration.get_github_app(None) == {"configured": False}


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------

def test_app_jwt():
    token = github_app.app_jwt(CLIENT_ID, PEM)
    claims = jwt.decode(token, KEY.public_key(), algorithms=["RS256"], issuer=CLIENT_ID)
    now = time.time()
    assert claims["iat"] <= now - 30, "the clock of molior may be ahead of GitHub's"
    assert now < claims["exp"] <= now + 600, "GitHub accepts at most 10 minutes"
    assert claims["exp"] - claims["iat"] <= 600


@pytest.mark.parametrize("url", ["https://github.com/acme/private.git", "https://github.com/acme/private"])
def test_installation_token(url, caplog):
    caplog.set_level(logging.DEBUG)

    async def test(github):
        github_app.save_app(APP)
        assert await github_app.installation_token(url) == TOKEN
        assert github.token_request == {"repositories": ["private"], "permissions": {"contents": "read"}}
    run_with_github(test)
    assert TOKEN not in caplog.text


def test_no_token_without_app_or_installation():
    async def test(github):
        assert await github_app.installation_token("https://github.com/acme/private.git") is None
        assert github.requests == []
        github_app.save_app(APP)
        assert await github_app.installation_token("https://github.com/acme/other.git") is None
    run_with_github(test)


@pytest.mark.parametrize("url", [
    "http://github.com/acme/private.git",
    "git@github.com:acme/private.git",
    "ssh://git@github.com/acme/private.git",
    "https://user:password@github.com/acme/private.git",
    "https://example.com/acme/private.git",
    "https://github.com.example.com/acme/private.git",
    "https://example.com/github.com/acme/private.git",
    "https://github.com:8443/acme/private.git",
    "https://github.com/private.git",
    "",
])
def test_no_token_for_other_urls(url):
    async def test(github):
        github_app.save_app(APP)
        assert await github_app.installation_token(url) is None
        assert github.requests == []
    run_with_github(test)


def test_github_errors():
    async def test(github):
        github_app.save_app(APP)
        with pytest.raises(github_app.GithubAppError):
            await github_app.installation_token("https://github.com/broken/repo.git")
        github.token_status = 403
        with pytest.raises(github_app.GithubAppError):
            await github_app.installation_token("https://github.com/acme/private.git")
    run_with_github(test)


def test_github_is_reached_through_the_proxy_of_the_environment(tmp_path):
    (tmp_path / "netrc").write_text("default login someone password else\n")

    async def test(github):
        github_app.save_app(APP)
        proxy = {"http_proxy": github_app.API_URL, "no_proxy": "", "NETRC": str(tmp_path / "netrc")}
        with patch.dict(os.environ, proxy), patch.object(github_app, "API_URL", "http://api.github.invalid"):
            # the fake GitHub is the proxy here. It checks the JWT: the login of .netrc must not replace it
            assert await github_app.installation_token("https://github.com/acme/private.git") == TOKEN
            with patch.dict(os.environ, {"http_proxy": proxy["http_proxy"].removeprefix("http://")}):  # host:port
                assert await github_app.installation_token("https://github.com/acme/private.git") == TOKEN
            with patch.dict(os.environ, {"no_proxy": "api.github.invalid"}), pytest.raises(github_app.GithubAppError):
                await github_app.installation_token("https://github.com/acme/private.git")
    run_with_github(test)


# ---------------------------------------------------------------------------
# The git commands
# ---------------------------------------------------------------------------

def _git_env(token, url="https://github.com/acme/private.git"):
    """git_env with this token (or an exception), and what it wrote to the build log."""
    log = []

    async def installation_token(_):
        if isinstance(token, Exception):
            raise token
        return token

    async def buildlog(_, line):
        log.append(line)

    with patch.object(github_app, "installation_token", installation_token), patch.object(git, "buildlog", buildlog):
        return asyncio.run(git.git_env(url, 1)), "".join(log)


def _git(repo, env, *args):
    return subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, text=True).stdout.strip()


def test_git_without_token_runs_as_before():
    env, log = _git_env(None)
    assert env == {**os.environ, "GIT_SSL_NO_VERIFY": ""}
    assert log == ""


def test_git_gets_the_token_for_github_only(tmp_path):
    env, log = _git_env(TOKEN)
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    header = _git(tmp_path / "repo", env, "config", "--get-urlmatch", "http.extraHeader", "https://github.com/acme/private.git")
    assert base64.b64decode(header.rpartition(" ")[2]).decode() == f"x-access-token:{TOKEN}"
    for url in ("https://example.com/acme/private.git", "http://github.com/acme/private.git"):
        assert _git(tmp_path / "repo", env, "config", "--get-urlmatch", "http.extraHeader", url) == ""
    assert log == "I: GitHub App: using an access token for acme/private\n"


def test_build_log_says_that_the_app_has_no_access():
    github_app.save_app(APP)
    env, log = _git_env(None)
    assert env == {**os.environ, "GIT_SSL_NO_VERIFY": ""}
    assert log == "I: GitHub App: trying without an access token, the App has no access to acme/private\n"
    for url in ("git@github.com:acme/private.git", "https://example.com/acme/private.git"):  # not a matter of the App
        assert _git_env(None, url) == (env, "")


def test_git_checks_the_certificate_when_it_sends_the_token(tmp_path):
    with patch.dict(os.environ, {"GIT_SSL_NO_VERIFY": "1"}):
        env, _ = _git_env(TOKEN)
    assert "GIT_SSL_NO_VERIFY" not in env  # git only looks if it is set, not at its value
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "config", "http.sslverify", "false"], cwd=repo, check=True)  # as in the clones of molior
    assert _git(repo, env, "config", "--get-urlmatch", "http.sslVerify", "https://github.com/acme/private.git") == "true"


def test_checkout_logs_the_url_of_the_clone_without_its_login(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://user:secret@example.com/acme/private.git"], cwd=tmp_path,
                   check=True)
    log = []

    async def buildlog(_, line):
        log.append(line)

    async def run_git(*args, **kwargs):  # the fetch: no network
        return False

    with patch.object(git, "buildlog", buildlog), patch.object(git, "run_git", run_git):
        assert asyncio.run(git.GitCheckout(tmp_path, "v1.0.0", 1)) is False
    assert log == ["I: git checkout v1.0.0 from https://example.com/acme/private.git\n"]


def test_git_runs_without_token_after_an_error_of_github():
    env, log = _git_env(github_app.GithubAppError("GitHub: HTTP 500"))
    assert env == {**os.environ, "GIT_SSL_NO_VERIFY": ""}
    assert log == "W: GitHub App: trying without an access token for acme/private (GitHub: HTTP 500)\n"


@pytest.mark.parametrize("content", DAMAGED)
def test_a_damaged_app_file_does_not_stop_git(content):
    github_app.app_path().write_text(content)
    log = []

    async def buildlog(_, line):
        log.append(line)

    with patch.object(git, "buildlog", buildlog):
        for url in ("git@github.com:acme/private.git", "https://example.com/acme/private.git"):
            assert asyncio.run(git.git_env(url, 1)) == {**os.environ, "GIT_SSL_NO_VERIFY": ""}
        assert log == []
        assert asyncio.run(git.git_env("https://github.com/acme/public.git", 1)) is not None
    assert len(log) == 1 and log[0].startswith("W: GitHub App: ") and "github-app.json" in log[0]


def test_git_keeps_the_settings_of_the_environment(tmp_path):
    with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.proxy",
                                 "GIT_CONFIG_VALUE_0": "http://proxy.example.com"}):
        env, _ = _git_env(TOKEN)
    url = "https://github.com/acme/private.git"
    subprocess.run(["git", "init", "-q", str(tmp_path / "repo")], check=True)
    for setting, expected in (("http.proxy", "http://proxy.example.com"), ("http.sslVerify", "true")):
        assert _git(tmp_path / "repo", env, "config", "--get-urlmatch", setting, url) == expected
    assert _git(tmp_path / "repo", env, "config", "--get-urlmatch", "http.extraHeader", url).startswith("Authorization: ")


def _git_commands(operation):
    """Runs operation with a token and without real git. Returns {command: it has the token in its environment}."""
    commands = {}
    output = {"git config --get remote.origin.url": "https://github.com/acme/private.git",
              "git symbolic-ref refs/remotes/origin/HEAD": "refs/remotes/origin/main"}

    class FakeLaunchy:
        def __init__(self, cmd, outh, errh, cwd=None, env=None):
            commands[cmd] = any(key.startswith("GIT_CONFIG_KEY_") for key in env or {})
            self.cmd, self.outh = cmd, outh

        async def launch(self):
            pass

        async def wait(self):
            if self.cmd in output:
                await self.outh(output[self.cmd])
            return 0

    async def installation_token(_):
        return TOKEN

    async def buildlog(*_):
        pass

    with patch.object(github_app, "installation_token", installation_token), patch.object(git, "buildlog", buildlog), \
            patch.object(git, "Launchy", FakeLaunchy):
        asyncio.run(operation())
    return commands


def test_clone_uses_the_token(tmp_path):
    repo = SimpleNamespace(url="https://github.com/acme/private.git", path=tmp_path, src_path=tmp_path / "src",
                           set_busy=MagicMock(), set_ready=MagicMock(), set_error=MagicMock())
    session = MagicMock()
    session.return_value.__enter__.return_value.query.return_value.filter.return_value.first.return_value = repo
    with patch.object(git, "Session", session):
        commands = _git_commands(lambda: git.GitClone(1, 1))
    assert [token for cmd, token in commands.items() if cmd.startswith("git clone ")] == [True]
    assert not any(TOKEN in cmd for cmd in commands)
    repo.set_ready.assert_called_once()


def test_checkout_uses_the_token(tmp_path):
    commands = _git_commands(lambda: git.GitCheckout(tmp_path, "v1.0.0", 1))
    # also the checkouts: they download git lfs files
    for start in ("git fetch ", "git checkout --force v1.0.0", "git submodule update ", "git lfs pull"):
        assert [token for cmd, token in commands.items() if cmd.startswith(start)] == [True], start


def test_latest_tag_uses_the_token(tmp_path):
    commands = _git_commands(lambda: git.get_latest_tag(tmp_path, 1))
    for cmd in ("git reset --hard", "git fetch -p", "git checkout origin/main",
                "git fetch --tags --prune --prune-tags --force"):
        assert commands[cmd], cmd


def test_remote_url(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    assert asyncio.run(git.remote_url(tmp_path)) == ""
    url = "https://github.com/acme/private.git"
    subprocess.run(["git", "remote", "add", "origin", url], cwd=tmp_path, check=True)
    assert asyncio.run(git.remote_url(tmp_path)) == url
