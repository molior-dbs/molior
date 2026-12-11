"""
Tests for the body of POST /api/build (molior/fastapi/routers/v1/build.py): molior 1.4 accepted
force_ci and forceCI, clients may still send either; type and version select the build type.
"""
import pytest

# fastapi is in the molior image (molior:dev), not in molior-base:dev
pytest.importorskip("fastapi")
from pydantic import ValidationError  # noqa: E402
from molior.fastapi.routers.v1.build import TriggerBuildBody  # noqa: E402

REPO = "https://git.example.com/group/repo.git"


@pytest.mark.parametrize("body,expected", [
    ({"repository": REPO}, False),
    ({"repository": REPO, "force_ci": True}, True),
    ({"repository": REPO, "forceCI": True}, True),
    ({"repository": REPO, "forceCI": False}, False),
])
def test_force_ci(body, expected):
    assert TriggerBuildBody(**body).force_ci is expected


@pytest.mark.parametrize("body,expected", [
    ({}, None),                                           # decided by the git tag
    ({"git_ref": "main", "force_ci": True}, "ci"),        # molior 1.4
    ({"force_ci": True}, None),                           # 1.4: force_ci only with a git ref
    ({"git_ref": "main", "type": "release"}, "release"),
    ({"type": "ci"}, "ci"),                               # the latest tag as a CI build
    ({"version": "1.2.3-1"}, "release"),                  # a version without type: release
    ({"git_ref": "main", "type": "ci", "version": "1.2.3"}, "ci"),
    ({"force_ci": True, "type": "release"}, "release"),   # force_ci is not used without a git ref
])
def test_build_type(body, expected):
    assert TriggerBuildBody(repository=REPO, **body).build_type() == expected


@pytest.mark.parametrize("body", [
    {"git_ref": "main", "force_ci": True, "type": "release"},
    {"type": "nightly"},
    {"version": " "},
])
def test_invalid(body):
    with pytest.raises(ValidationError):
        TriggerBuildBody(repository=REPO, **body)
