"""Out of date builds after an update of a rolling mirror, and their re-release (by hand and automatically).

One rolling mirror (the repository of test_mirror of valid-1.4, served by the test runner pod) is a dependency of 8
projectversions with test-ci-build (one commit, version from the trigger), each with a build history and the option
auto_rerelease on or off:

    history          builds (in this order)                   re-release (latest release +u1, latest CI after it)
    release          release                                  release
    release-ci       release, then a CI build                 release and CI build (+u1+git)
    ci               CI build                                 CI build
    ci-release       CI build (lower version), then release   release; the CI build is outdated by the release

An update without new packages (dry run: nothing to download) does not update the mirror and flags nothing. The
update of the mirror flags all their deb builds as outdated. With the option on they are re-released when the
mirror update ends, with the option off they are listed and not built until the option is turned on. A CI build lower
than the latest release is refused. Uses the ready base mirror of the valid-1.4 suite, which runs before."""
import subprocess
import time
import uuid

import pytest

from moliortest import Api, ADMIN_PASSWORD, NAMESPACE, build_log, ready_basemirror

REPO = "https://github.com/molior-dbs/test-ci-build.git"
COMMIT = "f2b79d9282f7095acfa5c3d537148f0ad77f6aee"  # v0.0.1, the only commit
MIRROR_URL = "http://ctzpos-cups/"
MIRROR_KEY_URL = "http://ctzpos-cups/repo.asc"
DONE = ("successful", "build_failed", "publish_failed", "already_exists", "nothing_done", "already_failed")
TIMEOUT = 900  # seconds per wait (a build here takes about a minute)

# name: (history, auto_rerelease, base version); versions differ per projectversion: source packages are unique
CASES = {
    "release-on": ("release", True, "5.0"),
    "release-ci-on": ("release-ci", True, "5.1"),
    "ci-on": ("ci", True, "5.2"),
    "ci-release-on": ("ci-release", True, "5.3"),
    "release-off": ("release", False, "4.0"),
    "release-ci-off": ("release-ci", False, "4.1"),
    "ci-off": ("ci", False, "4.2"),
    "ci-release-off": ("ci-release", False, "4.3"),
}


def sql(statement):
    """runs a statement in the molior database (postgres container of the molior pod)"""
    subprocess.run(["kubectl", "-n", NAMESPACE, "exec", "deploy/molior", "-c", "molior-postgres", "--",
                    "su", "postgres", "-c", f'psql -v ON_ERROR_STOP=1 -q -d molior -c "{statement}"'],
                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=True, text=True)


def wait_for(what, check, timeout=TIMEOUT):
    deadline = time.time() + timeout
    while True:
        result = check()
        if result:
            return result
        assert time.time() < deadline, f"timeout: {what}"
        # below the keep-alive timeout of uvicorn (5 s): a request at the same time as the close is dropped
        time.sleep(3)


def debs(admin, pv):
    builds = admin.get("/api/builds", params={"project": pv, "page_size": 200}).json()["results"]
    return sorted((b for b in builds if b["buildtype"] == "deb"), key=lambda b: b["id"])


def wait_debs_done(admin, pv, count):
    """waits until the projectversion has count deb builds, all ended; returns them"""
    def done():
        builds = debs(admin, pv)
        return builds if len(builds) >= count and all(b["buildstate"] in DONE for b in builds) else None
    return wait_for(f"{count} deb builds of {pv} done", done)


def trigger(admin, pv, build_type, version):
    r = admin.post("/api/build", json={"repository": REPO, "git_ref": COMMIT, "targets": [pv], "type": build_type,
                                       "version": version})
    assert r.status_code == 200, r.text
    return int(r.json()["build_id"])


def wait_build(admin, build_id):
    return wait_for(f"build {build_id} done", lambda: (b := admin.get(f"/api2/build/{build_id}").json())["buildstate"]
                    in DONE and b)


def rerelease_builds(admin, pv):
    """the re-release builds (rounds) of the projectversion"""
    builds = admin.get("/api/builds", params={"project": pv, "page_size": 200}).json()["results"]
    return [b for b in builds if b["buildtype"] == "rerelease_projectversion"]


def candidates(admin, pv):
    r = admin.get(f"/api2/project/{pv}/rerelease")
    assert r.status_code == 200, r.text
    return sorted(((c["is_ci"], c["version"], c["new_version"], c["skipped"]) for c in r.json()["results"]))


@pytest.fixture(scope="module")
def admin():
    return Api().login("admin", ADMIN_PASSWORD)


