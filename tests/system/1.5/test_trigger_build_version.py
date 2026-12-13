"""POST /api/build with type=release and a version: the version replaces the one of debian/changelog (test-ci-build
has 0.0.1 and the tag v0.0.1), a version that is not newer than the last build of the projectversion is refused,
an invalid version is rejected. Uses a ready base mirror of the valid-1.4 suite, which runs before."""
import time
import uuid

import pytest

from moliortest import Api, ADMIN_PASSWORD, build_log, ready_basemirror

REPO = "https://github.com/molior-dbs/test-ci-build.git"
DONE = ("successful", "build_failed", "publish_failed", "already_exists", "nothing_done", "already_failed")


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


@pytest.fixture(scope="module")
def target(admin):
    """a new projectversion with test-ci-build, nothing built yet"""
    basemirror, architectures = ready_basemirror(admin)
    if "amd64" not in architectures:
        pytest.skip("no amd64 base mirror")
    project = f"version-{uuid.uuid4().hex[:8]}"
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    r = admin.post(f"/api2/projectbase/{project}/versions", json={
        "name": "1", "basemirror": basemirror, "architectures": ["amd64"], "dependency_policy": "strict",
        "cibuilds": False, "description": "trigger build version test"})
    assert r.status_code == 200, r.text
    r = admin.post(f"/api2/project/{project}/1/repositories",
                   json={"url": REPO, "architectures": ["amd64"], "startbuild": False})
    assert r.status_code == 200, r.text
    return f"{project}/1"


def trigger(admin, target, version):
    r = admin.post("/api/build", json={"repository": REPO, "git_ref": "v0.0.1", "targets": [target],
                                       "type": "release", "version": version})
    assert r.status_code == 200, r.text
    return int(r.json()["build_id"])


def wait_done(admin, build_id, timeout=900):
    deadline = time.time() + timeout
    while True:
        build = admin.get(f"/api2/build/{build_id}").json()
        if build["buildstate"] in DONE:
            return build
        assert time.time() < deadline, f"build {build_id} not done: {build['buildstate']}"
        # below the keep-alive timeout of uvicorn (5 s): a request at the same time as the close is dropped
        time.sleep(2)


def test_release_with_version(admin, target):
    # lower than 0.0.1 of debian/changelog: allowed, the projectversion has no build
    top = wait_done(admin, trigger(admin, target, "0.0.0+1"))
    assert top["buildstate"] == "successful", top
    debs = [b for b in admin.get("/api/builds", params={"project": target, "page_size": 50}).json()["results"]
            if b["buildtype"] == "deb"]
    assert debs, f"no deb build in {target}"
    for deb in debs:
        assert wait_done(admin, deb["id"])["buildstate"] == "successful", deb
        assert deb["version"] == "0.0.0+1"  # a CI build would have a +git suffix

    # not newer than the last build of the projectversion
    top = wait_done(admin, trigger(admin, target, "0.0.0"), timeout=300)
    assert top["buildstate"] == "build_failed", top
    assert f"E: {target}: version 0.0.0 is not newer than the last build 0.0.0+1" in build_log(top["id"])


def test_invalid_version(admin, target):
    r = admin.post("/api/build", json={"repository": REPO, "git_ref": "v0.0.1", "targets": [target],
                                       "version": "not a version"})
    assert r.status_code == 422, r.text
    r = admin.post("/api/build", json={"repository": REPO, "git_ref": "v0.0.1", "force_ci": True,
                                       "type": "release"})
    assert r.status_code == 422, r.text
