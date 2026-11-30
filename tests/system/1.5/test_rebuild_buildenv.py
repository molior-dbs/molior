"""Rebuild Build Environments of a base mirror (POST /api2/mirror/{name}/{version}/buildenv): admin only, and not for
a mirror without build environments (the base mirror here does not exist, host in .invalid, it is in init_error).
The rebuild itself needs a mirror that can be downloaded, it is covered by the unit tests."""
import time
import uuid

import pytest

from moliortest import Api, ADMIN_PASSWORD


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


@pytest.fixture(scope="module")
def basemirror(admin):
    name = f"benv-{uuid.uuid4().hex[:8]}"
    r = admin.post("/api2/mirror", json={
        "mirrorname": name, "mirrorversion": "1", "mirrortype": "1", "mirrorurl": "http://mirror.invalid/debian",
        "mirrordist": "stable", "mirrorcomponents": "main", "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    deadline = time.time() + 60
    while admin.get(f"/api2/mirror/{name}/1").json().get("state") != "init_error":
        assert time.time() < deadline, "the mirror did not fail"
        time.sleep(2)
    return name


def test_rebuild_needs_admin(admin, basemirror):
    name = f"benv-{uuid.uuid4().hex[:8]}"
    r = admin.post("/api/users", json={"name": name, "email": f"{name}@example.com", "password": "pw-" + name})
    assert r.status_code == 200, r.text
    user = Api().login(name, "pw-" + name)
    assert user.post(f"/api2/mirror/{basemirror}/1/buildenv").status_code == 403


def test_rebuild_of_a_mirror_without_build_environments(admin, basemirror):
    r = admin.post(f"/api2/mirror/{basemirror}/1/buildenv")
    assert r.status_code == 400, r.text
    assert "init_error" in r.json()["detail"]
