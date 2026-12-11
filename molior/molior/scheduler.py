from .queues import enqueue_task, enqueue_aptly, enqueue_backend


class MoliorScheduler:
    """
    Entry point for all work queued in molior. Callers say what is to be done, the scheduler queues a task for the
    worker that does it (the task classes and their run() are in the worker modules):
    - the task worker (molior.molior.worker.Worker): git, build preparation, build scheduling, build environments
    - the aptly worker (molior.molior.worker_aptly.AptlyWorker): publishing, repositories, mirrors, deletes, aborts;
      the tasks are in aptly_mirror, aptly_projectversion, aptly_build and aptly_cleanup
    - the backend worker (molior.molior.worker_backend.BackendWorker): build jobs and their outcome
    The task classes are imported when they are queued: the worker modules import this module.
    """

    # task worker

    def __init__(self):
        self.pickup_queued = False  # a PickupTask is in the task queue (and has not started yet)
        # top builds whose preparation found a running build of the same version (RETRY): the pickup skips them until
        # it is queued by something else (a build ended or was created), else they would be prepared again at once
        self.retry_wait = set()

    async def clone(self, build_id, repo_id):
        from .worker import CloneTask
        await enqueue_task(CloneTask(build_id, repo_id))

    async def pickup(self, clear_retry=True):
        """
        Starts the work waiting in the database (source builds, top builds, build environments, see pickup.py).
        One PickupTask is queued at most: it reads the database when it runs.
        clear_retry: False after a preparation that has to wait for a running build of the same version (RETRY),
        it is not prepared again before something else happened.
        """
        from .worker import PickupTask
        if clear_retry:
            self.retry_wait.clear()
        if self.pickup_queued:
            return
        self.pickup_queued = True
        await enqueue_task(PickupTask())

    async def rebuild(self, build_id, oldstate, schedule=True):
        """schedule: False if the caller runs the scheduler itself once at the end (bulk retries)."""
        from .worker import RebuildTask
        await enqueue_task(RebuildTask(build_id, oldstate, schedule))

    async def schedule(self):
        from .worker import ScheduleTask
        await enqueue_task(ScheduleTask())

    async def merge_duplicate_repo(self, repository_id, duplicate_id):
        from .worker import MergeDuplicateRepoTask
        await enqueue_task(MergeDuplicateRepoTask(repository_id, duplicate_id))

    async def delete_repo(self, repository_id):
        from .worker import DeleteRepoTask
        await enqueue_task(DeleteRepoTask(repository_id))

    async def repo_change_url(self, repository_id, url):
        from .worker import RepoChangeUrlTask
        await enqueue_task(RepoChangeUrlTask(repository_id, url))

    # aptly worker

    async def publish(self, build_id):
        """The publish of a source or deb build."""
        from .publisher import PublishTask
        await enqueue_aptly(PublishTask(build_id))

    async def init_mirror(self, mirror_id, build_id=None):
        from .aptly_mirror import InitMirrorTask
        await enqueue_aptly(InitMirrorTask(mirror_id, build_id))

    async def update_mirror(self, mirror_id, build_id=None):
        from .aptly_mirror import UpdateMirrorTask
        await enqueue_aptly(UpdateMirrorTask(mirror_id, build_id))

    async def delete_mirror(self, mirror_id, build_id):
        from .aptly_mirror import DeleteMirrorTask
        await enqueue_aptly(DeleteMirrorTask(mirror_id, build_id))

    async def init_repository(self, basemirror_name, basemirror_version, project_name, project_version,
                              architectures, trigger_builds, build_id=None):
        """build_id: the build of a projectversion copy, trigger_builds are started after the init."""
        from .aptly_projectversion import InitRepositoryTask
        await enqueue_aptly(InitRepositoryTask(basemirror_name, basemirror_version, project_name, project_version,
                                               architectures, trigger_builds, build_id))

    async def snapshot_repository(self, basemirror_name, basemirror_version, project_name, project_version,
                                  architectures, snapshot_name, projectversion_id, debbuild_ids):
        from .aptly_projectversion import SnapshotRepositoryTask
        await enqueue_aptly(SnapshotRepositoryTask(basemirror_name, basemirror_version, project_name, project_version,
                                                   architectures, snapshot_name, projectversion_id, debbuild_ids))

    async def delete_repository(self, projectversion_id, build_id):
        from .aptly_projectversion import DeleteRepositoryTask
        await enqueue_aptly(DeleteRepositoryTask(projectversion_id, build_id))

    async def delete_build(self, build_id):
        from .aptly_build import DeleteBuildTask
        await enqueue_aptly(DeleteBuildTask(build_id))

    async def abort(self, build_id, reason=None):
        """Aborts a top level build. reason: line for the build log, default: abort on user request."""
        from .aptly_build import AbortTask
        await enqueue_aptly(AbortTask(build_id, reason))

    async def abort_projectversion(self, projectversion_id):
        from .aptly_build import AbortProjectversionTask
        await enqueue_aptly(AbortProjectversionTask(projectversion_id))

    async def publish_s3(self, projectversion_id):
        from .aptly_projectversion import PublishS3Task
        await enqueue_aptly(PublishS3Task(projectversion_id))

    async def remove_s3(self, projectversion_id, s3_endpoint, s3_path):
        from .aptly_projectversion import RemoveS3Task
        await enqueue_aptly(RemoveS3Task(projectversion_id, s3_endpoint, s3_path))

    async def cleanup(self, dryrun=None, aptly_cleanup=None, user=None):
        """Without arguments: the weekly cleanup job (uses the cleanup settings). With them: a run started by a user."""
        from .aptly_cleanup import CleanupTask
        await enqueue_aptly(CleanupTask(dryrun, aptly_cleanup, user))

    # backend worker

    async def start_build_job(self, build_id, token, build_version, apt_server, arch, arch_any_only,
                              distrelease_name, distrelease_version, project_dist, sourcename, project_name,
                              project_version, apt_urls, apt_keys, run_lintian, priority=0):
        """priority: builds with a higher priority get a build slot first (number of builds waiting for this one)"""
        from .worker_backend import StartBuildJobTask
        await enqueue_backend(StartBuildJobTask(build_id, token, build_version, apt_server, arch, arch_any_only,
                                                distrelease_name, distrelease_version, project_dist, sourcename,
                                                project_name, project_version, apt_urls, apt_keys, run_lintian,
                                                priority))

    async def abort_build_job(self, build_id):
        from .worker_backend import AbortBuildJobTask
        await enqueue_backend(AbortBuildJobTask(build_id))

    async def build_started(self, build_id):
        from .worker_backend import BuildStartedTask
        await enqueue_backend(BuildStartedTask(build_id))

    async def build_succeeded(self, build_id):
        from .worker_backend import BuildOutcomeTask
        await enqueue_backend(BuildOutcomeTask(build_id, True))

    async def build_failed(self, build_id):
        from .worker_backend import BuildOutcomeTask
        await enqueue_backend(BuildOutcomeTask(build_id, False))

    async def build_terminate(self, build_id):
        from .worker_backend import BuildTerminateTask
        await enqueue_backend(BuildTerminateTask(build_id))

    async def build_logging_done(self, build_id):
        from .worker_backend import LoggingDoneTask
        await enqueue_backend(LoggingDoneTask(build_id))


scheduler = MoliorScheduler()
