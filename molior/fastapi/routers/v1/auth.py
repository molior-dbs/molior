"""
/api/login, /api/logout, /api/userinfo
"""

import os

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from typing import Optional
from ...auth import CurrentUser, get_current_user, create_session, delete_sessions, SESSION_MAX_AGE
from ...db import get_db
from ...ws import close_user_connections
from ....auth.auth import Auth
from ....model.user import User
from ....molior.auth_proxy import auth_proxy_url, proxy_login, save_proxy_user
from ....molior.configuration import Configuration

# Set MOLIOR_DEV=1 in development to allow the cookie over plain HTTP.
_SECURE_COOKIE = not os.environ.get("MOLIOR_DEV")

router = APIRouter(tags=["auth"])


@router.post("/api/login")
async def login(request: Request, response: Response, db: Session = Depends(get_db)):
    # Accept JSON regardless of Content-Type header, matching cirrina behaviour
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    username = (data.get("username") or "").lower().strip()
    password = data.get("password") or ""

    if not username or not password:
        raise HTTPException(status_code=400, detail="Login failed")

    # admin: the password in the configuration, never the auth proxy
    if username == "admin":
        cfg = Configuration()
        admin_pass = cfg.admin.get("admin_password") or cfg.admin.get("pass")
        if not admin_pass or password != admin_pass:
            raise HTTPException(status_code=400, detail="Login failed")
    else:
        # a user with a password in molior logs in with it; a user without one (or not known yet) through the auth
        # proxy, if there is one
        user = db.query(User).filter(User.username == username).first()
        if user and user.password:
            if not Auth().login(username, password):
                raise HTTPException(status_code=400, detail="Login failed")
        elif auth_proxy_url():
            info = await proxy_login(username, password)
            if info is None:
                raise HTTPException(status_code=400, detail="Login failed")
            save_proxy_user(db, username, info)
        else:
            raise HTTPException(status_code=400, detail="Login failed")

    cookie = create_session(db, username)
    response.set_cookie(
        "molior_session", cookie,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
        secure=_SECURE_COOKIE,
    )
    return ""


@router.get("/api/logout")
@router.post("/api/logout")
def logout(response: Response, current_user: Optional[CurrentUser] = Depends(get_current_user),
           db: Session = Depends(get_db)):
    """Ends all login sessions of the user (all browsers) and closes their live update connections."""
    if current_user and current_user.auth_token is None:
        delete_sessions(db, current_user.username)
        close_user_connections(current_user.username)
    response.delete_cookie("molior_session")
    return ""


@router.get("/api/userinfo")
def get_userinfo(
    current_user: Optional[CurrentUser] = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    # Returns null when unauthenticated so the login page avoids a noisy 401.
    if not current_user:
        return None
    if current_user.username == "admin":
        return {"username": "admin", "user_id": -1, "is_admin": True}
    user = db.query(User).filter_by(username=current_user.username).first()
    if user:
        return {"username": user.username, "user_id": user.id, "is_admin": user.is_admin}
    return {"username": current_user.username, "user_id": -1, "is_admin": False}
