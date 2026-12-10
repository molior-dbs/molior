from .queues import enqueue_task, enqueue_aptly, enqueue_backend


class MoliorScheduler:
    """
    Entry point for all work queued in molior. Callers say what is to be done, the scheduler queues it for the
    worker that does it:
    - the task worker (molior.molior.worker.Worker): git, build preparation, build scheduling, build environments
    - the aptly worker (molior.molior.worker_aptly.AptlyWorker): publishing, repositories, mirrors, deletes, aborts
    - the backend worker (molior.molior.worker_backend.BackendWorker): build jobs and their outcome
    The arguments are the same as the task handler of the worker gets.
    """

    # task worker

    async def _task(self, name, args):
        await enqueue_task({name: args})

    async def clone(self, build_id, repo_id):
        await self._task("clone", [build_id, repo_id])

    async def build(self, build_id, repo_id, git_ref, ci_branch, targets, force_ci):
        await self._task("build", [build_id, repo_id, git_ref, ci_branch, targets, force_ci])

    async def build_latest(self, repo_id, build_id):
        await self._task("buildlatest", [repo_id, build_id])

    async def source_build(self, build_id):
        await self._task("src_build", [build_id])

    async def rebuild(self, build_id, oldstate, schedule=None):
        """
        schedule: False if the caller runs the scheduler itself once at the end (bulk retries),
        None or True to run the scheduler after the rebuild.
        """
        args = [build_id, oldstate]
        if schedule is not None:
            args.append(schedule)
        await self._task("rebuild", args)

    async def schedule(self):
        await self._task("schedule", [])

    async def buildenv(self, chroot_id, build_id, dist, name, version, arch, components, repo_url, mirror_keys):
        await self._task("buildenv", [chroot_id, build_id, dist, name, version, arch, components, repo_url,
                                      mirror_keys])

    async def merge_duplicate_repo(self, repository_id, duplicate_id):
        await self._task("merge_duplicate_repo", [repository_id, duplicate_id])

    async def delete_repo(self, repository_id):
        await self._task("delete_repo", [repository_id])

    async def repo_change_url(self, repository_id, url):
        await self._task("repo_change_url", [repository_id, url])

    # aptly worker

    async def _aptly(self, name, args):
        await enqueue_aptly({name: args})

    async def publish_source(self, build_id):
        await self._aptly("src_publish", [build_id])

    async def publish(self, build_id):
        await self._aptly("publish", [build_id])

    async def init_mirror(self, mirror_id, build_id=None):
        await self._aptly("init_mirror", [mirror_id, build_id] if build_id else [mirror_id])

    async def update_mirror(self, mirror_id, build_id=None):
        await self._aptly("update_mirror", [mirror_id, build_id] if build_id else [mirror_id])

    async def delete_mirror(self, mirror_id, build_id):
        await self._aptly("delete_mirror", [mirror_id, build_id])

    async def init_repository(self, basemirror_name, basemirror_version, project_name, project_version,
                              architectures, trigger_builds, build_id=None):
        """build_id: the build of a projectversion copy, trigger_builds are started after the init."""
        args = [basemirror_name, basemirror_version, project_name, project_version, architectures, trigger_builds]
        if build_id is not None:
            args.append(build_id)
        await self._aptly("init_repository", args)

    async def snapshot_repository(self, basemirror_name, basemirror_version, project_name, project_version,
                                  architectures, snapshot_name, projectversion_id, debbuild_ids):
        await self._aptly("snapshot_repository", [basemirror_name, basemirror_version, project_name, project_version,
                                                  architectures, snapshot_name, projectversion_id, debbuild_ids])

    async def delete_repository(self, projectversion_id, build_id):
        await self._aptly("delete_repository", [projectversion_id, build_id])

    async def delete_build(self, build_id):
        await self._aptly("delete_build", [build_id])

    async def abort(self, build_id, reason=None):
        """Aborts a top level build. reason: line for the build log, default: abort on user request."""
        await self._aptly("abort", [build_id, reason] if reason else [build_id])

    async def abort_projectversion(self, projectversion_id):
        await self._aptly("abort_projectversion", [projectversion_id])

    async def publish_s3(self, projectversion_id):
        await self._aptly("publish_s3", [projectversion_id])

    async def remove_s3(self, projectversion_id, s3_endpoint, s3_path):
        await self._aptly("remove_s3", [projectversion_id, s3_endpoint, s3_path])

    async def cleanup(self, dryrun=None, aptly_cleanup=None, user=None):
        """Without arguments: the weekly cleanup job (uses the cleanup settings). With them: a run started by a user."""
        if dryrun is None:
            await self._aptly("cleanup", [])
        else:
            await self._aptly("cleanup", {"dryrun": dryrun, "aptly_cleanup": aptly_cleanup, "user": user})

    # backend worker

    async def _backend(self, msg):
        await enqueue_backend(msg)

    async def start_build_job(self, build_id, token, build_version, apt_server, arch, arch_any_only,
                              distrelease_name, distrelease_version, project_dist, sourcename, project_name,
                              project_version, apt_urls, apt_keys, run_lintian, priority=0):
        """priority: builds with a higher priority get a build slot first (number of builds waiting for this one)"""
        await self._backend({"schedule": [build_id, token, build_version, apt_server, arch, arch_any_only,
                                          distrelease_name, distrelease_version, project_dist, sourcename,
                                          project_name, project_version, apt_urls, apt_keys, run_lintian,
                                          priority]})

    async def abort_build_job(self, build_id):
        await self._backend({"abort": build_id})

    async def build_started(self, build_id):
        await self._backend({"started": build_id})

    async def build_succeeded(self, build_id):
        await self._backend({"succeeded": build_id})

    async def build_failed(self, build_id):
        await self._backend({"failed": build_id})

    async def build_terminate(self, build_id):
        await self._backend({"terminate": build_id})


scheduler = MoliorScheduler()
