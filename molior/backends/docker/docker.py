import asyncio
import shlex

from launchy import Launchy
from contextlib import suppress

from ...logger import logger
from ...molior.configuration import Configuration
from ...molior.queues import enqueue_buildtask, dequeue_buildtask, buildlog
from ...molior.scheduler import scheduler
from ...model.build import clear_outdated


class DockerBackend:

    def __init__(self, _):
        self.queue_amd64 = asyncio.Queue(1)
        self.queue_arm64 = asyncio.Queue(1)

        self.scheduler = {}
        cfg = Configuration("/etc/molior/backend-docker.yml")
        if not cfg:
            logger.error("docker-backend: config file not found: /etc/molior/backend-docker.yml")
        else:
            for arch in ["amd64", "arm64"]:
                self.scheduler[arch] = []
                builder = cfg.builder.get(arch)
                internal_apt_sources = False
                parallel = 1
                if builder:
                    parallel = builder.get("parallel", 1)
                    internal_apt_sources = builder.get("internal_apt_sources", False)
                logger.info(f"docker backend: starting {parallel} {arch} tasks (internal apt source: {internal_apt_sources})")
                for i in range(parallel):
                    self.scheduler[arch].append(asyncio.create_task(self.consumer(arch, internal_apt_sources)))

    async def build(self, build_id, token, build_version, apt_server, arch, arch_any_only, distrelease_name, distrelease_version,
                    project_dist, sourcename, project_name, project_version, apt_urls, apt_keys, run_lintian,
                    priority=0):
        task_id = "build_%d" % build_id
        if arch == "i386" or arch == "amd64":
            queue_arch = "amd64"
        elif arch == "armhf" or arch == "arm64":
            queue_arch = "arm64"
        else:
            logger.error("backend: invalid build architecture '%s'", arch)
            return False
        await enqueue_buildtask(queue_arch, {"build_id": build_id,
                                             "token": token,
                                             "version": build_version,
                                             "apt_server": apt_server,
                                             "architecture": arch,
                                             "arch_any_only": arch_any_only,
                                             "distrelease": distrelease_name,
                                             "distversion": distrelease_version,
                                             "project_dist": project_dist,
                                             "repository_name": sourcename,
                                             "project": project_name,
                                             "projectversion": project_version,
                                             "apt_urls": apt_urls,
                                             "apt_keys": apt_keys,
                                             "task_id": task_id,
                                             "run_lintian": run_lintian}, priority)

    async def abort(self, build_id):
        logger.error(f"aborting build {build_id}: NOT IMPLEMENTED")

    def get_nodes_info(self):
        return []

    async def stop(self):
        logger.info("stopping docker backend")
        for arch in ["amd64", "arm64"]:
            for sched in self.scheduler[arch]:
                sched.cancel()
                with suppress(asyncio.CancelledError):
                    await sched

    async def consumer(self, queue_arch, internal_apt_sources):
        up = True
        while up:
            try:
                task = await dequeue_buildtask(queue_arch)
                if task is None:
                    break

                build_id = task["build_id"]
                arch = task['architecture']
                await scheduler.build_started(build_id)

                await buildlog(build_id, "\x1b[36m\x1b[1mPulling build container ...\x1b[0m\n")

                server_url = Configuration().server.get("url")
                cfg = Configuration("/etc/molior/backend-docker.yml")
                if not cfg:
                    logger.error("docker-backend: config file not found: /etc/molior/backend-docker.yml")
                    continue

                registry = cfg.registry.get("server")
                remote_cmd = ""
                builder = cfg.builder.get(arch)
                if builder:
                    remote_cmd = builder.get("remote_cmd")

                if remote_cmd:
                    await buildlog(build_id, f"running docker via {remote_cmd}\n")

                clear_outdated(build_id)  # the container gets the current mirrors (aptly_mirror.finalize_mirror)
                cmd = shlex.split(remote_cmd)
                cmd.extend([
                    "unbuffer",
                    "docker", "run", "-t", "--rm",
                    "--add-host=host.docker.internal:host-gateway",
                    "-e", f"BUILD_ID={task['build_id']}",
                    "-e", f"BUILD_TOKEN={task['token']}",
                    "-e", f"PLATFORM={task['distrelease']}",
                    "-e", f"PLATFORM_VERSION={task['distversion']}",
                    "-e", f"ARCH={arch}",
                    "-e", f"ARCH_ANY_ONLY={task['arch_any_only']}",
                    "-e", f"REPO_NAME={task['repository_name']}",
                    "-e", f"VERSION={task['version']}",
                    "-e", f"PROJECT_DIST={task['project_dist']}",
                    "-e", f"PROJECT={task['project']}",
                    "-e", f"PROJECTVERSION={task['projectversion']}",
                    "-e", f"APT_SERVER={task['apt_server']}",
                    "-e", f"APT_SOURCES_INTERNAL={1 if internal_apt_sources else 0}",
                    "-e", f"APT_KEYS={' '.join(task['apt_keys'])}",
                    "-e", f"RUN_LINTIAN={task['run_lintian']}",
                    "-e", f"MOLIOR_SERVER={server_url}",
                    f"{registry}/molior/{task['distrelease']}-{arch}:{task['distversion']}",
                    "/app/docker-build",
                    ])

                has_output = False

                async def outh(line):
                    nonlocal has_output
                    has_output = True
                    await buildlog(build_id, line)

                pull_cmd = shlex.split(remote_cmd)
                pull_cmd.extend(
                        shlex.split(f"unbuffer docker pull {registry}/molior/{task['distrelease']}-{arch}:{task['distversion']}"))
                process = Launchy(pull_cmd, out_handler=outh, err_handler=outh, buffered=False)
                await process.launch()
                ret = await process.wait()

                if not ret == 0 and not has_output:
                    await buildlog(build_id, "E: error pulling docker build image "
                                   f"{registry}/molior/{task['distrelease']}-{arch}:{task['distversion']}")
                    await scheduler.build_failed(build_id)

                else:
                    await buildlog(build_id, "\n")

                    process = Launchy(cmd, out_handler=outh, err_handler=outh, buffered=False)
                    await process.launch()
                    ret = await process.wait()

                    if not ret == 0:
                        await buildlog(build_id, f"E: error running docker command {shlex.join(cmd)}\n")
                        await scheduler.build_failed(build_id)
                    else:
                        await scheduler.build_succeeded(build_id)

                await buildlog(build_id, None)  # signal end of logs

            except Exception as exc:
                logger.exception(exc)

            await asyncio.sleep(1)

        logger.info("scheduler %s task terminated", queue_arch)
