"""
Tests for the APT preferences of a projectversion (get_apt_preferences in molior/molior/core.py): in a build in an
overlay, the overlay and the overlays below it outrank their base by their aptly Release Label
(<prefix> <dist>); other projectversions get no pins.
"""
import importlib
import pkgutil
import re

from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import molior.model
from molior.model.database import Base

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.project import Project  # noqa: E402
from molior.model.projectversion import ProjectVersion  # noqa: E402
from molior.molior.core import get_apt_preferences, get_apt_preferences_block  # noqa: E402


@pytest.fixture
def db():
    """in-memory SQLite database (no foreign key checks: a loop or a missing base can be stored)"""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def pv(db):
    """pv(id, name, type, base id): a projectversion of project prod on base mirror trixie/13.5"""
    mirror = ProjectVersion(id=1, name="13.5", project=Project(name="trixie", is_mirror=True))
    prod = Project(name="prod")
    db.add_all([mirror, prod])

    def make(pv_id, name, pvtype="regular", base_id=None, with_basemirror=True):
        version = ProjectVersion(id=pv_id, name=name, project=prod, basemirror=mirror if with_basemirror else None,
                                 projectversiontype=pvtype, baseprojectversion_id=base_id)
        db.add(version)
        db.flush()
        return version
    return make


def stanza(label, prio):
    return f"\nPackage: *\nPin: release l={label}\nPin-Priority: {prio}\n"


def header(name):
    return f"# APT preferences for project prod {name}\n"


def test_label(pv):
    version = pv(2, "1.0")
    assert version.get_apt_label() == "trixie/13.5/repos/prod/1.0 stable"
    assert version.get_apt_label("unstable") == "trixie/13.5/repos/prod/1.0 unstable"


def test_regular_has_no_pins(pv, db):
    version = pv(2, "1.0")
    assert get_apt_preferences(version, db) == header("1.0")


def test_snapshot_has_no_pins(pv, db):
    pv(2, "1.0")
    snapshot = pv(3, "1.0.1", "snapshot", 2)
    assert get_apt_preferences(snapshot, db) == header("1.0.1")


def test_overlay(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2)
    result = get_apt_preferences(overlay, db)
    assert result == (header("custom")
                      + stanza("trixie/13.5/repos/prod/custom stable", 700)
                      + stanza("trixie/13.5/repos/prod/custom unstable", 700))
    assert "prod/1.0" not in result


def test_overlay_chain(pv, db):
    pv(2, "1.0")
    pv(3, "ovl", "overlay", 2)
    custom = pv(4, "custom", "overlay", 3)
    result = get_apt_preferences(custom, db)
    assert result == (header("custom")
                      + stanza("trixie/13.5/repos/prod/custom stable", 700)
                      + stanza("trixie/13.5/repos/prod/custom unstable", 700)
                      + stanza("trixie/13.5/repos/prod/ovl stable", 690)
                      + stanza("trixie/13.5/repos/prod/ovl unstable", 690))
    assert "prod/1.0" not in result


def test_floor(pv, db):
    pv(2, "1.0")
    overlays = [pv(i, f"o{i}", "overlay", i - 1 if i > 10 else 2) for i in range(10, 35)]
    result = get_apt_preferences(overlays[-1], db)
    priorities = [int(p) for p in re.findall(r"^Pin-Priority: (\d+)$", result, re.M)]
    expected = [max(700 - 10 * i, 510) for i in range(25)]
    assert priorities == [p for p in expected for _ in (0, 1)]
    assert min(priorities) == 510


def test_missing_base(pv, db):
    overlay = pv(3, "custom", "overlay", 99)
    result = get_apt_preferences(overlay, db)
    assert result == (header("custom")
                      + stanza("trixie/13.5/repos/prod/custom stable", 700)
                      + stanza("trixie/13.5/repos/prod/custom unstable", 700))


def test_loop(pv, db):
    a = pv(3, "a", "overlay", 4)
    pv(4, "b", "overlay", 3)
    result = get_apt_preferences(a, db)
    assert result == (header("a")
                      + stanza("trixie/13.5/repos/prod/a stable", 700)
                      + stanza("trixie/13.5/repos/prod/a unstable", 700)
                      + stanza("trixie/13.5/repos/prod/b stable", 690)
                      + stanza("trixie/13.5/repos/prod/b unstable", 690))
    assert result.count("repos/prod/a ") == 2
    assert result.count("repos/prod/b ") == 2


def test_overlay_without_basemirror(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2, with_basemirror=False)
    with patch("molior.molior.core.logger") as logger:
        result = get_apt_preferences(overlay, db)
    assert result == header("custom")
    logger.error.assert_called_once()


def router():
    """the v2 projectversion router (fastapi is in the molior image, not in molior-base)"""
    pytest.importorskip("fastapi")
    from molior.fastapi.routers.v2 import projectversion as pv_router
    return pv_router


def test_no_aptpreferences_route():
    """the pins are in the apt sources, there is no endpoint of their own"""
    pv_router = router()
    assert [r.path for r in pv_router.router.routes if r.path.endswith("/aptpreferences")] == []


def test_block_overlay(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2)
    assert get_apt_preferences_block(overlay, db) == (
        "\n# APT Preferences\n"
        "# Package: *\n# Pin: release l=trixie/13.5/repos/prod/custom stable\n# Pin-Priority: 700\n#\n"
        "# Package: *\n# Pin: release l=trixie/13.5/repos/prod/custom unstable\n# Pin-Priority: 700\n")


