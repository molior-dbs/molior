"""Build log header: every build log starts with the title of the build, written when the build is created, so
messages logged before the first step of a build (errors of the scheduler or of a retry) are below a title.

The base mirror and the repository do not exist (hosts in .invalid): the mirror build and the clone fail at once.
The deb build test uses a deb build of the valid-1.4 suite, which runs before."""
import os
import re
import subprocess
import time
import uuid

import pytest

from moliortest import Api, ADMIN_PASSWORD

NAMESPACE = os.environ.get("MOLIOR_NAMESPACE", "molior")
TITLE = re.compile(r"\| molior: (.+?) +\w{3}, \d")


def build_log(build_id):
    """the build log, read in the molior container (1.5 serves no build log file over HTTP)"""
    return subprocess.run(
        ["kubectl", "-n", NAMESPACE, "exec", "deploy/molior", "-c", "molior-server", "--",
         "cat", f"/var/lib/molior/buildout/{int(build_id)}/build.log"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=True, text=True).stdout


def titles(build_id, last, timeout=60):
    """the titles of the build log, after the title last is written"""
    deadline = time.time() + timeout
    while True:
        found = TITLE.findall(build_log(build_id))
        if last in found:
            return found
        assert time.time() < deadline, f"no title {last} in the log of build {build_id}: {found}"
        time.sleep(2)


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


def builds(admin, **params):
    r = admin.get("/api/builds", params=params)
    assert r.status_code == 200, r.text
    return r.json()["results"]


def test_mirror_build_log(admin):
    mirror = f"hdr-{uuid.uuid4().hex[:8]}"
    r = admin.post("/api2/mirror", json={
        "mirrorname": mirror, "mirrorversion": "1", "mirrortype": "1", "mirrorurl": "http://mirror.invalid/debian",
        "mirrordist": "stable", "mirrorcomponents": "main", "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    build = next(b for b in builds(admin, search=mirror) if b["buildtype"] == "mirror")
    deadline = time.time() + 60
    while next(b for b in builds(admin, search=mirror) if b["id"] == build["id"])["buildstate"] != "build_failed":
        assert time.time() < deadline, "the mirror build did not fail"
        time.sleep(2)
    # the init of the mirror writes no second title
    assert titles(build["id"], "Create Mirror") == ["Create Mirror"]


def test_clone_build_log(admin):
    suffix = uuid.uuid4().hex[:8]
    mirror, project, repo = f"hdr-bm-{suffix}", f"hdr-{suffix}", f"hdr-{suffix}"
    r = admin.post("/api2/mirror", json={
        "mirrorname": mirror, "mirrorversion": "1", "mirrortype": "1", "mirrorurl": "http://mirror.invalid/debian",
        "mirrordist": "stable", "mirrorcomponents": "main", "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    r = admin.post(f"/api2/projectbase/{project}/versions", json={
        "name": "1", "basemirror": f"{mirror}/1", "architectures": ["amd64"], "dependency_policy": "strict",
        "cibuilds": False, "description": "build log header test"})
    assert r.status_code == 200, r.text
    url = f"https://git.invalid/test/{repo}.git"
    r = admin.post(f"/api2/project/{project}/1/repositories", json={"url": url, "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    deadline = time.time() + 60
    while not (found := [b for b in builds(admin, search=repo) if b["buildtype"] == "build"]):
        assert time.time() < deadline, "no clone build"
        time.sleep(2)
    build_id = found[0]["id"]
    deadline = time.time() + 60
    while "I: cloning repository" not in build_log(build_id) or \
            next(b for b in builds(admin, search=repo) if b["id"] == build_id)["buildstate"] != "build_failed":
        assert time.time() < deadline, "the clone did not fail"
        time.sleep(2)
    # the steps of the top build (clone, checking the repository, preparing the build) write no title of their own
    assert titles(build_id, "Molior Build") == ["Molior Build"]


def test_deb_build_log(admin):
    """the log of a deb build starts with one title, the header (Debian Build <arch>): the build backend writes no title
    of its own (the build script in the container writes the titles of its steps). Uses a deb build of the suites that
    run before (valid-1.4)."""
    deb = next((b for b in builds(admin, buildstate="successful", page_size=200) if b["buildtype"] == "deb"), None)
    if not deb:
        pytest.skip("no successful deb build (run with the valid-1.4 suite)")
    found = titles(deb["id"], "Done")
    assert found[0] == f"Debian Build {deb['architecture']}"
    assert found.count(found[0]) == 1
    assert not {"Kubernetes Build", "Docker Build"} & set(found), found
