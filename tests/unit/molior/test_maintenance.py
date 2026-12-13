"""
Maintenance mode in the API (molior/fastapi/auth.py check_maintenance, molior/fastapi/routers/api_v1.py and
api_v2.py): only administrators change anything, the other callers can read. Login, logout and the internal
endpoints of the build jobs are not blocked.
"""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from molior.fastapi.auth import CurrentUser, check_maintenance  # noqa: E402
from molior.model.metadata import MetaData  # noqa: E402
from molior.molior import configuration  # noqa: E402

# the upload router reads the working directory of molior.yml when it is imported
with patch.object(configuration.Configuration, "working_dir", "/tmp", create=True):
    from molior.fastapi.routers import api_v1, api_v2  # noqa: E402

USER = CurrentUser(username="jdoe", user_id=2, is_admin=False)
ADMIN = CurrentUser(username="admin", user_id=0, is_admin=True)
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    MetaData.__table__.create(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def maintenance(db, mode):
    db.add(MetaData(name="maintenance_mode", value=mode))
    db.commit()


def allowed(db, method, user):
    try:
        check_maintenance(SimpleNamespace(method=method), user, db)
    except HTTPException as exc:
        assert exc.status_code == 503
        return False
    return True


def test_in_maintenance_mode_only_administrators_change_anything(db):
    maintenance(db, "true")
    assert not allowed(db, "POST", USER)
    assert not allowed(db, "DELETE", USER)
    assert not allowed(db, "PUT", None)
    assert allowed(db, "GET", USER)
    assert allowed(db, "GET", None)
    assert allowed(db, "POST", ADMIN)
    assert allowed(db, "DELETE", ADMIN)


@pytest.mark.parametrize("mode", [None, "false"])
def test_without_maintenance_mode_everybody_changes(db, mode):
    if mode:
        maintenance(db, mode)
    assert allowed(db, "POST", USER)
    assert allowed(db, "DELETE", None)


def test_all_write_endpoints_check_the_maintenance_mode():
    """except login, logout and the internal endpoints of the build jobs (upload)"""
    unchecked = []
    for router in (api_v1.router, api_v2.router):
        for route in router.routes:
            if not isinstance(route, APIRoute) or not route.methods & WRITE_METHODS:
                continue
            if not any(dep.call is check_maintenance for dep in route.dependant.dependencies):
                unchecked.append(route.path)
    assert sorted(unchecked) == ["/api/login", "/api/logout", "/internal/buildupload/{token}"]
