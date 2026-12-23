"""Builds in an overlay prefer the packages of the overlay over its base: the APT sources mark the repos of the overlay
with '# overlay=true', docker-debbuild pins them by the Label of their Release file (aptly: '<prefix> <dist>').

A projectversion with test-track and test-tick (Build-Depends: track, build_after test-track) and an overlay of it
with both. track is built in the projectversion with a higher version than in the overlay; tick built in the overlay
pins the overlay (the pinned label is the Label of the overlay's Release file on aptly) and installs the lower track
of the overlay. Uses the ready base mirror of the valid-1.4 suite, which runs before."""
import re
import time
import uuid

import pytest
import requests

from moliortest import Api, ADMIN_PASSWORD, MOLIOR_URL, build_log, ready_basemirror

TRACK = "https://github.com/molior-dbs/test-track.git"
TICK = "https://github.com/molior-dbs/test-tick.git"
APT_URL = "http://aptly:8000"
DONE = ("successful", "build_failed", "publish_failed", "already_exists", "nothing_done", "already_failed")
TIMEOUT = 900  # seconds per wait (a build here takes about a minute)
# versions differ from the other tests: source packages are unique
BASE_VERSION = "7.1"
OVERLAY_VERSION = "7.0"
TICK_VERSION = "7.0.1"


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


def wait_for(what, check, timeout=TIMEOUT):
    deadline = time.time() + timeout
    while True:
        result = check()
        if result:
            return result
        assert time.time() < deadline, f"timeout: {what}"
        # below the keep-alive timeout of uvicorn (5 s): a request at the same time as the close is dropped
        time.sleep(3)


def build(admin, pv, repo, sourcename, version):
    """triggers a release build of the branch main of the repository in the projectversion with the given version,
    returns its deb build when it ended"""
    r = admin.post("/api/build", json={"repository": repo, "git_ref": "main", "targets": [pv], "type": "release",
                                       "version": version})
    assert r.status_code == 200, r.text
    top_id = int(r.json()["build_id"])

    def deb_done():
        builds = admin.get("/api/builds", params={"project": pv, "page_size": 50}).json()["results"]
        debs = [b for b in builds if b["buildtype"] == "deb" and b["sourcename"] == sourcename
                and b["version"] == version]
        if debs and debs[0]["buildstate"] in DONE:
            return debs[0]
        top = admin.get(f"/api2/build/{top_id}").json()
        assert top["buildstate"] not in ("build_failed", "already_failed"), build_log(top_id)
        return None
    deb = wait_for(f"deb build of {sourcename} in {pv}", deb_done)
    assert deb["buildstate"] == "successful", build_log(deb["id"])
    return deb


def pinned(log):
    """the labels docker-debbuild pinned, from the build log"""
    return re.findall(r"^ - pinned: (.+)$", log, re.M)


@pytest.fixture(scope="module")
def versions(admin):
    """(base, overlay, basemirror): a projectversion with test-track and test-tick and its overlay with both"""
    basemirror, architectures = ready_basemirror(admin)
    if "amd64" not in architectures:
        pytest.skip("no amd64 base mirror")
    project = f"overlay-{uuid.uuid4().hex[:8]}"
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    r = admin.post(f"/api2/projectbase/{project}/versions", json={
        "name": "1", "basemirror": basemirror, "architectures": ["amd64"], "dependency_policy": "strict",
        "cibuilds": False, "description": "overlay pinning test"})
    assert r.status_code == 200, r.text
    r = admin.post(f"/api2/project/{project}/1/overlay", json={"name": "hotfix"})
    assert r.status_code == 200, r.text
    # an overlay starts without repositories: the hotfix repositories are added to it
    for version in ("1", "hotfix"):
        for repo in (TRACK, TICK):
            r = admin.post(f"/api2/project/{project}/{version}/repositories",
                           json={"url": repo, "architectures": ["amd64"], "startbuild": False})
            assert r.status_code == 200, r.text
    return f"{project}/1", f"{project}/hotfix", basemirror


def test_apt_sources(versions):
    base, overlay, basemirror = versions
    sources = requests.get(f"{MOLIOR_URL}/api2/project/{overlay}/aptsources", timeout=60).text
    marked = [line for line in sources.splitlines() if line.endswith(" # overlay=true")]
    assert marked == [f"deb {APT_URL}/{basemirror}/repos/{overlay} stable main # overlay=true"], sources
    assert f"repos/{base} stable main\n" in sources
    assert "overlay=true" not in requests.get(f"{MOLIOR_URL}/api2/project/{base}/aptsources", timeout=60).text


def test_build_in_overlay(admin, versions):
    base, overlay, basemirror = versions
    assert pinned(build_log(build(admin, base, TRACK, "track", BASE_VERSION)["id"])) == []

    # lower than the build in the base: the overlay has no build yet
    label = f"{basemirror}/repos/{overlay} stable"
    assert pinned(build_log(build(admin, overlay, TRACK, "track", OVERLAY_VERSION)["id"])) == [label]

    # the pin matches the Label aptly writes into the Release file of the overlay
    release = requests.get(f"{APT_URL}/{basemirror}/repos/{overlay}/dists/stable/Release", timeout=60)
    assert release.status_code == 200, release.text
    assert f"\nLabel: {label}\n" in f"\n{release.text}", release.text

    # tick (Build-Depends: track) in the overlay gets the track of the overlay, not the higher one of the base
    log = build_log(build(admin, overlay, TICK, "tick", TICK_VERSION)["id"])
    assert pinned(log) == [label]
    assert f"Setting up track ({OVERLAY_VERSION})" in log, log
