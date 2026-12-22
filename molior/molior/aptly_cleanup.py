"""
Retention of builds: the old versions of a source after the publish of a deb build, and the weekly cleanup.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from shutil import rmtree
from dataclasses import dataclass
from sqlalchemy import desc

from ..logger import logger
from ..tools import db2array
from ..aptly import get_aptly_connection, s3_publish_name
from .debianrepository import DebianRepository
from .aptly_queue import AptlyTask, executor
from .publisher import log_done
from .queues import buildlog

from ..model.database import Session
from ..model.build import Build
from ..model.buildtask import delete_buildtasks
from ..model.project import Project
from ..model.projectversion import ProjectVersion
from ..model.metadata import MetaData, maintenance_active


# deb build states that are not final yet
DEB_PENDING = ("new", "needs_build", "scheduled", "building", "needs_publish", "publishing")


DEB_FAILED = ("build_failed", "publish_failed")


RETENTION_MAX_VERSIONS = 10


def retention_old_versions(versions, keep):
    """
    Selects the old versions of a source in one projectversion.

    A version is successful if all its deb builds (all architectures) are successful. The newest `keep` successful
    versions are kept, and the versions newer than the oldest kept one. Of the older versions, a version with a deb
    build that is not finished is skipped.

    Args:
        versions: dict version -> deb builds of the version, newest version first
        keep: number of successful versions to keep

    Returns:
        list of the old versions, newest first
    """
    successful = 0
    old = []
    for version, debs in versions.items():
        if successful < keep:
            if all(deb.buildstate == "successful" for deb in debs):
                successful += 1
            continue
        if any(deb.buildstate in DEB_PENDING for deb in debs):
            continue
        old.append(version)
    return old


def group_versions(debbuilds):
    """dict version -> deb builds, in the order of debbuilds (newest first)"""
    versions = {}
    for deb in debbuilds:
        versions.setdefault(deb.version, []).append(deb)
    return versions


def retention_delete(debs):
    """
    Selects what to delete with the given deb builds.

    - The deb builds and their packages in the repository of their projectversion.
    - The source package from the repository of a projectversion, if no successful deb build of its source build is
      left in that projectversion. It stays published in the other projectversions.
    - The source build and its top build, if none of their children is left (a source build is shared by the
      projectversions it was built for).

    Returns:
        (build ids, packages): build ids in the order debs, sources, top builds (foreign key parent_id);
        packages: dict projectversion id -> [(name, version, suffix)]
    """
    remove_build_ids = []
    packages = {}
    sources = []
    for deb in debs:
        remove_build_ids.append(deb.id)
        for f in deb.debianpackages:
            packages.setdefault(deb.projectversion_id, []).append((f.name, deb.version, f.suffix))
        if deb.parent and deb.parent not in sources:
            sources.append(deb.parent)

    deleted = set(remove_build_ids)
    tops = []
    for src in sources:
        for pv_id in {deb.projectversion_id for deb in debs if deb.parent is src}:
            if not any(c.projectversion_id == pv_id and c.buildstate == "successful" and c.id not in deleted
                       for c in src.children):
                for f in src.debianpackages:
                    packages.setdefault(pv_id, []).append((f.name, src.version, "source"))
        if all(c.id in deleted for c in src.children):
            remove_build_ids.append(src.id)
            deleted.add(src.id)
            if src.parent and src.parent not in tops:
                tops.append(src.parent)
    for top in tops:
        if all(c.id in deleted for c in top.children):
            remove_build_ids.append(top.id)
    return remove_build_ids, packages


# versions deleted per cleanup run if the setting cleanup_max (admin page) is not set
CLEANUP_MAX_DEFAULT = 100


def cleanup_plan(session, now, cleanup_max):
    """
    Computes what a cleanup run deletes. The dry run logs this plan, a run executes it; both use the same object.

    Returns:
        dict:
            build_ids: the builds to delete (deb, source, top builds) of retention_delete
            packages: dict projectversion id -> [(name, version, suffix)] to remove from its repository
            deb_pvs: dict deb build id -> projectversion id
            lines: the plan for the build log: per projectversion the source versions with the source and binary
                   packages removed from the repository and the builds deleted, every build id once
    """
    units = weekly_cleanup_selection(session, now, cleanup_max)
    debs = [deb for unit in units for deb in unit[3]]
    build_ids, packages = retention_delete(debs)
    delete = set(build_ids)

    lines = ["I: %d version(s) to delete (at most %d per run)\n" % (len(units), cleanup_max)]
    shown = set()
    by_pv = {}
    for pv, sourcename, version, vdebs in units:
        by_pv.setdefault(pv.id, (pv, []))[1].append((sourcename, version, vdebs))
    for pv_id, (pv, entries) in sorted(by_pv.items(), key=lambda item: (item[1][0].project.name, item[1][0].name)):
        lines.append("%s/%s: %d version(s)\n" % (pv.project.name, pv.name, len(entries)))
        pkgs = set(packages.get(pv_id, []))
        for sourcename, version, vdebs in sorted(entries, key=lambda entry: (entry[0], entry[1])):
            ids = []
            for deb in vdebs:
                ids.append(deb.id)
                for parent in (deb.parent, deb.parent.parent if deb.parent else None):
                    if parent and parent.id in delete and parent.id not in shown and parent.id not in ids:
                        ids.append(parent.id)
            shown.update(ids)
            # only the packages of the builds of this line: sources with the same version in the projectversion
            # must not show each other's packages
            source, binaries = set(), set()
            for deb in vdebs:
                for f in deb.debianpackages:
                    (source if f.suffix == "source" else binaries).add(f.name)
                if deb.parent:
                    # the source package stays published while other deb builds of the source build are left
                    source.update(f.name for f in deb.parent.debianpackages
                                  if (f.name, deb.parent.version, "source") in pkgs)
            lines.append("  %s %s: source %s, binary %s, %s %s\n" % (
                sourcename, version, ", ".join(sorted(source)) or "-", ", ".join(sorted(binaries)) or "-",
                "build" if len(ids) == 1 else "builds", ", ".join("#%d" % build_id for build_id in sorted(ids))))
    return {"build_ids": build_ids, "packages": packages, "lines": lines,
            "deb_pvs": {deb.id: deb.projectversion_id for deb in debs}}


async def retention_cleanup(session, build, published=()):
    """
    Keeps the newest retention_successful_builds successful versions of the source of a deb build in its
    projectversion and selects the successful deb builds of the older versions for deletion. Failed deb builds are
    left to the weekly cleanup (retention_failed_builds).

    Runs in a publish batch (publisher.Publisher.retention_cleanup), before the republish, for the newest non-CI deb
    build of each source. The current version counts as successful only if all its deb builds in the projectversion
    are successful or published in the same batch (published: build ids), so the batch publishing the last
    architecture does the cleanup.

    Returns:
        (build ids, packages of the projectversion) to delete, see retention_delete
    """
    keep = build.projectversion.retention_successful_builds
    if not keep:
        return [], []

    siblings = [b for b in build.parent.children if b.projectversion_id == build.projectversion_id and b.id != build.id]
    if any(b.buildstate != "successful" and b.id not in published for b in siblings):
        return [], []

    past_debbuilds = session.query(Build).filter(
        Build.buildtype == "deb",
        Build.version != build.version,
        Build.is_ci.is_(False),
        Build.sourcename == build.sourcename,
        # different source repositories can build the same source name (None: uploaded builds)
        Build.sourcerepository_id == build.sourcerepository_id,
        Build.projectversion_id == build.projectversion_id).order_by(desc(Build.id)).all()

    versions = group_versions(past_debbuilds)
    old = retention_old_versions(versions, keep - 1)  # the current version is the newest successful one
    if len(old) > RETENTION_MAX_VERSIONS:
        logger.warning("retention: deleting %d of %d old versions", RETENTION_MAX_VERSIONS, len(old))
        old = old[-RETENTION_MAX_VERSIONS:]  # the oldest
    debs = [deb for version in old for deb in versions[version] if deb.buildstate == "successful"]
    if not debs:
        return [], []

    await buildlog(build.parent.parent.id, "I: retention: deleting %d old version(s): %s\n"
                   % (len(old), ", ".join(reversed(old))))
    build_ids, packages = retention_delete(debs)
    return build_ids, packages.get(build.projectversion_id, [])


def _ended_days_ago(build, now):
    end = build.endstamp
    if end is None:
        return None
    if end.tzinfo is None:  # SQLite returns naive datetimes
        end = end.replace(tzinfo=timezone.utc)
    return (now - end).total_seconds() / 86400


def weekly_cleanup_selection(session, now, cleanup_max):
    """
    Selects the deb builds the weekly cleanup deletes, in the unlocked projectversions that are not mirrors.

    - Successful deb builds of the versions older than the newest retention_successful_builds successful versions of
      each source (retention_old_versions). Only release builds; CI packages are removed by packages_ttl.
    - Failed deb builds that ended more than retention_failed_builds days ago, if no successful or unfinished deb build
      of their version is left (so that a version that failed in one architecture does not become successful).

    0 or empty retention settings delete nothing.

    Returns:
        list of (projectversion, sourcename, version, [deb builds]), the oldest versions first, at most cleanup_max
    """
    units = []
    projectversions = session.query(ProjectVersion).join(Project).filter(
        Project.is_mirror.is_(False), ProjectVersion.is_locked.is_(False)).all()
    for pv in projectversions:
        debbuilds = session.query(Build).filter(Build.buildtype == "deb", Build.projectversion_id == pv.id
                                                ).order_by(desc(Build.id)).all()
        sources = {}
        for deb in debbuilds:
            sources.setdefault((deb.sourcerepository_id, deb.sourcename, bool(deb.is_ci)), []).append(deb)
        for (_, sourcename, is_ci), debs in sources.items():
            versions = group_versions(debs)
            old = set()
            if not is_ci and pv.retention_successful_builds:
                old = set(retention_old_versions(versions, pv.retention_successful_builds))
            for version, vdebs in versions.items():
                delete = [d for d in vdebs if version in old and d.buildstate == "successful"]
                left = [d for d in vdebs if d not in delete and (d.buildstate == "successful" or d.buildstate in DEB_PENDING)]
                if not left and pv.retention_failed_builds:
                    for d in vdebs:
                        days = _ended_days_ago(d, now)
                        if d.buildstate in DEB_FAILED and days is not None and days > pv.retention_failed_builds:
                            delete.append(d)
                if delete:
                    units.append((vdebs[0].id, pv, sourcename, version, delete))
    units.sort(key=lambda u: u[0])
    return [u[1:] for u in units[:cleanup_max]]


@dataclass
class CleanupTask(AptlyTask):
    """
    The cleanup: deletes the old builds and their packages, then the aptly db cleanup. Runs alone. dryrun None: the
    weekly job (settings cleanup_active, cleanup_dryrun); else a run started on the admin page ("Cleanup Now", also
    when the weekly job is not active or in maintenance mode) by user, aptly_cleanup False: without aptly db cleanup.
    """

    dryrun: bool = None
    aptly_cleanup: bool = None
    user: str = None

    async def run(self):
        manual = self.dryrun is not None
        if manual:
            dryrun = self.dryrun is not False
        else:
            with Session() as session:
                # the weekly job does not run in maintenance mode, silently
                if maintenance_active(session):
                    return
                active = session.query(MetaData).filter_by(name="cleanup_active").first()
                if not active or active.value.lower() != "true":
                    logger.info("cleanup job disabled, skipping the run")
                    return

                # missing or anything but "false": dry run (safe default)
                dryrun = session.query(MetaData).filter_by(name="cleanup_dryrun").first()
                dryrun = not dryrun or dryrun.value.lower() != "false"

        if not dryrun:
            with Session() as session:
                mirrors = session.query(ProjectVersion).join(Project).filter(Project.is_mirror).all()
                for mirror in mirrors:
                    if mirror.mirror_state in ["updating", "publishing"]:
                        # FIXME: postpone if mirroring is active
                        logger.error("aptly cleanup: cannot start, mirroring is active for mirror with id %d", mirror.id)
                        return

        logger.info("aptly worker: running weekly cleanup%s", " (dry run)" if dryrun else "")
        with Session() as session:
            cleanup_build = Build(
                version=None,
                git_ref=None,
                ci_branch=None,
                is_ci=False,
                sourcename="Cleanup",
                buildstate="scheduled",
                buildtype="cleanup",
                title="Cleanup (dry run)" if dryrun else "Cleanup",
                sourcerepository=None,
                maintainer=None,
            )
            session.add(cleanup_build)
            await cleanup_build.build_added()
            await cleanup_build.set_building()
            session.commit()
            cleanup_build_id = cleanup_build.id

        async def log(msg):
            # every line with the time: the plan and the aptly db cleanup can take long
            now = datetime.now().strftime("%H:%M:%S")
            lines = msg.splitlines(keepends=True)
            await buildlog(cleanup_build_id, "".join("%s %s" % (now, line) if line.strip() else line for line in lines))

        async def finish(ok):
            with Session() as session:
                build = session.query(Build).filter(Build.id == cleanup_build_id).first()
                if ok:
                    await build.set_successful()
                else:
                    await build.set_failed()
                session.commit()
            await log_done(cleanup_build_id, no_header_newline=False)

        loop = asyncio.get_event_loop()
        if manual:
            await log("I: started on the admin page by %s\n" % self.user)
        if dryrun:
            await log("I: dry run: nothing is deleted, the log lists what a run would delete\n")

        with Session() as session:
            cleanup_max = CLEANUP_MAX_DEFAULT
            t = session.query(MetaData).filter_by(name="cleanup_max").first()
            if t:
                cleanup_max = int(t.value)
        await log("I: computing the cleanup plan (at most %d versions)\n" % cleanup_max)

        # the plan reads many builds: in a thread, the other requests of molior are not blocked meanwhile
        def plan():
            with Session() as session:
                return cleanup_plan(session, datetime.now(timezone.utc), cleanup_max)

        try:
            plan = await loop.run_in_executor(executor, plan)
        except Exception as exc:
            logger.exception(exc)
            await log("E: computing the cleanup plan failed: %s\n" % exc)
            await finish(False)
            return
        build_ids, packages, deb_pvs = plan["build_ids"], plan["packages"], plan["deb_pvs"]

        for line in plan["lines"]:
            await log(line)

        # a manual run may skip aptly db cleanup (the weekly job always runs it)
        aptly_cleanup = not manual or self.aptly_cleanup is not False

        if dryrun:
            await log("I: dry run: %d build(s) would be deleted\n" % len(build_ids))
            if aptly_cleanup:
                await log("I: dry run: a run would end with aptly db cleanup (can take hours, other aptly tasks wait "
                          "meanwhile)\n")
            else:
                await log("I: dry run: a run would skip aptly db cleanup\n")
            await finish(True)
            logger.info("aptly worker: weekly cleanup dry run done, %d build(s) would be deleted", len(build_ids))
            return

        # remove the packages from the repositories; if this fails for a projectversion, its builds are kept
        failed_pvs = set()
        for pv_id, pkgs in packages.items():
            with Session() as session:
                pv = session.query(ProjectVersion).filter(ProjectVersion.id == pv_id).first()
                pv_name = f"{pv.project.name}/{pv.name}"
                publish_s3 = None
                if pv.publish_s3:
                    publish_s3 = s3_publish_name(pv.s3_endpoint, pv.s3_path)
                repo = DebianRepository(pv.basemirror.project.name, pv.basemirror.name, pv.project.name, pv.name,
                                        db2array(pv.mirror_architectures), publish_s3=publish_s3)
            await log("I: %s: removing %d package(s)\n" % (pv_name, len(pkgs)))
            try:
                # an old projectversion can have its repository and snapshot on aptly but no publish point:
                # the republish would fail (404) on every run
                published = await repo.is_published()
                if not await repo.remove_packages(pkgs):
                    raise Exception("removing the packages failed")
                if not published:
                    await log("W: %s: not published on aptly, packages removed from the repository only\n" % pv_name)
                    if await repo.delete_tmp_snapshot():
                        await log("I: %s: deleted the temporary snapshot of a failed republish\n" % pv_name)
                elif not await repo.republish():
                    raise Exception("republishing failed")
            except Exception as exc:
                logger.exception(exc)
                failed_pvs.add(pv_id)
                await log("E: %s: %s, its builds are kept\n" % (pv_name, exc))

        def delete_builds():
            ids = build_ids
            with Session() as session:
                if failed_pvs:
                    debs = session.query(Build).filter(Build.id.in_(
                        [deb_id for deb_id, pv_id in deb_pvs.items() if pv_id not in failed_pvs])).all()
                    ids, _ = retention_delete(debs)
                for build_id in ids:
                    build = session.query(Build).filter(Build.id == build_id).first()
                    if not build:
                        continue
                    build.debianpackages = []
                    delete_buildtasks(session, build.id)
                    session.delete(build)
                session.commit()
            # after the commit: a failed delete keeps the builds with their logs
            for build_id in ids:
                rmtree("/var/lib/molior/buildout/%d" % build_id, ignore_errors=True)
            return ids

        try:
            build_ids = await loop.run_in_executor(executor, delete_builds)
            await log("I: deleted %d build(s)\n" % len(build_ids))
        except Exception as exc:
            logger.exception(exc)
            await log("E: deleting the builds failed: %s\n" % exc)
            failed_pvs.add(None)

        if not aptly_cleanup:
            await log("I: aptly db cleanup skipped (started without it), the files of the removed packages stay in "
                      "the aptly pool until the next aptly db cleanup\n")
            await finish(not failed_pvs)
            logger.info("aptly worker: cleanup done without aptly db cleanup, %d build(s) deleted", len(build_ids))
            return

        # after the deletes: removes the files that are not used any more from the aptly pool
        await log("I: aptly db cleanup started at %s, it can take hours: publishing, mirror updates and the other "
                  "aptly tasks wait until it ends\n" % datetime.now(timezone.utc).strftime("%H:%M:%S UTC"))
        start = time.monotonic()
        try:
            ok = await get_aptly_connection().cleanup(log=log)
        except Exception as exc:
            logger.exception(exc)
            await log("E: aptly db cleanup failed: %s\n" % exc)
            ok = False
        duration = timedelta(seconds=int(time.monotonic() - start))
        if ok:
            await log("I: aptly db cleanup done after %s\n" % duration)
        else:
            await log("E: aptly db cleanup failed after %s\n" % duration)
            failed_pvs.add(None)

        await finish(not failed_pvs)
        logger.info("aptly worker: weekly cleanup done, %d build(s) deleted", len(build_ids))
