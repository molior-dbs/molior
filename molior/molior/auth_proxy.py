"""
Login through an auth proxy: an HTTP service outside of molior that checks the user and password (e.g. against
LDAP). molior keeps the users (name, email, roles), not their passwords.

molior.yml:

    auth_proxy:
        url: 'http://localhost:8080/login'     # no url: no auth proxy
        timeout: 10                            # seconds, default 10

In Kubernetes the auth proxy runs as the sidecar of the molior pod (chart molior.authProxy.sidecar, the URL on
localhost), or outside of the pod (molior.authProxy.url).

Request:  POST <url>, JSON {"username": "...", "password": "..."}
Response: 200 and JSON {"firstname": "...", "lastname": "...", "email": "..."} (all optional): login ok
          401 or 403: wrong user or password
          anything else: the auth proxy failed, the login fails
"""

import aiohttp

from ..logger import logger
from ..model.user import User
from .configuration import Configuration

TIMEOUT_DEFAULT = 10


def auth_proxy_url():
    """The URL of the auth proxy, None if there is none."""
    cfg = Configuration().auth_proxy
    return cfg.get("url") if isinstance(cfg, dict) and cfg.get("url") else None


async def proxy_login(username, password):
    """The user info from the auth proxy ({} if it returned none), None if the login failed."""
    url = auth_proxy_url()
    if not url:
        return None
    cfg = Configuration().auth_proxy
    timeout = aiohttp.ClientTimeout(total=cfg.get("timeout") or TIMEOUT_DEFAULT)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, json={"username": username, "password": password}) as r:
                if r.status in (401, 403):
                    logger.info("auth proxy: login of user '%s' refused", username)
                    return None
                if r.status != 200:
                    logger.error("auth proxy: login of user '%s': HTTP %d", username, r.status)
                    return None
                try:
                    data = await r.json(content_type=None)
                except ValueError:
                    data = None
                return data if isinstance(data, dict) else {}
    except Exception as exc:
        logger.error("auth proxy: login of user '%s': %s", username, exc)
        return None


def _text(value):
    return value.strip() if isinstance(value, str) and value.strip() else None


def save_proxy_user(db, username, info):
    """Creates or updates the user of an auth proxy login: name and email from the proxy, no password."""
    user = db.query(User).filter(User.username == username).first()
    if not user:
        user = User(username=username, is_admin=False)
        db.add(user)
        logger.info("auth proxy: new user '%s'", username)
    user.is_external = True
    for field in ("firstname", "lastname", "email"):
        value = _text(info.get(field))
        if value:
            setattr(user, field, value)
    db.commit()
    return user
