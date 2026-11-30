"""Copy of a projectversion with "build latest": the copy build is created first, then the builds of the latest
versions, so that the copy is listed before its rebuilds. Copies the projectversion of a successful deb build of the
valid-1.4 suite, which runs before."""
import uuid

import pytest

from moliortest import Api, ADMIN_PASSWORD


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


def test_copy_build_is_created_before_the_rebuilds(admin):
    r = admin.get("/api/builds", params={"buildstate": "successful", "page_size": 200})
    assert r.status_code == 200, r.text
    deb = next((b for b in r.json()["results"] if b["buildtype"] == "deb" and b.get("project")), None)
    if not deb:
        pytest.skip("no successful deb build (run with the valid-1.4 suite)")
    project, version = deb["project"]["name"], deb["project"]["version"]
    base = deb["buildvariant"]["base_mirror"]
    r = admin.post(f"/api2/project/{project}/{version}/copy", json={
        "name": f"copy-{uuid.uuid4().hex[:8]}", "basemirror": f"{base['name']}/{base['version']}",
        "architectures": [deb["architecture"]], "dependency_policy": "strict", "cibuilds": False,
        "buildlatest": True, "description": "copy order test"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["rebuild_ids"], data
    assert all(data["build_id"] < rebuild_id for rebuild_id in data["rebuild_ids"]), data
