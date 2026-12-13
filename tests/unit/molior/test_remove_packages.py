"""
Tests for DebianRepository.remove_packages (molior/molior/debianrepository.py).

The heavy third party imports are replaced by stubs, the real source file is loaded.
"""
import asyncio
import importlib
import sys

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def repo():
    aptly = MagicMock()
    stubs = {
        "molior.logger": MagicMock(),
        "molior.aptly": MagicMock(get_aptly_connection=lambda: aptly, get_snapshot_name=MagicMock()),
        "molior.molior.configuration": MagicMock(),
    }
    with patch.dict(sys.modules, stubs):
        sys.modules.pop("molior.molior.debianrepository", None)
        module = importlib.import_module("molior.molior.debianrepository")
        repo = module.DebianRepository("base", "1.0", "proj", "1", ["amd64"])
        repo.aptly = aptly
        yield repo
        sys.modules.pop("molior.molior.debianrepository", None)


def async_return(value):
    async def coro(*args, **kwargs):
        return value
    return coro


def test_remove_packages_empty_list_is_ok(repo):
    repo.aptly.repo_packages_delete = async_return(1)
    assert asyncio.run(repo.remove_packages([])) is True
    repo.aptly.wait_task = MagicMock()
    repo.aptly.wait_task.assert_not_called()


def test_remove_packages_waits_for_the_task(repo):
    repo.aptly.repo_packages_get = async_return(["Pamd64 foo 0.9 abc"])
    repo.aptly.repo_packages_delete = async_return(42)
    waited = []

    async def wait_task(task_id):
        waited.append(task_id)
        return True

    repo.aptly.wait_task = wait_task
    assert asyncio.run(repo.remove_packages([("foo", "0.9", "amd64")])) is True
    assert waited == [42]


def test_remove_packages_task_fails(repo):
    repo.aptly.repo_packages_get = async_return(["Pamd64 foo 0.9 abc"])
    repo.aptly.repo_packages_delete = async_return(42)
    repo.aptly.wait_task = async_return(False)
    assert asyncio.run(repo.remove_packages([("foo", "0.9", "amd64")])) is False


def test_remove_packages_not_in_repository(repo):
    """Nothing found in aptly: nothing to delete, no task to wait for."""
    repo.aptly.repo_packages_get = async_return([])
    delete = MagicMock()
    repo.aptly.repo_packages_delete = delete
    assert asyncio.run(repo.remove_packages([("foo", "0.9", "amd64")])) is True
    delete.assert_not_called()
