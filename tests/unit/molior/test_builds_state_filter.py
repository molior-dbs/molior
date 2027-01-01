"""GET /api/builds rejects a buildstate filter with an unknown state instead of ignoring the filter."""
from unittest.mock import MagicMock

import pytest

pytest.importorskip("fastapi")
from fastapi import HTTPException  # noqa: E402
from molior.fastapi.routers.v1.build import get_builds  # noqa: E402


def call(buildstate):
    db = MagicMock()
    pagination = MagicMock()
    pagination.apply.return_value.all.return_value = []
    return get_builds(
        _=None, search=None, search_project=None, project=None, maintainer=None, commit=None,
        architecture=None, distrelease=None, version=None, sourcerepository=None, startstamp=None,
        buildstate=buildstate, project_version_id=None, project_id=None, sourcerepository_id=None,
        from_=None, to=None, pagination=pagination, db=db,
    )


def test_unknown_buildstate_is_rejected():
    with pytest.raises(HTTPException) as exc:
        call(["successful,no_such_state"])
    assert exc.value.status_code == 422
    assert "no_such_state" in str(exc.value.detail)


def test_known_buildstates_are_accepted():
    assert call(["successful,build_failed"])["results"] == []
