"""
GitHub App: molior clones and fetches private GitHub repositories as an App, instead of a GitHub user with an SSH key.

One App per molior instance. An administrator creates it in the web UI (Admin, Integrations): molior sends the browser
to GitHub with a manifest (name, permissions, URLs), GitHub creates the App and sends the browser back with a code,
molior exchanges the code for the App's private key. The App is then installed on the repositories molior should build.

For each clone or fetch of an https://github.com/ URL molior asks GitHub for an access token: for this repository only,
read-only, valid for one hour. Git gets it through its environment. It is never part of the URL, the command or
.git/config, because URLs and commands are written to the build log.

Without an App, for a repository the App is not installed on, or if GitHub gives no token because of an error, git runs as
before.

The private key is stored in the working directory (/var/lib/molior/github-app.json, mode 0600), next to the SSH and GPG
keys of molior. The API never returns it.
"""
import base64
import json
import os
import re
import secrets
import time

from pathlib import Path
from urllib.parse import quote, urlparse
from urllib.request import getproxies, proxy_bypass

import aiohttp
import jwt

from ..giturl import parse_git_url
from ..logger import logger
from .configuration import Configuration

GITHUB_URL = "https://github.com"
API_URL = "https://api.github.com"
API_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2026-03-10"}
API_TIMEOUT = 30

APP_FILE = "github-app.json"
# what molior keeps of GitHub's answer; the client and webhook secrets are not used and not stored
APP_FIELDS = ("id", "slug", "name", "html_url", "client_id", "pem")

# GitHub gives an hour to finish the registration
REGISTRATION_MAX_AGE = 3600
ORGANIZATION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}$")

# state -> time (monotonic) at which it expires. In memory: a restart of molior only means starting the registration again.
_registrations = {}


class GithubAppError(Exception):
    """GitHub refused a request or the App is not usable. The message is shown to the user: no secrets."""


def _proxy(url):
    """
    The proxy for url from the environment (HTTPS_PROXY, NO_PROXY), as git uses it, or None.

    Not trust_env of aiohttp: that also reads ~/.netrc, and a login found there would replace the one of the App.
    """
    parsed = urlparse(url)
    proxy = None if proxy_bypass(parsed.hostname) else getproxies().get(parsed.scheme)
    # git accepts host:port as well, aiohttp needs a URL
    return f"http://{proxy}" if proxy and "://" not in proxy else proxy


async def _request(method, path, headers=None, body=None):
    """Calls the GitHub API. Returns the HTTP status and the JSON object of the answer ({} if there is none)."""
    timeout = aiohttp.ClientTimeout(total=API_TIMEOUT)
    try:
        async with aiohttp.ClientSession(timeout=timeout, headers={**API_HEADERS, **(headers or {})}) as session:
            async with session.request(method, API_URL + path, json=body, proxy=_proxy(API_URL)) as r:
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    data = None
                return r.status, data if isinstance(data, dict) else {}
    except (aiohttp.ClientError, TimeoutError) as exc:
        # not the exception itself: its text can contain the URL, and the one of the registration has the code in it
        raise GithubAppError(f"GitHub is not reachable ({type(exc).__name__})") from None


# ---------------------------------------------------------------------------
# The stored App
# ---------------------------------------------------------------------------

def app_path():
    return Path(Configuration().working_dir or "/var/lib/molior") / APP_FILE


def load_app():
    """The App (a dict with APP_FIELDS), None if there is none. Raises GithubAppError if its file is damaged."""
    try:
        app = json.loads(app_path().read_text())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise GithubAppError(f"{APP_FILE} is not readable ({type(exc).__name__})") from None
    if not isinstance(app, dict) or not all(app.get(field) for field in APP_FIELDS):
        raise GithubAppError(f"{APP_FILE} is incomplete")
    return app


def save_app(app):
    """Stores the App, readable by molior only: the file is created with its final mode, then moved into place."""
    path = app_path()
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({field: app[field] for field in APP_FIELDS}, f)
    os.replace(tmp, path)


def delete_app():
    """Forgets the App and its private key. The App itself stays on GitHub until it is deleted there."""
    app_path().unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Registration (GitHub App manifest flow)
# ---------------------------------------------------------------------------