@pytest.fixture(scope="module")
def setup(admin):
    """the rolling mirror and the projectversions with their builds, before the mirror update"""
    basemirror, architectures = ready_basemirror(admin)
    if "amd64" not in architectures:
        pytest.skip("no amd64 base mirror")
    suffix = uuid.uuid4().hex[:8]
    mirror = f"rerelease-mirror-{suffix}"  # a mirror is a project too: another name than the project
    r = admin.post("/api2/mirror", json={
        "mirrorname": mirror, "mirrorversion": "1", "mirrortype": "2", "basemirror": basemirror,
        "mirrorurl": MIRROR_URL, "mirrordist": "stretch", "mirrorcomponents": "main", "architectures": ["amd64"],
        "mirrorkeyurl": MIRROR_KEY_URL, "rolling": True})
    assert r.status_code == 200, r.text
    wait_build(admin, r.json()["build_id"])
    mirror_data = admin.get(f"/api2/mirror/{mirror}/1").json()
    assert mirror_data["state"] == "ready", mirror_data

    project = f"rerelease-{suffix}"
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    pvs = {}
    for name, (_, auto, _) in CASES.items():
        r = admin.post(f"/api2/projectbase/{project}/versions", json={
            "name": name, "basemirror": basemirror, "architectures": ["amd64"], "dependency_policy": "strict",
            "cibuilds": True, "auto_rerelease": auto, "description": "re-release test",
            # keep the old versions (default 1: the publish of a re-release deletes them), the test compares them
            "retention_successful_builds": 0})
        assert r.status_code == 200, r.text
        pv = f"{project}/{name}"
        r = admin.post(f"/api2/project/{pv}/dependencies", json={"dependency": f"{mirror}/1"})
        assert r.status_code == 200, r.text
        r = admin.post(f"/api2/project/{pv}/repositories",
                       json={"url": REPO, "architectures": ["amd64"], "startbuild": False})
        assert r.status_code == 200, r.text
        pvs[name] = pv

    # releases, then CI builds (ci-release: a lower version), then the releases of ci-release
    phases = [[(n, "release", v) for n, (h, _, v) in CASES.items() if h in ("release", "release-ci")],
              [(n, "ci", v) for n, (h, _, v) in CASES.items() if h in ("release-ci", "ci")]
              + [(n, "ci", v + "~ci") for n, (h, _, v) in CASES.items() if h == "ci-release"],
              [(n, "release", v) for n, (h, _, v) in CASES.items() if h == "ci-release"]]
    for phase in phases:
        ids = [trigger(admin, pvs[name], build_type, version) for name, build_type, version in phase]
        for build_id in ids:
            assert wait_build(admin, build_id)["buildstate"] == "successful", build_log(build_id)
    return {"mirror": mirror, "mirror_id": mirror_data["id"], "pvs": pvs,
            "before": {name: debs(admin, pv) for name, pv in pvs.items()}}


def test_builds_before_the_mirror_update(admin, setup):
    for name, (history, _, version) in CASES.items():
        builds = setup["before"][name]
        assert all(b["buildstate"] == "successful" for b in builds), (name, builds)
        versions = [b["version"] for b in builds]
        if history == "release":
            assert versions == [version], (name, versions)
        elif history == "release-ci":
            assert versions[0] == version and versions[1].startswith(f"{version}+git"), (name, versions)
        elif history == "ci":
            assert len(versions) == 1 and versions[0].startswith(f"{version}+git"), (name, versions)
        else:
            assert versions[0].startswith(f"{version}~ci+git") and versions[1] == version, (name, versions)
        # the release flags the lower CI builds (ci-release), nothing else is outdated yet
        outdated = [b["version"] for b in builds if b["outdated"]]
        assert outdated == (versions[:1] if history == "ci-release" else []), (name, builds)


def test_lower_ci_build_is_refused(admin, setup):
    build_id = trigger(admin, setup["pvs"]["release-off"], "ci", "3.9")
    assert wait_build(admin, build_id)["buildstate"] == "build_failed"
    log = build_log(build_id)
    assert "version 3.9+git" in log and "is not newer than the last build 4.0, trigger a version above 4.0" in log


def update_mirror(admin, setup):
    """starts an update of the mirror and waits for it, returns the build"""
    r = admin.post(f"/api/mirror/{setup['mirror_id']}/update")
    assert r.status_code == 200, r.text
    builds = admin.get("/api/builds", params={"project_version_id": setup["mirror_id"], "page_size": 20}).json()
    update = max(b["id"] for b in builds["results"] if b["buildtype"] == "mirror")
    return wait_build(admin, update)


