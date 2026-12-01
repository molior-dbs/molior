"""Build pods run in their own namespace (<molior namespace>-builds): Pod Security baseline is enforced there, and a
NetworkPolicy lets them reach molior (9999) and the APT repository (aptly 8000), not the aptly API or other pods.
The raw aptly API (3142, no auth) only listens inside the aptly pod.

A probe pod in the builds namespace tries the connections (the test runner image has curl). The test runner pod
itself serves port 8080 (service ctzpos-cups, system-tests.sh): it is the other pod a build pod must not reach.
The network plugin of k3s (kube-router) sets up the rules of a new pod about a second after the pod started: the probe
first waits (max. 60s) until the Kubernetes API is no longer reachable."""
import json
import os
import subprocess
import uuid

import pytest

NAMESPACE = "molior"
BUILDS = f"{NAMESPACE}-builds"
PROBE_IMAGE = os.environ.get("PROBE_IMAGE", "")

# name, URL; curl exit code 7 (refused) or 28 (timeout) means not reachable
PROBES = [
    ("molior", "http://molior:9999/api/status"),
    ("aptly-repo", "http://aptly:8000/archive-keyring.asc"),
    ("aptly-api", "http://aptly:3143/api/version"),
    ("other-pod", f"http://ctzpos-cups.{NAMESPACE}.svc/"),
    ("kubernetes-api", "https://kubernetes.default.svc/version"),
]
NOT_REACHABLE = {"7", "28"}


def kubectl(*args, input=None, check=True):
    r = subprocess.run(["kubectl", *args], input=input, capture_output=True, text=True, timeout=300)
    if check:
        assert r.returncode == 0, r.stderr
    return r


def pod_manifest(name, script, privileged=False):
    container = {"name": "probe", "image": PROBE_IMAGE, "command": ["sh", "-c", script]}
    if privileged:
        container["securityContext"] = {"privileged": True}
    return json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name},
                       "spec": {"restartPolicy": "Never", "automountServiceAccountToken": False,
                                "containers": [container]}})


@pytest.fixture(scope="module")
def probe_results():
    assert PROBE_IMAGE, "PROBE_IMAGE is not set (system-tests.sh)"
    name = f"probe-{uuid.uuid4().hex[:8]}"
    settle = ("i=0; while [ $i -lt 60 ] && curl -sk -o /dev/null --connect-timeout 1 https://kubernetes.default.svc/; "
              "do i=$((i+1)); sleep 1; done")
    script = "; ".join([settle] + [f"curl -sk -o /dev/null --connect-timeout 5 --max-time 10 {url}; echo {probe} $?"
                                   for probe, url in PROBES])
    kubectl("-n", BUILDS, "create", "-f", "-", input=pod_manifest(name, script))
    try:
        kubectl("-n", BUILDS, "wait", "--for=jsonpath={.status.phase}=Succeeded", f"pod/{name}", "--timeout=180s")
        log = kubectl("-n", BUILDS, "logs", name).stdout
    finally:
        kubectl("-n", BUILDS, "delete", "pod", name, "--wait=false", check=False)
    return dict(line.split() for line in log.splitlines() if line.strip())


def test_builds_namespace_enforces_pod_security_baseline():
    r = kubectl("-n", BUILDS, "create", "--dry-run=server", "-f", "-",
                input=pod_manifest("privileged-probe", "true", privileged=True), check=False)
    assert r.returncode != 0
    assert "violates PodSecurity" in r.stderr, r.stderr


@pytest.mark.parametrize("probe", ["molior", "aptly-repo"])
def test_build_pods_reach_molior_and_the_repository(probe_results, probe):
    assert probe_results[probe] not in NOT_REACHABLE, probe_results


@pytest.mark.parametrize("probe", ["aptly-api", "other-pod", "kubernetes-api"])
def test_build_pods_do_not_reach_the_cluster(probe_results, probe):
    assert probe_results[probe] in NOT_REACHABLE, probe_results


def test_other_pod_is_reachable_without_the_policy():
    """The test runner (no NetworkPolicy in its namespace) reaches the service the build pods must not reach."""
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "--connect-timeout", "5", f"http://ctzpos-cups.{NAMESPACE}.svc/"],
                       timeout=30)
    assert r.returncode == 0


def test_raw_aptly_api_listens_only_inside_the_aptly_pod():
    ip = kubectl("-n", NAMESPACE, "get", "pod", "-l", "app=aptly", "-o", "jsonpath={.items[0].status.podIP}").stdout
    assert ip
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "--connect-timeout", "5", f"http://{ip}:3142/api/version"],
                       timeout=30)
    assert str(r.returncode) in NOT_REACHABLE, r.returncode