def start_registration(organization=None):
    """
    Returns the URL and the manifest that the browser posts to GitHub. organization: owner of the new App, None: the
    GitHub user who is logged in.
    """
    if load_app():
        raise GithubAppError("There is already a GitHub App")
    if organization and not ORGANIZATION.match(organization):
        raise GithubAppError("Invalid organization name")
    server_url = (Configuration().server.get("url") or "").rstrip("/")
    if not server_url:
        raise GithubAppError("server.url is not set in molior.yml")

    now = time.monotonic()
    for state in [state for state, expires in _registrations.items() if expires <= now]:
        del _registrations[state]
    state = secrets.token_urlsafe(32)
    _registrations[state] = now + REGISTRATION_MAX_AGE

    owner = f"/organizations/{organization}" if organization else ""
    return {
        "url": f"{GITHUB_URL}{owner}/settings/apps/new?state={state}",
        # no name: it has to be unique on GitHub, the user chooses it there. No webhook: GitHub does not have to
        # reach molior. Not public: only the owner of the App can install it.
        "manifest": {
            "url": server_url,
            "redirect_url": f"{server_url}/integrations",
            "setup_url": f"{server_url}/repos",  # after an installation, also by users who are not administrators
            "public": False,
            "default_permissions": {"contents": "read"},
        },
    }


async def finish_registration(code, state):
    """Exchanges the code GitHub sent for the App and stores it. A state is valid once."""
    expires = _registrations.pop(state, None)
    if expires is None or expires <= time.monotonic():
        raise GithubAppError("Unknown or expired registration, please start again")
    if load_app():
        raise GithubAppError("There is already a GitHub App")

    status, app = await _request("POST", f"/app-manifests/{quote(code, safe='')}/conversions")
    if status != 201:
        raise GithubAppError(f"GitHub refused the registration (HTTP {status})")
    if not all(app.get(field) for field in APP_FIELDS):
        raise GithubAppError("Unexpected answer from GitHub")
    save_app(app)
    logger.info("github app: '%s' registered", app["slug"])
    return app


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------

def app_jwt(client_id, private_key):
    """
    The token molior identifies itself with as the App: a JWT signed with the private key (PEM).

    GitHub accepts at most 10 minutes. Issued a minute ago, as the clock of molior may be ahead of GitHub's.
    """
    now = int(time.time())
    return jwt.encode({"iss": client_id, "iat": now - 60, "exp": now + 540}, private_key, algorithm="RS256")


def github_repository(url):
    """
    (owner, name) of a plain https://github.com/ URL, else None: http, SSH, other hosts or ports, and URLs with their
    own user or password.
    """
    try:
        parsed = urlparse(url)
        repository = parse_git_url(url)
    except ValueError:  # GitUrlError is one
        return None
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        return None
    if not repository.owner or "/" in repository.owner:
        return None
    return repository.owner, repository.name


async def installation_token(url):
    """
    An access token for the repository at url: this repository only, contents read-only.

    None if there is no App, if url is not a plain https://github.com/ URL, or if the App is not installed on the
    repository. Raises GithubAppError for every other answer of GitHub.
    """
    repository = github_repository(url)
    if not repository:
        return None
    app = load_app()
    if not app:
        return None
    owner, name = repository
    headers = {"Authorization": f"Bearer {app_jwt(app['client_id'], app['pem'])}"}

    status, installation = await _request("GET", f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/installation",
                                          headers=headers)
    if status == 404:
        return None
    if status != 200:
        raise GithubAppError(f"GitHub refused the installation of {owner}/{name} (HTTP {status})")

    status, access = await _request("POST", f"/app/installations/{int(installation['id'])}/access_tokens", headers=headers,
                                    body={"repositories": [name], "permissions": {"contents": "read"}})
    if status == 422:  # GitHub finds a renamed repository by its old name, but gives no token for it
        raise GithubAppError(f"GitHub does not know {owner}/{name} in the installation, was it renamed? (HTTP 422)")
    if status != 201:
        raise GithubAppError(f"GitHub refused the access token for {owner}/{name} (HTTP {status})")
    return access["token"]


async def git_config(url):
    """
    Environment variables that give git the access token for url, {} if there is none.

    They have the effect of `git -c`: they win over .git/config and are not stored. For GitHub the certificate is always
    checked, also in clones that have http.sslVerify=false: git prefers the setting with the more specific URL.

    They are numbered after the settings that the environment of molior already has.
    """
    token = await installation_token(url)
    if not token:
        return {}
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    count = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    return {
        "GIT_CONFIG_COUNT": str(count + 2),
        f"GIT_CONFIG_KEY_{count}": f"http.{GITHUB_URL}/.extraHeader",
        f"GIT_CONFIG_VALUE_{count}": f"Authorization: Basic {credentials}",
        f"GIT_CONFIG_KEY_{count + 1}": f"http.{GITHUB_URL}/.sslVerify",
        f"GIT_CONFIG_VALUE_{count + 1}": "true",
    }