def test_mirror_update_without_new_packages(admin, setup):
    """an update of the unchanged repository (older last update): the dry run has nothing to download, no update"""
    sql(f"UPDATE mirrorversion SET last_update = '2000-01-01' WHERE projectversion_id = {int(setup['mirror_id'])}")
    build = update_mirror(admin, setup)
    log = build_log(build["id"])
    assert build["buildstate"] == "nothing_done", log
    assert "I: dry run: 0 package(s) to download" in log and "outdated now" not in log, log
    assert admin.get(f"/api2/mirror/{setup['mirror']}/1").json()["state"] == "ready"
    for name, pv in setup["pvs"].items():
        builds = debs(admin, pv)
        assert [b["id"] for b in builds] == [b["id"] for b in setup["before"][name]], (name, builds)
        assert [b["outdated"] for b in builds] == [b["outdated"] for b in setup["before"][name]], (name, builds)


def test_mirror_update_rereleases_with_the_option_on(admin, setup):
    # no last update: a full update without dry run (the repository does not change)
    sql(f"UPDATE mirrorversion SET last_update = NULL WHERE projectversion_id = {int(setup['mirror_id'])}")
    build = update_mirror(admin, setup)
    assert build["buildstate"] == "successful", build_log(build["id"])
    assert "deb build(s) using this mirror are outdated now" in build_log(build["id"])

    for name, (history, auto, version) in CASES.items():
        if not auto:
            continue
        before = setup["before"][name]
        expected = {"release": 1, "release-ci": 2, "ci": 1, "ci-release": 1}[history]
        builds = wait_debs_done(admin, setup["pvs"][name], len(before) + expected)
        new = builds[len(before):]
        assert all(b["buildstate"] == "successful" and not b["outdated"] for b in new), (name, new)
        versions = sorted(b["version"] for b in new)
        if history in ("release", "ci-release"):
            assert versions == [f"{version}+u1"], (name, versions)
        elif history == "release-ci":
            assert versions[0] == f"{version}+u1" and versions[1].startswith(f"{version}+u1+git"), (name, versions)
        else:
            assert versions[0].startswith(f"{version}+git") and versions[0] != before[0]["version"], (name, versions)
        assert all(b["outdated"] for b in debs(admin, setup["pvs"][name])[:len(before)]), name
        assert candidates(admin, setup["pvs"][name]) == [], name
        # one round, ended when its builds had ended
        rounds = wait_for(f"re-release of {name} ended", lambda: (r := rerelease_builds(admin, setup["pvs"][name]))
                          and all(b["buildstate"] in DONE for b in r) and r)
        assert [b["buildstate"] for b in rounds] == ["successful"], (name, rounds)
        tops = 2 if history == "release-ci" else 1
        assert f"I: {tops} of {tops} build(s) successful" in build_log(rounds[0]["id"]), name


def test_option_off_lists_the_outdated_builds(admin, setup):
    for name, (history, auto, version) in CASES.items():
        if auto:
            continue
        pv = setup["pvs"][name]
        builds = debs(admin, pv)
        # no re-release; the refused CI build of release-off has no deb build
        assert [b["id"] for b in builds] == [b["id"] for b in setup["before"][name]], (name, builds)
        assert all(b["outdated"] for b in builds), (name, builds)
        listed = candidates(admin, pv)
        if history in ("release", "ci-release"):
            assert listed == [(False, version, f"{version}+u1", None)], (name, listed)
        elif history == "release-ci":
            ci = builds[1]["version"]
            assert listed == [(False, version, f"{version}+u1", None),
                              (True, ci, f"{version}+u1+git<timestamp>.{COMMIT[:6]}", None)], (name, listed)
        else:
            ci = builds[0]["version"]
            assert listed == [(True, ci, f"{version}+git<timestamp>.{COMMIT[:6]}", None)], (name, listed)


def test_turning_the_option_on_rereleases(admin, setup):
    pv = setup["pvs"]["release-ci-off"]
    before = debs(admin, pv)
    r = admin.put(f"/api2/project/{pv}", json={"description": "re-release test", "auto_rerelease": True,
                                               "retention_successful_builds": 0})
    assert r.status_code == 200, r.text
    new = wait_debs_done(admin, pv, len(before) + 2)[len(before):]
    assert all(b["buildstate"] == "successful" for b in new), new
    versions = sorted(b["version"] for b in new)
    assert versions[0] == "4.1+u1" and versions[1].startswith("4.1+u1+git"), versions
    assert candidates(admin, pv) == []
    # the other projectversions with the option off are not touched
    for name in ("release-off", "ci-off", "ci-release-off"):
        assert len(debs(admin, setup["pvs"][name])) == len(setup["before"][name]), name
