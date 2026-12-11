"""Helpers of the system tests: the API client and the test settings. A plain module, not conftest.py, so test
modules can import it (several conftest.py files share the module name conftest)."""
import os
import subprocess

import pytest
import requests

MOLIOR_URL = os.environ.get("MOLIOR_URL", "http://web:8000").rstrip("/")
ADMIN_PASSWORD = os.environ["MOLIOR_ADMIN_PASSWORD"]
NAMESPACE = os.environ.get("MOLIOR_NAMESPACE", "molior")


class Api:
    """Small HTTP client with a cookie session."""

    def __init__(self, base=MOLIOR_URL, headers=None):
        self.base = base
        self.session = requests.Session()
        if headers:
            self.session.headers.update(headers)

    def request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", 30)
        return self.session.request(method, self.base + path, **kwargs)

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    def put(self, path, **kwargs):
        return self.request("PUT", path, **kwargs)

    def delete(self, path, **kwargs):
        return self.request("DELETE", path, **kwargs)

    def login(self, username, password):
        r = self.post("/api/login", json={"username": username, "password": password})
        assert r.status_code == 200, r.text
        return self


def ready_basemirror(api):
    """(name/version, architectures) of a ready base mirror (created by the valid-1.4 suite, which runs before); skips
    the test without one. A project version needs a ready base mirror."""
    r = api.get("/api/mirrors", params={"basemirror": "true", "page_size": 100})
    assert r.status_code == 200, r.text
    mirror = next(iter(r.json()["results"]), None)
    if not mirror:
        pytest.skip("no ready base mirror (run with the valid-1.4 suite)")
    return f"{mirror['name']}/{mirror['version']}", mirror["architectures"]


def build_log(build_id):
    """the build log, read in the molior container (1.5 serves no build log file over HTTP)"""
    return subprocess.run(
        ["kubectl", "-n", NAMESPACE, "exec", "deploy/molior", "-c", "molior-server", "--",
         "cat", f"/var/lib/molior/buildout/{int(build_id)}/build.log"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, check=True, text=True).stdout