def test_block_regular_is_empty(pv, db):
    assert get_apt_preferences_block(pv(2, "1.0"), db) == ""


def aptsources(version, db, unstable=False, preferences=False):
    """GET /aptsources of the given projectversion: no dependencies, one deb line per repository from its name"""
    pv_router = router()

    def apt_repo(self, url_only=False, dist="stable", internal=False):
        return f"deb http://apt/{self.project.name}/{self.name} {dist} main"
    with patch.object(pv_router, "resolve_projectversion", return_value=version), \
            patch.object(pv_router, "get_projectversion_deps", return_value=[]), \
            patch.object(pv_router, "Configuration", MagicMock()), \
            patch.object(ProjectVersion, "get_apt_repo", apt_repo):
        return pv_router.get_aptsources("prod", version.name, unstable=unstable, internal=False,
                                        preferences=preferences, db=db)


def deb_lines(text):
    """the lines molior-tools take as deb lines (all but comments and empty lines)"""
    return [line for line in text.split("\n") if line and not line.startswith("#")]


def test_aptsources_overlay_ends_with_block(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2)
    result = aptsources(overlay, db)
    assert result.endswith("main\n" + get_apt_preferences_block(overlay, db))
    assert deb_lines(result) == ["deb http://apt/trixie/13.5 stable main", "deb http://apt/prod/custom stable main"]


def test_aptsources_unstable_one_block_at_end(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2)
    overlay.ci_builds_enabled = True
    result = aptsources(overlay, db, unstable=True)
    assert result.count("# APT Preferences") == 1
    assert result.endswith("deb http://apt/prod/custom unstable main\n" + get_apt_preferences_block(overlay, db))


def test_aptsources_regular_has_no_block(pv, db):
    result = aptsources(pv(2, "1.0"), db)
    assert "# APT Preferences" not in result
    assert deb_lines(result) == ["deb http://apt/trixie/13.5 stable main", "deb http://apt/prod/1.0 stable main"]


def test_aptsources_unknown(db):
    pv_router = router()
    from fastapi import HTTPException
    with patch.object(pv_router, "resolve_projectversion", return_value=None):
        with pytest.raises(HTTPException) as err:
            pv_router.get_aptsources("prod", "nope", unstable=False, internal=False, db=db)
    assert err.value.status_code == 400
    assert err.value.detail == "projectversion not found"


def test_aptsources_preferences_overlay(pv, db):
    pv(2, "1.0")
    overlay = pv(3, "custom", "overlay", 2)
    result = aptsources(overlay, db, unstable=True, preferences=True)
    assert result == get_apt_preferences(overlay, db)
    assert "Pin-Priority: 700" in result


def test_aptsources_preferences_regular(pv, db):
    assert aptsources(pv(2, "1.0"), db, preferences=True) == header("1.0")


def test_aptsources_preferences_unknown(db):
    pv_router = router()
    from fastapi import HTTPException
    with patch.object(pv_router, "resolve_projectversion", return_value=None):
        with pytest.raises(HTTPException) as err:
            pv_router.get_aptsources("prod", "nope", unstable=False, internal=False, preferences=True, db=db)
    assert err.value.status_code == 400


def test_snapshot_of_overlay_in_chain(pv, db):
    """a hotfix overlay on a release snapshot of an overlay: the snapshot holds the overlay's packages"""
    pv(2, "1.0")
    pv(3, "custom", "overlay", 2)
    pv(4, "custom-r1", "snapshot", 3)
    hotfix = pv(5, "r1-hotfix", "overlay", 4)
    result = get_apt_preferences(hotfix, db)
    assert result == (header("r1-hotfix")
                      + stanza("trixie/13.5/repos/prod/r1-hotfix stable", 700)
                      + stanza("trixie/13.5/repos/prod/r1-hotfix unstable", 700)
                      + stanza("trixie/13.5/repos/prod/custom-r1 stable", 690)
                      + stanza("trixie/13.5/repos/prod/custom-r1 unstable", 690)
                      + stanza("trixie/13.5/repos/prod/custom stable", 680)
                      + stanza("trixie/13.5/repos/prod/custom unstable", 680))
    assert "repos/prod/1.0 " not in result


def test_snapshot_of_regular_ends_chain(pv, db):
    """an overlay on a release snapshot of a regular projectversion: the snapshot is the base, not pinned"""
    pv(2, "1.0")
    pv(3, "1.0-r1", "snapshot", 2)
    hotfix = pv(4, "hotfix", "overlay", 3)
    result = get_apt_preferences(hotfix, db)
    assert result == (header("hotfix")
                      + stanza("trixie/13.5/repos/prod/hotfix stable", 700)
                      + stanza("trixie/13.5/repos/prod/hotfix unstable", 700))


def test_label_matches_publish_name(pv):
    """the pins only work if the label is the Release Label aptly derives from the publish name"""
    from molior.molior import debianrepository
    version = pv(2, "1.0")
    with patch.object(debianrepository, "get_aptly_connection"), patch.object(debianrepository, "Configuration"):
        repo = debianrepository.DebianRepository("trixie", "13.5", "prod", "1.0", ["amd64"])
    # aptly: '_' in the publish name is '/' in the prefix; without a Label it uses '<prefix> <distribution>'
    for dist in repo.DISTS:
        assert version.get_apt_label(dist) == "{} {}".format(repo.publish_name.replace("_", "/"), dist)
