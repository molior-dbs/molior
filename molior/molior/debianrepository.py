from datetime import datetime, timedelta

from ..logger import logger
from ..aptly import get_aptly_connection, get_snapshot_name
from .configuration import Configuration


class DebianRepository:
    """
    Represents a remote debian repository.
    """

    DISTS = ["stable", "unstable"]
    # Time to live for ci packages in days
    CI_PACKAGES_TTL = 7
    DATETIME_FORMAT = "%Y%m%d%H%M%S"

    def __init__(self, basemirror_name, basemirror_version, project_name, project_version, archs, publish_s3=None):
        self.basemirror_name = basemirror_name
        self.basemirror_version = basemirror_version
        self.project_name = project_name
        self.project_version = project_version
        self.archs = archs
        self.publish_s3 = publish_s3

        self.aptly = get_aptly_connection()
        ci_cfg = Configuration().ci_builds
        ci_ttl = ci_cfg.get("packages_ttl") if ci_cfg else None
        self.__ci_packages_ttl = ci_ttl if ci_ttl else self.CI_PACKAGES_TTL

    @property
    def publish_name(self):
        """
        Returns the publish name/string of the
        debian repository.

        Examples:
            jessie_8.8_repos_test_1
            stretch_9.2_repos_test_2
        """

        return "{}_{}_repos_{}_{}".format(self.basemirror_name, self.basemirror_version, self.project_name, self.project_version)

    @property
    def name(self):
        """
        Returns the name of the debian repository.

        Examples:
            jessie-8.8-test-1
            stretch-9.2-test-2
        """
        return "{}-{}-{}-{}".format(self.basemirror_name, self.basemirror_version, self.project_name, self.project_version)

    async def init(self):
        """
        Creates stable and unstable snapshots and publish points
        if they don't already exist.
        """
        logger.debug("init repository called for '%s'", self.name)
        snapshots = await self.aptly.snapshot_get()
        repos = await self.aptly.repo_get()

        for dist in self.DISTS:
            repo_name = self.name + "-%s" % dist
            for repo in repos:
                if repo.get("Name") == repo_name:
                    logger.error("aptly repo '%s' already exists", repo_name)
                    return False
            snapshot_name = get_snapshot_name(self.publish_name, dist)
            for snapshot in snapshots:
                if snapshot.get("Name") == snapshot_name:
                    logger.error("publish point for '%s' already exists", snapshot_name)
                    return False

        for dist in self.DISTS:
            repo_name = self.name + "-%s" % dist
            logger.info("creating repository '%s'", repo_name)
            task_id = await self.aptly.repo_create(repo_name)
            if not await self.aptly.wait_task(task_id):
                raise Exception(f"aptly: creating repository '{repo_name}' failed")

            snapshot_name = get_snapshot_name(self.publish_name, dist)

            logger.debug("creating empty snapshot: '%s'", snapshot_name)

            # package_refs = await self.__get_packages(dist == "unstable")
            task_id = await self.aptly.snapshot_create(repo_name, snapshot_name)
            if not await self.aptly.wait_task(task_id):
                raise Exception(f"aptly: creating snapshot '{snapshot_name}' failed")

            # Add source and all archs per default
            archs = self.archs + ["source", "all"]

            logger.debug("publishing snapshot: '%s' archs: '%s'", snapshot_name, str(archs))
            task_id = await self.aptly.snapshot_publish(snapshot_name, "main", archs, dist, self.publish_name)
            if not await self.aptly.wait_task(task_id):
                raise Exception(f"aptly: publishing snapshot '{snapshot_name}' failed")
        return True

    async def snapshot(self, snapshot_version, packages):
        """
        Create a snapshot of a reporitory with latest builds.
        """
        dist = "stable"
        repo_name = self.name + "-%s" % dist
        publish_name = "{}_{}_repos_{}_{}".format(self.basemirror_name, self.basemirror_version,
                                                  self.project_name, snapshot_version)
        snapshot_name = "{}-{}".format(publish_name, dist)

        logger.info("creating release snapshot: '%s'", snapshot_name)

        package_refs = []
        for package in packages:
            pkgs = await self.aptly.repo_packages_get(repo_name, "%s (= %s) {%s}" % (package[0],   # package name
                                                                                     package[1],   # version
                                                                                     package[2]))  # arch or "source"
            package_refs += pkgs

        task_id = await self.aptly.snapshot_create(repo_name, snapshot_name, package_refs)
        await self.aptly.wait_task(task_id)

        archs = self.archs
        archs.extend(["source", "all"])
        task_id = await self.aptly.snapshot_publish(snapshot_name, "main", archs, dist, publish_name)
        await self.aptly.wait_task(task_id)

    async def delete(self, log=None):
        """
        Delete a repository including publish point amd snapshots

        Args:
            log: optional async function, gets the steps and warnings for the build log
        """
        async def warn(msg):
            logger.warning(msg)
            if log:
                await log("W: %s\n" % msg)

        for dist in self.DISTS:
            repo_name = self.name + "-%s" % dist
            if log:
                await log("I: removing %s from aptly (publish point, snapshot, repo)\n" % repo_name)
            _, publish_name = self.aptly.get_aptly_names(self.basemirror_name, self.basemirror_version,
                                                         self.project_name, self.project_version)
            try:
                task_id = await self.aptly.publish_drop(publish_name, dist)
                await self.aptly.wait_task(task_id)
            except Exception:
                await warn("Error deleting publish point of repo '%s'" % repo_name)

            if dist == "stable" and self.publish_s3:
                logger.info(f"Deleting S3 endpoint {self.publish_s3}")
                if log:
                    await log(f"I: removing the S3 publish point {self.publish_s3}\n")
                aptly = get_aptly_connection()
                try:
                    task_id = await self.aptly.publish_drop(f"s3:{self.publish_s3}", "stable")
                    if not await aptly.wait_task(task_id):
                        await warn(f"Error deleting S3 endpoint {self.publish_s3}")
                except Exception:
                    await warn(f"Error deleting S3 endpoint {self.publish_s3}")

            snapshot_name = get_snapshot_name(self.publish_name, dist)
            try:
                task_id = await self.aptly.snapshot_delete(snapshot_name)
                await self.aptly.wait_task(task_id)
            except Exception:
                await warn("Error deleting snapshot '%s'" % snapshot_name)

            # delete leftover tmp snapshot
            snapshot_name = get_snapshot_name(self.publish_name, dist, temporary=True)
            try:
                task_id = await self.aptly.snapshot_delete(snapshot_name)
                await self.aptly.wait_task(task_id)
            except Exception:
                pass

            try:
                task_id = await self.aptly.repo_delete(repo_name)
                await self.aptly.wait_task(task_id)
            except Exception:
                await warn("Error deleting repo '%s'" % repo_name)

    # FIXME obosolete
    async def __remove_old_packages(self, packages):
        """
        Removes all packages that are older than <today> - <timetolive>
        from the debian repo.

        Args:
            packages (list): List of package refs.
                e.g. ['Pi386 hooks-test 1.0.3+git20171128085843-57121d3 c36ac']

        Returns:
            list: List of packages.
        """
        now = datetime.now()
        delete_date = now - timedelta(days=self.__ci_packages_ttl)

        old_packages = []
        for pkg in packages:
            if "+git" not in pkg:
                continue
            gitpart = pkg.split("+git")[1]
            if "-" in gitpart:
                dt_str = gitpart.split("-")[0]
            else:
                dt_str = gitpart.split(".")[0]
            timestamp = datetime.strptime(dt_str, self.DATETIME_FORMAT)
            if timestamp < delete_date:
                old_packages.append(pkg)

        if not old_packages:
            return packages

        repo_name = self.name + "-unstable"
        try:
            for old_package in old_packages[:1]:
                logger.info("removing old package from aptly: '%s'", old_package)
                task_id = await self.aptly.repo_packages_delete(repo_name, [old_package])
                ret = await self.aptly.wait_task(task_id)
                if not ret:
                    logger.error("Error deleting package: %s (task %d)", old_package, task_id)
        except Exception as exc:
            logger.exception(exc)

        return list(set(packages) - set(old_packages))

    async def add_packages(self, files, ci_build=False):
        """
        Adds the given files/packages to the debian repository,
        creates a new snapshot and publishes the snapshot.

        Args:
            files (list): List of filepaths to the package files.
            ci_build (bool): Packages will be pushed to the unstable
                publish point if set to True.
        """

        if not files:
            logger.error("add_packages: empty file list")
            return False

        dist = "unstable" if ci_build else "stable"
        repo_name = self.name + "-%s" % dist
        task_id, upload_dir = await self.aptly.repo_add(repo_name, files)

        logger.debug("repo add returned aptly task id '%s' and upload dir '%s'", task_id, upload_dir)
        logger.debug("waiting for repo add task with id '%s' to finish", task_id)

        ret = await self.aptly.wait_task(task_id)
        if not ret:
            logger.error("add_packages: error uploading packages")
            return False

        logger.debug("repo add task with id '%s' has finished", task_id)
        logger.debug("deleting temporary upload dir: '%s'", upload_dir)

        await self.aptly.delete_directory(upload_dir)
        return True

    async def remove_packages(self, remove_packages, ci_build=False):
        if not remove_packages:
            # nothing to remove (every publish without retention work), not an error
            return True
        delete_files = []
        repo_name = self.name + "-stable"
        # convert remove_packages to delete_files
        for package in remove_packages:
            # logger.error("delete %s %s" % (repo_name, pkgname))
            pkg = await self.aptly.repo_packages_get(repo_name, "%s (= %s) {%s}" % (package[0],   # package name
                                                                                    package[1],   # version
                                                                                    package[2]))  # arch
            delete_files.extend(pkg)

        if not delete_files:
            # the packages are not in the repository (anymore)
            return True

        task_id = await self.aptly.repo_packages_delete(repo_name, delete_files)
        if not await self.aptly.wait_task(task_id):
            logger.error("remove_packages: error removing packages from %s", repo_name)
            return False

        return True

    async def is_published(self, ci_build=False):
        """True if the publish point of the repository exists on aptly (an old projectversion can have none)."""
        return await self.aptly.publish_exists(self.publish_name, "unstable" if ci_build else "stable")

    async def delete_tmp_snapshot(self, ci_build=False):
        """Deletes the temporary snapshot of a republish that failed, if there is one. Returns True if deleted."""
        snapshot_name = get_snapshot_name(self.publish_name, "unstable" if ci_build else "stable", temporary=True)
        if not await self.aptly.snapshot_exists(snapshot_name):
            return False
        return await self.aptly.wait_task(await self.aptly.snapshot_delete(snapshot_name))

    async def republish(self, ci_build=False):
        dist = "unstable" if ci_build else "stable"
        repo_name = self.name + "-%s" % dist
        return await self.aptly.republish(dist, self.archs, repo_name, self.publish_name, publish_s3=self.publish_s3)
