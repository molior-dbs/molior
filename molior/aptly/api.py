import uuid
import json
import asyncio
import aiohttp
import os
from urllib.parse import quote

from ..logger import logger
from ..molior.configuration import Configuration

from .taskstate import TaskState
from .errors import AptlyError


class AptlyApi:
    """Represents the aptly api.

    This class provides functions to interact
    with an aptly REST api server.
    """

    SUCCESS = range(200, 209)
    UNAUTHORIZED = [401, 403]
    INTERNAL_SERVER_ERROR = [500]
    NOT_FOUND = [404, 502]
    BAD_REQUEST = [400]

    # GPG passphrase file on aptly server machine
    PASSPHRASE_FILE = "/var/lib/aptly/gpg-pass"

    # wait_task: first poll after this many seconds, doubled after each poll up to TASK_POLL_MAX: most tasks end
    # within a second and are noticed early, a long running task is polled every 10 s
    TASK_POLL_FIRST = 0.1
    TASK_POLL_MAX = 10
    # db cleanup: runs up to hours, polled at most every minute
    CLEANUP_POLL_MAX = 60
    # wait_task: a failed poll (aptly or its nginx restarting, network) is retried, after at least TASK_RETRY_WAIT
    # seconds, the task fails after TASK_POLL_RETRIES failed polls in a row
    TASK_POLL_RETRIES = 5
    TASK_RETRY_WAIT = 10
    # wait_task with a log: a line "still running" every TASK_LOG_INTERVAL seconds
    TASK_LOG_INTERVAL = 600

    def __init__(self, api_url, gpg_key, username=None, password=None):
        self.url = api_url
        self.gpg_key = gpg_key
        if username:
            self.auth = aiohttp.BasicAuth(username, password=password)
        else:
            self.auth = None

    @staticmethod
    async def __raise_aptly_error(response):
        """
        Raises an AptlyError with the HTTP status, the request and the reply of aptly (its "error" field if the
        reply is JSON, else the text).
        """
        text = await response.text()
        try:
            reply = json.loads(text)
            if isinstance(reply, dict) and reply.get("error"):
                text = reply["error"]
        except ValueError:
            pass
        raise AptlyError(f"HTTP {response.status} {response.method} {response.url.path}: {text.strip()}", "")

    def __check_status_code(self, status_code):
        """
        Checks the given status_code, raises
        exception if status_code does not mean
        successful.


        Args:
            status_code (int): The status_code to be checked.

        Returns:
            bool: True if status_code means success, otherwise False.
        """
        if status_code in self.SUCCESS:
            return True
        if status_code in self.NOT_FOUND:
            return False
        if status_code in self.UNAUTHORIZED:
            return False
        if status_code in self.BAD_REQUEST:
            return False

    @staticmethod
    def get_aptly_names(base_mirror, base_mirror_version, repo, version, is_mirror=False):
        """
        Returns the name and the publish_name
        of the given base_mirror, repo and version
        combination.

        Args:
            base_mirror (str): The basemirror name
            repo (str): The repo name
            version (str): The version
            is_mirror (bool: True if mirror otherwise False

        Returns:
            name: The aptly repository name
            publish_name: The aptly publish name
        """
        if is_mirror:
            tag = "mirrors"
        else:
            tag = "repos"

        if base_mirror:
            name = "{}-{}-{}-{}".format(base_mirror, base_mirror_version, repo, version)
            publish_name = "{}_{}_{}_{}_{}".format(base_mirror, base_mirror_version, tag, repo, version)
        else:
            name = "{}-{}".format(repo, version)
            publish_name = "{}_{}".format(repo, version)

        return name, publish_name

    def __prepare_content(self, data, headers=None):
        if data is not None:
            try:
                data = json.dumps(data)
                if headers is None:
                    headers = {"Content-Type": "application/json"}
                else:
                    headers.update({"Content-Type": "application/json"})
            except TypeError:  # not json, use default
                pass
        return data, headers

    async def GET(self, apipath, params=None):
        async with aiohttp.ClientSession() as http:
            async with http.get(self.url + apipath, auth=self.auth, params=params) as resp:
                if not self.__check_status_code(resp.status):
                    await self.__raise_aptly_error(resp)
                return json.loads(await resp.text())

    async def POST(self, apipath, data=None):
        params = {"_async": "true"}
        data, headers = self.__prepare_content(data)
        async with aiohttp.ClientSession() as http:
            async with http.post(self.url + apipath, auth=self.auth, headers=headers, params=params, data=data) as resp:
                msg = await resp.text()
                try:
                    msg = json.loads(msg)
                except Exception:
                    pass
                if not self.__check_status_code(resp.status):
                    raise Exception(msg)
                return msg

    async def DELETE(self, apipath, headers=None, data=None):
        params = {"_async": "true"}
        data, headers = self.__prepare_content(data, headers)
        async with aiohttp.ClientSession() as http:
            async with http.delete(self.url + apipath, auth=self.auth, headers=headers, params=params, data=data) as resp:
                if not self.__check_status_code(resp.status):
                    await self.__raise_aptly_error(resp)
                return json.loads(await resp.text())

    async def PUT(self, apipath, data=None):
        params = {"_async": "true"}
        data, headers = self.__prepare_content(data)
        async with aiohttp.ClientSession() as http:
            async with http.put(self.url + apipath, auth=self.auth, headers=headers, params=params, data=data) as resp:
                if not self.__check_status_code(resp.status):
                    await self.__raise_aptly_error(resp)
                return json.loads(await resp.text())

    async def get_tasks(self):
        """
        Get aptly tasks.

        Returns:
            dict: task information

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        return await self.GET("/tasks")

    async def delete_task(self, task_id):
        """
        Deletes an aptly task by given task_id.

        Args:
            task_id(int): The task's id.

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        return await self.DELETE(f"/tasks/{task_id}")

    async def get_task_state(self, task_id):
        """
        Get state of a aptly task.

        Returns:
            dict: state information

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        return await self.GET(f"/tasks/{task_id}")

    async def gpg_add_key(self, **kwargs):
        """
        Add gpg key from a key-server or key url.

        Kwargs:
            key_server (str): The key server's name.
            keys (list): The key for this server.
            key_url (str): The armored key url.

        Args:
            **kwargs: Arbitary keyword arguments.

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        data = {"Keyring": "trustedkeys.gpg"}
        key_url = kwargs.get("key_url")
        keys = kwargs.get("keys", [])
        key_server = kwargs.get("key_server")

        if key_url:
            try:
                async with aiohttp.ClientSession() as http:
                    async with http.get(key_url) as resp:
                        if not resp.status == 200:
                            raise AptlyError("ConnectionError", "Could not download key")
                        data["GpgKeyArmor"] = await resp.text()
            except Exception:
                raise AptlyError("ConnectionError", "Could not download key: {}".format(key_url))
        else:
            data["Keyserver"] = key_server
            data["GpgKeyID"] = " ".join(keys)

        try:
            ret = await self.POST("/gpg/key", data=data)
        except Exception as exc:
            return False, str(exc)
        return True, ret

    async def mirror_create(self, mirror, version, base_mirror, base_mirror_version, url, mirror_distribution,
                            components, architectures, mirror_filter, download_sources=True,
                            download_udebs=True, download_installer=True, filter_with_deps=False,
                            skip_existing=False):
        """
        Creates a debian archive mirror.

        Args:
            FIXME: data (dict): Params for mirror creation.
            skip_existing (bool): do not create the aptly mirrors (one per component) that exist already,
                e.g. after a failed init that created only some of them, or after one was deleted.

        Returns:
            list: the names of the aptly mirrors created

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        name, _ = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)

        # for mirrors without components, use empty string for loop below
        if not components:
            components = [None]

        created = []
        for component in components:
            mirrorname = f"{name}-{component}" if component is not None else name
            if skip_existing and await self.mirror_exists(mirrorname):
                continue
            data = {
                "Name": mirrorname,
                "ArchiveURL": url,
                "Distribution": mirror_distribution,
                "Components": None if component is None else [component],
                "Architectures": architectures,
                "DownloadSources": download_sources,
                "DownloadUdebs": download_udebs,
                "DownloadInstaller": download_installer,
                "Filter": mirror_filter,
                "FilterWithDeps": bool(mirror_filter) and filter_with_deps,
                "SkipComponentCheck": False,
            }

            await self.POST("/mirrors", data=data)
            created.append(mirrorname)
        return created

    async def mirror_exists(self, name):
        """
        Checks if an aptly mirror exists, by name.

        Returns:
            bool: True if aptly has the mirror, False if aptly answers 404.

        Raises:
            AptlyError: on any other answer (e.g. 502 from a proxy, 401), so that an error is not taken for "missing".
        """
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.url}/mirrors/{quote(name, safe='')}", auth=self.auth) as resp:
                if resp.status in self.SUCCESS:
                    return True
                if resp.status == 404:
                    return False
                raise AptlyError(f"mirror lookup '{name}' failed: HTTP {resp.status}", await resp.text())

    async def mirror_update(self, base_mirror, base_mirror_version, mirror, version, components):
        """
        Creates a debian archive mirror.

        Args:
            mirror (str): The mirror's name.

        Returns:
            array of aptly task IDs

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        name, _ = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)

        tasks = []
        for component in components or [None]:  # a flat mirror has no components: one aptly mirror
            mirrorname = f"{name}-{component}" if component else name
            data = {
                "Name": mirrorname,
                "ForceUpdate": True,
                "SkipExistingPackages": True,
                "MaxTries": 7,
            }

            task = await self.PUT(f"/mirrors/{quote(mirrorname, safe='')}", data=data)
            tasks.append(task["ID"])
        return tasks

    async def mirror_dry_run(self, base_mirror, base_mirror_version, mirror, version, components):
        """
        Runs the update of the aptly mirrors (one per component) as dry run (DryRun, needs an aptly with dry run):
        aptly fetches the indexes and calculates the download queue, nothing is downloaded or changed.

        Returns:
            (packages, size): the number and size of the files to download, over all components

        Raises:
            AptlyError: a dry run task failed or returned no download totals
        """
        name, _ = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)

        tasks = {}
        for component in components or [None]:  # a flat mirror has no components: one aptly mirror
            mirrorname = f"{name}-{component}" if component else name
            data = {"Name": mirrorname, "ForceUpdate": True, "SkipExistingPackages": True, "DryRun": True}
            tasks[mirrorname] = (await self.PUT(f"/mirrors/{quote(mirrorname, safe='')}", data=data))["ID"]

        packages = size = 0
        for mirrorname, task_id in tasks.items():
            # the totals are in the detail of the task, wait_task deletes the task: poll its state here
            delay = self.TASK_POLL_FIRST
            while True:
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.TASK_POLL_MAX)
                state = (await self.get_task_state(task_id)).get("State")
                if state in (TaskState.SUCCESSFUL.value, TaskState.FAILED.value):
                    break
            detail = await self.GET(f"/tasks/{task_id}/detail")
            output = await self.GET(f"/tasks/{task_id}/output")
            await self.delete_task(task_id)
            if state != TaskState.SUCCESSFUL.value:
                raise AptlyError(f"dry run of mirror {mirrorname} failed", str(output))
            if not isinstance(detail, dict) or "TotalNumberOfPackages" not in detail:
                raise AptlyError(f"dry run of mirror {mirrorname}: no download totals (aptly without dry run?)",
                                 str(output))
            packages += detail["TotalNumberOfPackages"]
            size += detail.get("TotalDownloadSize", 0)
        return packages, size

    async def mirror_delete(self, base_mirror, base_mirror_version, mirror, version, mirror_distribution, components,
                            slash_workaround=False, log=None):
        """
        Delete a mirror from aptly and DB.

        Args:
            mirror (str): The mirror's name.
            version (str): The mirror's version.
            log: optional async function, gets the warnings for the build log

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        name, publish_name = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)

        async def warn(msg):
            logger.warning(msg)
            if log:
                await log("W: %s\n" % msg)

        # remove publish (may fail)
        try:
            dist = self.publish_dist_url(mirror_distribution, slash_workaround)
            task = await self.DELETE(f"/publish/{publish_name}/{dist}")
            await self.wait_task(task["ID"])
        except Exception:
            await warn("Error deleting mirror publish {} ({})".format(publish_name, mirror_distribution))

        # remove snapshots (may fail)
        try:
            await self.mirror_snapshot_delete(base_mirror, base_mirror_version, mirror, version, components)
        except Exception:
            await warn("Error deleting mirror snapshot {}/{}".format(publish_name, mirror_distribution))

        # remove mirrors
        if components:
            for component in components:
                try:
                    task = await self.DELETE(f"/mirrors/{quote(name + '-' + component, safe='')}")
                    await self.wait_task(task["ID"])
                except Exception:
                    await warn("Error deleting mirror {}/{} ({})".format(publish_name, mirror_distribution, component))
        else:  # flat mirror
            try:
                task = await self.DELETE(f"/mirrors/{quote(name, safe='')}")
                await self.wait_task(task["ID"])
            except Exception:
                await warn("Error deleting mirror {}/{}".format(publish_name, mirror_distribution))

        return True

    async def mirror_snapshot_delete(self, base_mirror, base_mirror_version, mirror, version, components):
        """
        Deletes a snapshot.

        Args:
            mirror (str): The mirror's name.
            version (str): The mirror's name.
            base_mirror (str): The mirror's base dist.
        """
        name, _ = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)

        if components:
            for component in components:
                task = await self.DELETE(f"/snapshots/{quote(name + '-' + component, safe='')}")
                await self.wait_task(task["ID"])
        else:
            task = await self.DELETE(f"/snapshots/{quote(name, safe='')}")
            await self.wait_task(task["ID"])
        return True

    @staticmethod
    def publish_dist_url(mirror_distribution, slash_workaround=False):
        """
        The distribution of a mirror publish point as aptly takes it in the url: '_' is '/' and '__' is '_'.
        """
        if slash_workaround:
            return mirror_distribution.replace("/", "_-").replace("_", "__")
        return mirror_distribution.replace("_", "__").replace("/", "_")

    async def mirror_publish_sources(self, base_mirror, base_mirror_version, mirror, version,
                                     mirror_distribution, slash_workaround=False):
        """
        The sources of the publish point of a mirror.

        Returns:
            list: [{"Component": ..., "Name": <snapshot>}, ...], None if the mirror is not published (404).

        Raises:
            AptlyError: on any other answer, so that an error is not taken for "not published".
        """
        _, publish_name = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)
        dist = self.publish_dist_url(mirror_distribution, slash_workaround)
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.url}/publish/{publish_name}/{dist}", auth=self.auth) as resp:
                if resp.status in self.SUCCESS:
                    return json.loads(await resp.text()).get("Sources") or []
                if resp.status == 404:
                    return None
                raise AptlyError(f"publish lookup '{publish_name}/{dist}' failed: HTTP {resp.status}", await resp.text())

    async def mirror_snapshot_as(self, mirrorname, snapshot_name):
        """
        Creates a snapshot with the given name from an aptly mirror.

        Returns:
            int: aptly task ID
        """
        task = await self.POST(f"/mirrors/{quote(mirrorname, safe='')}/snapshots", data={"Name": snapshot_name})
        return task["ID"]

    async def mirror_publish_switch(self, base_mirror, base_mirror_version, mirror, version,
                                    mirror_distribution, sources, slash_workaround=False):
        """
        Switches the publish point of a mirror to other snapshots (aptly publish update).

        Args:
            sources (list): [{"Component": ..., "Name": <snapshot>}, ...], all components of the publish point.

        Returns:
            int: aptly task ID
        """
        _, publish_name = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)
        dist = self.publish_dist_url(mirror_distribution, slash_workaround)
        data = {
            "Snapshots": sources,
            "Signing": {
                "Batch": True,
                "GpgKey": self.gpg_key,
                "PassphraseFile": self.PASSPHRASE_FILE,
            },
            "AcquireByHash": True,
        }
        task = await self.PUT(f"/publish/{publish_name}/{dist}", data=data)
        return task["ID"]

    async def mirror_snapshot(self, base_mirror, base_mirror_version, mirror, version, components):
        """
        Creates a snapshot from a debian archive mirror.

        Args:
            mirror (str): Name of the mirror to get snapshotted.

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """

        name, _ = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)
        tasks = []
        for component in components or [None]:  # a flat mirror has no components: one aptly mirror
            mirrorname = f"{name}-{component}" if component else name
            data = {"Name": mirrorname}
            task = await self.POST(f"/mirrors/{quote(mirrorname, safe='')}/snapshots", data=data)
            tasks.append(task["ID"])
        return tasks

    async def mirror_get_progress(self, task_id):
        """
        Get progress of an actively running update on aptly.

        Returns:
            dict: Pending download information

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        state = {"State": 3}  # fail in case of exception
        progress = {}
        for i in range(3):
            try:
                state = await self.GET(f"/tasks/{task_id}")
                progress = await self.GET(f"/tasks/{task_id}/detail")
                break
            except Exception:
                logger.warning("Error fetching mirror progress, retrying in 30s")
                await asyncio.sleep(30)
                continue

        if not progress:
            progress = {
                "TotalNumberOfPackages": 0,
                "TotalDownloadSize": 0,
                "RemainingNumberOfPackages": 0,
                "RemainingDownloadSize": 0,
            }
        state.update(progress)
        return state

    async def mirror_publish(self, base_mirror, base_mirror_version, mirror, version,
                             mirror_distribution, components, architectures, slash_workaround=False):
        """
        Publish a previously created snapshot from a debian archive mirror.

        Args:
            mirror (str): Name of the mirror-snapshot to get published.
            components (str): Name of components. (Only main accepted for now)
            slash_workaround (bool): Publish with '/' in the distribution replaced by '_-' (old format).

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        name, publish_name = self.get_aptly_names(base_mirror, base_mirror_version, mirror, version, is_mirror=True)
        data = {
            "Distribution": mirror_distribution.replace("/", "_-") if slash_workaround else mirror_distribution,
            "SourceKind": "snapshot",
            "Sources": [],
            "Architectures": architectures,
            "Signing": {
                "Batch": True,
                "GpgKey": self.gpg_key,
                "PassphraseFile": self.PASSPHRASE_FILE,
            },
            "AcquireByHash": True,
        }
        if components:
            for component in components:
                mirrorname = f"{name}-{component}" if component else name
                data["Sources"].append({"Component": component, "Name": mirrorname})
        else:  # flat mirrors
            data["Sources"].append({"Name": name})

        task = await self.POST(f"/publish/{publish_name}", data=data)
        return task["ID"]

    async def snapshot_create(self, repo_name, snapshot_name, package_refs=None):
        """
        Creates a complete snapshot of a repo or a snapshot with given package_refs.

        Args:
            name (str): Name of the snapshot.
            package_refs (list): Packages to create snapshot from.
                e.g. ["Pamd64 my-package 1.0.3 863efd9e94da9fbc"]
        """
        if package_refs:
            data = {"Name": snapshot_name, "PackageRefs": package_refs}
            task = await self.POST("/snapshots", data=data)
        else:
            data = {"Name": snapshot_name}
            task = await self.POST(f"/repos/{repo_name}/snapshots", data=data)
        return task["ID"]

    async def snapshot_delete(self, name):
        """
        Deletes a snapshot with the given name.

        Args:
            name (str): Name of the snapshot.

        Returns:
            int: Aptly's task id.
        """
        task = await self.DELETE(f"/snapshots/{quote(name, safe='')}")
        return task["ID"]

    async def snapshot_get(self):
        """
        Gets a list of all snapshots.

        Returns:
            list: List of snapshots
        """
        return await self.GET("/snapshots")

    async def snapshot_exists(self, name):
        """
        Checks if a snapshot exists, by name (one small request instead of the list of all snapshots).

        Returns:
            bool: True if aptly has the snapshot, False if aptly answers 404.

        Raises:
            AptlyError: on any other answer (e.g. 502 from a proxy, 401), so that an error is not taken for "missing".
        """
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.url}/snapshots/{quote(name, safe='')}", auth=self.auth) as resp:
                if resp.status in self.SUCCESS:
                    return True
                if resp.status == 404:
                    return False
                raise AptlyError(f"snapshot lookup '{name}' failed: HTTP {resp.status}", await resp.text())

    async def publish_exists(self, prefix, dist):
        """
        Checks if a publish point exists.

        Returns:
            bool: True if aptly has the publish point <prefix>/<dist>, False if aptly answers 404.

        Raises:
            AptlyError: on any other answer, so that an error is not taken for "not published".
        """
        async with aiohttp.ClientSession() as http:
            async with http.get(f"{self.url}/publish/{prefix}/{dist}", auth=self.auth) as resp:
                if resp.status in self.SUCCESS:
                    return True
                if resp.status == 404:
                    return False
                raise AptlyError(f"publish point lookup '{prefix}/{dist}' failed: HTTP {resp.status}", await resp.text())

    async def snapshot_publish(self, name, component, archs, dist, destination):
        """
        Publishes a snapshot.

        Args:
            name (str): Name of the snapshot to be published.
            component (str): Component to be published.
            archs (list): Archs to be published.
            dist (str): Distribution to be published.
            destination (str): Publish point destination name.
                e.g. jessie_8.8_repos_test_1
        """
        if not archs:
            logger.error("snapshot_publish: emtpy architectures")

        data = {
            "SourceKind": "snapshot",
            "Sources": [{"Name": name, "Component": component}],
            "Architectures": archs,
            "Distribution": dist,
            "Signing": {
                "Batch": True,
                "GpgKey": self.gpg_key,
                "PassphraseFile": self.PASSPHRASE_FILE,
            },
            "AcquireByHash": True,
        }

        task = await self.POST(f"/publish/{destination}", data=data)
        return task["ID"]

    async def snapshot_publish_update(self, name, component, dist, destination):
        """
        Publishes a snapshot.

        Args:
            name (str): Name of the snapshot to be published.
            component (str): Component to be published.
            dist (str): Distribution to be published.
            destination (str): Publish point destination name.
                e.g. jessie_8.8_repos_test_1
        """
        data = {
            "Snapshots": [{"Name": name, "Component": component}],
            "Signing": {
                "Batch": True,
                "GpgKey": self.gpg_key,
                "PassphraseFile": self.PASSPHRASE_FILE,
            },
            "AcquireByHash": True,
        }

        task = await self.PUT(f"/publish/{destination}/{dist}", data=data)
        return task["ID"]

    async def snapshot_rename(self, name, new_name):
        """
        Rename a snapshot

        Args:
            name (str): Original name
            new_name (str): New name
        """
        data = {"Name": new_name}
        task = await self.PUT(f"/snapshots/{quote(name, safe='')}", data=data)
        return task["ID"]

    async def repo_packages_get(self, repo_name, search=None):
        """
        Gets a list of all packages from a local repository.

        Args:
            repo_name (str): The repository's name.
                e.g. jessie-8.8-test-1

        Returns:
            list: List of package refs.
        """
        params = None
        if search:
            params = {"q": search}
        return await self.GET(f"/repos/{repo_name}/packages", params=params)

    async def repo_packages_delete(self, repo_name, package_refs):
        """
        Removes given packages from the given repository.

        Args:
            repo_name (str): The repository's name.
            package_refs (list): Packages to be removed.
        """
        data = {"PackageRefs": package_refs}
        headers = {"content-type": "application/json"}
        task = await self.DELETE(f"/repos/{repo_name}/packages", headers=headers, data=data)
        return task["ID"]

    async def repo_get(self):
        """
        Gets a list of all repositories.

        Returns:
            list: List of repos.
        """
        return await self.GET("/repos")

    async def repo_add(self, repo_name, files):
        """
        Adds the given files to a local aptly repository.

        Args:
            repo_name (str): The repository's name.
            files (list): List of file_paths to be added.

        Returns:
            int: The aptly task's id.

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        # FIXME: use secret
        upload_dir = str(uuid.uuid4())
        for filename in files:
            try:
                with open(filename, "rb") as _file:
                    uploadname = os.path.basename(filename)
                    data = aiohttp.FormData(quote_fields=False)
                    data.add_field('file', _file, filename=uploadname, content_type='application/octet-stream')
                    await self.POST(f"/files/{upload_dir}", data=data)
            except Exception as exc:
                logger.exception(exc)

        task = await self.POST(f"/repos/{repo_name}/file/{upload_dir}")
        return task["ID"], upload_dir

    async def repo_create(self, name):
        """
        Creates an aptly repository.

        Args:
            name (str): The repository's name.

        Returns:
            int: The id of the aptly task that creates the repository (the api runs
                asynchronously, wait for it with wait_task).

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        data = {"Name": name}
        task = await self.POST("/repos", data=data)
        return task["ID"]

    async def repo_delete(self, name):
        """
        Deletes an aptly repository.

        Args:
            name (str): The repository's name.

        Returns:
            bool: True if creation was successful, otherwise False.

        Raises:
            molior.aptly.errors.AptlyError: If a known error occurs while
                communicating with the aptly api.
        """
        task = await self.DELETE(f"/repos/{name}")
        return task["ID"]

    async def delete_directory(self, directory_name):
        """
        Deletes the given directory on the aptly server.

        Args:
            directory_name (str): The directory's name.
        """
        return await self.DELETE(f"/files/{directory_name}")

    async def publish_drop(self, publish_name, distribution):
        """
        Deletes a publish point.

        Args:
            base_mirror (str): Name of the basemirror in format 'distribution-version' (e.g. 'jessie-8.10').
            repo (str): Name of the repository
            version (str): Name of the repository version
            distribution (str): The publish point dist.

        Returns:
            list: List of publish points
        """
        task = await self.DELETE(f"/publish/{publish_name}/{distribution}")
        return task["ID"]

    async def cleanup(self, log=None):
        """
        aptly db cleanup: removes the packages not referenced by a repository, mirror or snapshot, and their files
        in the pool. It can run for hours on a large pool; aptly locks all its resources meanwhile, other aptly tasks
        wait until it ends.

        Args:
            log (coroutine function): optional, gets the progress and the output of aptly, line by line

        Returns:
            bool: True if the cleanup succeeded
        """
        task = await self.POST("/db/cleanup")

        task_id = task.get("ID")
        if task_id:
            if not await self.wait_task(task_id, poll_max=self.CLEANUP_POLL_MAX, log=log):
                logger.error("aptly: cleanup task failed")
                return False
        logger.info("aptly: cleanup succeeded")
        return True

    async def republish(self, dist, archs, repo_name, publish_name, publish_s3=None):
        snapshot_name = get_snapshot_name(publish_name, dist, temporary=False)
        snapshot_name_tmp = get_snapshot_name(publish_name, dist, temporary=True)

        logger.info(f"Republishing {snapshot_name}")

        # package_refs = await self.__get_packages(ci_build)
        # logger.warning("creating snapshot with name '%s' and the packages: '%s'", snapshot_name_tmp, str(package_refs))

        # look up only the tmp snapshot by name: the list of all snapshots took about 10 s per publish
        try:
            tmp_exists = await self.snapshot_exists(snapshot_name_tmp)
        except Exception as exc:
            logger.error("Error loading snapshots")
            logger.exception(exc)
            return

        if tmp_exists:
            # delete leftover tmp snapshot
            logger.warning("deleting existing tmp snapshot")
            try:
                task_id = await self.snapshot_delete(snapshot_name_tmp)
            except Exception:
                logger.error(f"Error deleting existing tmp snapshot, trying to republish non-tmp: {snapshot_name_tmp}")
            if not await self.wait_task(task_id):
                logger.warning("republishing non-tmp snapshot")
                task_id = await self.snapshot_publish_update(snapshot_name, "main", dist, publish_name)
                if not await self.wait_task(task_id):
                    logger.error(f"Error republishing non-tmp snapshot: {snapshot_name}")
                else:
                    logger.warning("retrying to delete tmp snapshot")
                    try:
                        task_id = await self.snapshot_delete(snapshot_name_tmp)
                    except Exception:
                        logger.error(f"Error deleting existing tmp snapshot after republish: {snapshot_name_tmp}")
                    if not await self.wait_task(task_id):
                        return False

        logger.info(f"Creating tmp snapshot {snapshot_name_tmp}")
        task_id = await self.snapshot_create(repo_name, snapshot_name_tmp)
        if not await self.wait_task(task_id):
            return False

        logger.debug("switching published snapshot at '%s' dist '%s' with new created snapshot '%s'",
                     publish_name,
                     dist,
                     snapshot_name_tmp)

        logger.info(f"Publishing tmp snapshot {snapshot_name_tmp}")
        task_id = await self.snapshot_publish_update(snapshot_name_tmp, "main", dist, publish_name)
        if not await self.wait_task(task_id):
            logger.error(f"Error publishing tmp snapshot {snapshot_name_tmp}")
            return False

        if publish_s3:
            logger.info(f"Publishing to S3 endpoint {publish_s3}")
            task_id = await self.snapshot_publish_update(snapshot_name_tmp, "main", dist, f"s3:{publish_s3}")
            if not await self.wait_task(task_id):
                logger.error(f"Error publishing tmp snapshot {snapshot_name_tmp}")

        logger.info(f"Deleting snapshot {snapshot_name}")
        try:
            task_id = await self.snapshot_delete(snapshot_name)
            if not await self.wait_task(task_id):
                logger.error(f"Error deleting snapshot {snapshot_name}")
        except Exception:
            logger.error(f"Error deleting snapshot {snapshot_name}")

        logger.info(f"Renaming tmp snapshot to {snapshot_name}")
        task_id = await self.snapshot_rename(snapshot_name_tmp, snapshot_name)
        if not await self.wait_task(task_id):
            logger.error(f"Erorr renaming tmp snapshot to {snapshot_name}")
            return False

        return True

    async def wait_task(self, task_id, poll_max=None, log=None):
        """
        Waits for an aptly task to finish.

        Args:
            task_id(int): The task's id.
            poll_max(float): longest wait between two polls in seconds (default TASK_POLL_MAX)
            log (coroutine function): optional, gets a line every TASK_LOG_INTERVAL seconds while the task runs, the
                failed polls and at the end the output of the aptly task

        Returns:
            bool: True if task was succesful, otherwise False.
        """
        if type(task_id) is not int:
            raise Exception("task_id '%s' must be int" % str(task_id))

        poll_max = poll_max or self.TASK_POLL_MAX
        loop = asyncio.get_event_loop()
        start = loop.time()
        next_log = start + self.TASK_LOG_INTERVAL
        failed_polls = 0

        # most tasks are done within a fraction of a second: poll early, then back off to poll_max
        delay = self.TASK_POLL_FIRST
        while True:
            await asyncio.sleep(delay)
            delay = min(delay * 2, poll_max)
            try:
                task_state = await self.get_task_state(task_id)
            except Exception as exc:
                failed_polls += 1
                msg = "state of aptly task %d not available (%d/%d): %s" % (
                    task_id, failed_polls, self.TASK_POLL_RETRIES, str(exc).splitlines()[0] if str(exc) else repr(exc))
                if failed_polls >= self.TASK_POLL_RETRIES:
                    logger.error(msg)
                    if log:
                        await log("E: %s, giving up (the task may still run on aptly)\n" % msg)
                    return False
                logger.warning(msg)
                if log:
                    await log("W: %s\n" % msg)
                delay = max(delay, self.TASK_RETRY_WAIT)
                continue
            failed_polls = 0

            state = task_state.get("State")
            if state in (TaskState.SUCCESSFUL.value, TaskState.FAILED.value):
                ok = state == TaskState.SUCCESSFUL.value
                output = None
                if log or not ok:
                    try:
                        output = await self.GET(f"/tasks/{task_id}/output")
                    except Exception as exc:
                        logger.warning("output of aptly task %d not available: %s", task_id, exc)
                if not ok:
                    logger.error(f"aptly task failed: {output}")
                if log:
                    for line in str(output or "").splitlines():
                        if line.strip():
                            await log("  %s\n" % line.strip())
                try:
                    await self.delete_task(task_id)
                except Exception as exc:
                    # the task has ended, its result counts
                    logger.warning("deleting aptly task %d failed: %s", task_id, exc)
                return ok

            if log and loop.time() >= next_log:
                next_log += self.TASK_LOG_INTERVAL
                await log("I: still running (%d min)\n" % ((loop.time() - start) // 60))

    async def version(self):
        """
        Gets aptly version.

        Returns:
            string: version
        """
        version = "unknown"
        async with aiohttp.ClientSession() as http:
            try:
                async with http.get(self.url + "/version", auth=self.auth) as resp:
                    if not self.__check_status_code(resp.status):
                        await self.__raise_aptly_error(resp)
                    data = json.loads(await resp.text())
                    version = data.get("Version", "unknown")
            except Exception as exc:
                logger.exception(exc)
        return version

    async def s3_endpoints(self):
        """
        Gets S# Endpoints.

        Returns:
            json: array of endpoints
        """
        s3_endpoints = []
        async with aiohttp.ClientSession() as http:
            try:
                async with http.get(self.url + "/s3", auth=self.auth) as resp:
                    if not self.__check_status_code(resp.status):
                        await self.__raise_aptly_error(resp)
                    s3_endpoints = json.loads(await resp.text())
            except Exception as exc:
                logger.exception(exc)
        return s3_endpoints


def get_aptly_connection():
    """
    Connects to aptly server and returns aptly
    object.

    Returns:
        AptlyApi: The connected aptly api instance.
    """
    cfg = Configuration()
    api_url = cfg.aptly.get("api_url")
    gpg_key = cfg.aptly.get("gpg_key")
    aptly_user = cfg.aptly.get("api_user")
    if not aptly_user:
        aptly_user = cfg.aptly.get("user")
    aptly_passwd = cfg.aptly.get("api_pass")
    if not aptly_passwd:
        aptly_passwd = cfg.aptly.get("pass")
    aptly = AptlyApi(api_url, gpg_key, username=aptly_user, password=aptly_passwd)
    return aptly


def get_snapshot_name(publish_name, dist, temporary=False):
    """
        Returns a aptly snapshot name

        Args:
            dist (str): The distribution to be used (stable, unstable)
            temporary (bool): use tempporary extension
    """
    return "{}-{}{}".format(publish_name, dist, "-tmp" if temporary else "")


def s3_publish_name(s3_endpoint, s3_path):
    """The aptly name of an S3 publish point (on aptly, the directory separator is _)."""
    return f"{s3_endpoint}:{s3_path.replace('/', '_')}"
