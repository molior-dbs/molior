"""
GitClone must verify TLS certificates (molior/ops/git.py).
"""
import asyncio
import importlib
import pkgutil
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

pytest.importorskip("fastapi")
import molior.model  # noqa: E402

for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)
from molior.model.database import Base  # noqa: E402
from molior.model.build import Build  # noqa: E402
from molior.model.sourcerepository import SourceRepository  # noqa: E402
from molior.ops import git as git_module  # noqa: E402

NOW = datetime.now(timezone.utc)


@pytest.fixture
def git_clone_setup(tmp_path):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()

    repo = SourceRepository(name="myrepo", url="https://git.example.com/myrepo.git", state="ready")
    session.add(repo)
    session.commit()

    build = Build(createdstamp=NOW, buildtype="build", buildstate="building", sourcerepository=repo)
    session.add(build)
    session.commit()

    (tmp_path / "repositories" / str(repo.id)).mkdir(parents=True)

    class SessionCtx:
        def __enter__(self):
            return session

        def __exit__(self, *_args):
            session.commit()

    cfg = MagicMock(working_dir=str(tmp_path))
    commands = []

    async def fake_run_git(cmd, cwd, build_id, write_output_log=True):
        commands.append(cmd)
        return True

    async def fake_run_git_cmds(cmd_list, repo_path, build_id, write_output_log=True):
        commands.extend(cmd_list)
        return True

    return session, repo, build, commands, SessionCtx, cfg, fake_run_git, fake_run_git_cmds


def test_git_clone_does_not_disable_ssl_verify(git_clone_setup):
    _session, repo, build, commands, SessionCtx, cfg, fake_run_git, fake_run_git_cmds = git_clone_setup
    with patch.object(git_module, "Session", SessionCtx), \
         patch("molior.model.sourcerepository.Configuration", lambda: cfg), \
         patch.object(git_module, "run_git", fake_run_git), \
         patch.object(git_module, "run_git_cmds", fake_run_git_cmds), \
         patch.object(git_module, "buildlog", AsyncMock()), \
         patch.object(git_module, "buildlogdone", AsyncMock()):
        asyncio.run(git_module.GitClone(build.id, repo.id))

    clone_cmds = [c for c in commands if c.startswith("git clone")]
    assert len(clone_cmds) == 1
    assert "sslVerify=false" not in clone_cmds[0]
    assert "sslverify false" not in clone_cmds[0].lower()

    config_cmds = [c for c in commands if c.startswith("git config")]
    for cmd in config_cmds:
        assert "sslverify" not in cmd.lower() or "unset" in cmd.lower()
