"""
/api/users, /api/user/{id}
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...auth import CurrentUser, authenticated, require_admin, delete_sessions
from ...db import get_db
from ...responses import PaginationParams
from ...ws import close_user_connections
from ....auth.auth import Auth
from ....model.project import Project
from ....model.user import User
from ....model.userrole import UserRole
from ....tools import escape_for_like

router = APIRouter(tags=["users"])


@router.get("/api/users")
def get_users(
    name: Optional[str] = Query(default=""),
    email: Optional[str] = Query(default=""),
    fullname: Optional[str] = Query(default="", description="Part of the first and last name"),
    admin: Optional[str] = Query(default="false"),
    pagination: PaginationParams = Depends(),
    _: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    query = db.query(User)
    if admin.lower() == "true":
        query = query.filter(User.is_admin.is_(True))
    if name:
        query = query.filter(User.username.ilike(f"%{name}%"))
    if email:
        query = query.filter(User.email.ilike(f"%{email}%"))
    if fullname:
        # "<firstname> <lastname>", so that a part of both matches too (e.g. "ann sm")
        full = func.concat(func.coalesce(User.firstname, ""), " ", func.coalesce(User.lastname, ""))
        query = query.filter(full.ilike(f"%{escape_for_like(fullname.strip())}%", escape="\\"))
    query = query.order_by(User.username)
    total = query.count()
    users = pagination.apply(query).all()
    return {
        "total_result_count": total,
        "results": [{"id": u.id, "username": u.username, "email": u.email, "is_admin": u.is_admin,
                     "firstname": u.firstname, "lastname": u.lastname, "is_external": u.is_external} for u in users],
    }


class CreateUserBody(BaseModel):
    name: str
    email: str
    password: str
    is_admin: Optional[bool] = False
    firstname: Optional[str] = None
    lastname: Optional[str] = None


def _name(value: Optional[str], field: str) -> Optional[str]:
    """A first or last name: trimmed; None if not given; an empty name is refused."""
    if value is None:
        return None
    if not value.strip():
        raise HTTPException(status_code=400, detail=f"Invalid {field}")
    return value.strip()


@router.post("/api/users")
def create_user(
    body: CreateUserBody,
    _: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    if not body.name:
        raise HTTPException(status_code=400, detail="Invalid username")
    if not body.email:
        raise HTTPException(status_code=400, detail="Invalid email")
    if not body.password:
        raise HTTPException(status_code=400, detail="Invalid password")
    firstname = _name(body.firstname, "first name")
    lastname = _name(body.lastname, "last name")
    try:
        Auth().add_user(body.name, body.password, body.email, body.is_admin, firstname, lastname)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {}


class EditUserBody(BaseModel):
    """The fields to change, a missing field stays unchanged."""
    is_admin: Optional[bool] = None
    email: Optional[str] = None
    password: Optional[str] = None
    firstname: Optional[str] = None
    lastname: Optional[str] = None


def _end_sessions(db: Session, username: Optional[str]):
    """Ends the login sessions and the live update connections of a user."""
    if username:
        delete_sessions(db, username)
        close_user_connections(username)


def _username(db: Session, user_id: int) -> Optional[str]:
    user = db.query(User).filter_by(id=user_id).first()
    return user.username if user else None


@router.put("/api/users/{user_id}")
@router.put("/api/user/{user_id}")
def update_user(
    user_id: int,
    body: EditUserBody,
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=400, detail="Error modifying user")
    # a user may change the own name, everything else needs an admin
    if not current_user.is_admin:
        if current_user.auth_token or current_user.username != user.username:
            raise HTTPException(status_code=403, detail="Admin privileges required")
        if body.is_admin is not None or body.email is not None or body.password:
            raise HTTPException(status_code=403, detail="Admin privileges required")
    firstname = _name(body.firstname, "first name")
    lastname = _name(body.lastname, "last name")
    if user.is_external and (firstname is not None or lastname is not None):
        # the auth proxy sets the names of an external user at every login
        raise HTTPException(status_code=400, detail="The name of an external user comes from the auth proxy")
    username = user.username
    if not Auth().edit_user(user_id, body.password, body.email, body.is_admin, firstname, lastname):
        raise HTTPException(status_code=400, detail="Error modifying user")
    if body.password:
        # a new password ends the logins with the old one
        _end_sessions(db, username)
    return {}


@router.delete("/api/users/{user_id}")
@router.delete("/api/user/{user_id}")
def delete_user(
    user_id: int,
    _: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    username = _username(db, user_id)
    if not Auth().delete_user(user_id):
        raise HTTPException(status_code=400, detail="Error deleting user")
    # a user created later with the same name must not get these logins
    _end_sessions(db, username)
    return {}


@router.get("/api/users/{user_id}/roles")
def get_user_roles(
    user_id: int,
    _: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    data = {
        "username": user.username, "user_id": user.id,
        "roles": {"owner": [], "member": [], "manager": []},
    }
    roles = db.query(UserRole).filter_by(user_id=user_id).join(Project).filter(
        UserRole.project_id == Project.id
    ).order_by(Project.name).values(UserRole.role, Project.id, Project.name)

    for role in roles:
        data["roles"][role.role].append({"id": role.id, "name": role.name})

    return data
