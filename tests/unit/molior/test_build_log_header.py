"""
Build log header (molior/model/build.py): every build log starts with the title of the build (build.title, set where
the build is created), written when the build is created (build_added) and again when a retry starts a new log
(reset_log). Messages written before the
first step of a build (scheduler errors, retry errors) are below this title.

Runs on an in-memory SQLite database, the build logs go to a temporary working dir.
"""
import asyncio
import importlib
import pkgutil

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import molior.model
from molior.model.database import Base

# all models, so that the relationships between them can be set up
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.build import Build  # noqa: E402


# SQLite needs a datetime (the column default is the SQL now())
NOW = datetime.now(timezone.utc)


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def workdir(tmp_path):
    """build logs in tmp_path/buildout/<id>/build.log, no web notifications"""
    config = MagicMock(working_dir=str(tmp_path))
    with patch("molior.molior.queues.Configuration", return_value=config), \
         patch("molior.model.build.notify", AsyncMock()):
        yield tmp_path


def read_log(workdir, build_id):
    return (workdir / "buildout" / str(build_id) / "build.log").read_text()


def test_log_header_is_the_title_of_the_build():
    """the title is set when the build is created: a build type has several titles (Create Mirror, Update Mirror)"""
    assert Build(buildtype="mirror", title="Update Mirror").log_header() == "Update Mirror"


def test_log_header_without_title():
    """builds created before the title column existed"""
    assert Build(buildtype="deb").log_header() == "Build"


def test_build_added_writes_the_header(db, workdir):
    build = Build(createdstamp=NOW, buildtype="source", title="Source Build", sourcename="pkg", buildstate="new")
    db.add(build)
    db.commit()
    asyncio.run(build.build_added())
    log = read_log(workdir, build.id)
    assert log.startswith("\x1b[36m\x1b[1m" + 80 * "+")
    assert "| molior: Source Build " in log
    assert log.count("molior:") == 1


def test_build_added_without_commit_writes_the_log_of_the_new_id(db, workdir):
    """the build gets its id before the header is written (a build added to the session without commit)"""
    build = Build(createdstamp=NOW, buildtype="cleanup", title="Cleanup", sourcename="Cleanup", buildstate="scheduled")
    db.add(build)
    asyncio.run(build.build_added())
    assert build.id
    assert "| molior: Cleanup " in read_log(workdir, build.id)
    assert not (workdir / "buildout" / "None").exists()


def test_reset_log_starts_a_new_log(db, workdir):
    build = Build(createdstamp=NOW, buildtype="deb", title="Debian Build amd64", sourcename="pkg", architecture="amd64",
                  buildstate="build_failed")
    db.add(build)
    db.commit()
    log_file = workdir / "buildout" / str(build.id) / "build.log"
    log_file.parent.mkdir(parents=True)
    log_file.write_text("E: old error\n")
    asyncio.run(build.reset_log())
    log = read_log(workdir, build.id)
    assert "old error" not in log
    assert "| molior: Debian Build amd64 " in log
