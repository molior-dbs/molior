"""
Re-release of the out of date builds of a projectversion: by hand (POST /api2/project/{p}/{v}/rerelease) and
automatically after the mirror updates (projectversion option auto_rerelease).

A re-release runs as one round: the build rerelease_projectversion (title Re-release Projectversion) is created with
the top builds of the round (build.rerelease_id), its log tells what is re-released and why. It is building while a top
build of the round runs. Only one round per projectversion: while a round runs, no other one starts (the manual
re-release is refused, the automatic one waits). The end of the round (the last top build ended, successful or failed)
is found by finish_rounds (mirror watchdog, every minute), which starts the next round of the builds outdated by then
(auto_rerelease on). So the mirror updates during a round give one more round, after it.

The automatic re-release runs when the option is turned on, and at the end of every update of a mirror (successful,
failed or already up to date): for each projectversion using the mirror (as base mirror or dependency, also through
other projectversions) with the option on, not locked, when none of its mirrors is updating any more. So several
mirrors updated one after the other (base, security, updates) give one re-release, after the last one. Not time based.
Also at molior startup (an update that ended while molior was down, or a hook lost by the restart). No loop: a round is
only outdated when a mirror was updated during it.
"""
from sqlalchemy import text

from ..logger import logger
from ..model.build import Build
from ..model.metadata import maintenance_active
from ..model.projectversion import ProjectVersion, get_projectversion_deps
from ..tools import array2db, db2array
from .versions import rerelease_candidates

AUTO_REQUESTER = "auto-rerelease"

# a mirror build in these states is queued or running: the mirror is updating
MIRROR_BUILD_RUNNING = ("new", "scheduled", "building", "needs_publish", "publishing")
# a top build in these states has not ended: its repository is not re-released again
TOP_BUILD_RUNNING = ("new", "needs_build", "scheduled", "building", "needs_publish", "publishing")
# a re-release build (rerelease_projectversion) in these states: its round runs
ROUND_RUNNING = ("new", "building")


def running_round(session, projectversion):
    """The re-release build of the running round of the projectversion, or None."""
    return session.query(Build).filter(Build.buildtype == "rerelease_projectversion",
                                       Build.projectversion_id == projectversion.id,
                                       Build.buildstate.in_(ROUND_RUNNING)).first()


def rerelease_pending(session, projectversion, repo):
    """
    True if a re-release build of the repository into the projectversion has not ended yet (also the ones started
    before the rounds existed, without rerelease_id).
    """
    # build.targets is varchar[] in the database (a String in the model): compared here, not in SQL
    target = f"{projectversion.project.name}/{projectversion.name}"
    builds = session.query(Build).filter(Build.buildtype == "build",
                                         Build.sourcerepository_id == repo.id,
                                         Build.force_version.isnot(None),
                                         Build.buildstate.in_(TOP_BUILD_RUNNING)).all()
    return any(target in db2array(build.targets) for build in builds)


def rerelease_list(session, projectversion):
    """rerelease_candidates, a repository whose re-release has not ended yet is skipped."""
    candidates = rerelease_candidates(session, projectversion)
    for candidate in candidates:
        if not candidate["skipped"] and rerelease_pending(session, projectversion, candidate["repository"]):
            candidate["skipped"] = "a re-release is running"
    return candidates


def outdated_architectures(session, projectversion, candidate):
    """The outdated deb builds of the candidate's version in the projectversion, as "arch (id)" texts."""
    builds = session.query(Build).filter(Build.buildtype == "deb", Build.projectversion_id == projectversion.id,
                                         Build.sourcerepository_id == candidate["repository"].id,
                                         Build.version == candidate["version"], Build.outdated.is_(True)) \
                                 .order_by(Build.id).all()
    return [f"{build.architecture} ({build.id})" for build in builds]


class RoundRunning(Exception):
    """A re-release round of the projectversion runs (the re-release build)."""

    def __init__(self, build):
        super().__init__(f"re-release {build.id} is running")
        self.build = build


def create_rerelease_builds(session, projectversion, requested_by):
    """
    Creates a re-release round of the out of date builds of the projectversion (rerelease_candidates): the re-release
    build and the top builds, per repository the latest release as <version>+u<N> and the latest CI build after it as
    a new CI build, each from the exact commit of the build. A repository whose re-release has not ended yet is
    skipped. Nothing is created without a build to start. Raises RoundRunning while a round runs. The caller commits
    and calls start_round. Returns (re-release build or None, top builds, candidates, why: the outdated deb builds per
    top build).
    """
    running = running_round(session, projectversion)
    if running:
        raise RoundRunning(running)
    candidates = rerelease_list(session, projectversion)
    todo = [candidate for candidate in candidates if not candidate["skipped"]]
    if not todo:
        return None, [], candidates, {}
    rerelease = Build(
        version=None, git_ref=None, ci_branch=None, is_ci=False, sourcename="Re-release", buildstate="new",
        buildtype="rerelease_projectversion", title="Re-release Projectversion", sourcerepository=None,
        maintainer=None, projectversion=projectversion, requested_by=requested_by,
    )
    session.add(rerelease)
    session.flush()
    builds = []
    why = {}
    for candidate in todo:
        repo = candidate["repository"]
        is_ci = candidate["is_ci"]
        build = Build(
            version=None, git_ref=candidate["commit"], ci_branch=candidate.get("ci_branch"), is_ci=is_ci,
            sourcename=repo.name, buildstate="new", buildtype="build", title="Molior Build", sourcerepository=repo,
            maintainer=None, targets=array2db([f"{projectversion.project.name}/{projectversion.name}"]),
            force_ci=is_ci, force_release=not is_ci, force_version=candidate["force_version"],
            requested_by=requested_by, rerelease_id=rerelease.id,
        )
        session.add(build)
        # one INSERT per build: SQLAlchemy sends several rows of one flush as one INSERT with VARCHAR parameters,
        # which PostgreSQL refuses for the array columns (build.targets is varchar[])
        session.flush()
        builds.append(build)
        why[build.id] = outdated_architectures(session, projectversion, candidate)
    return rerelease, builds, candidates, why


async def start_round(session, rerelease, builds, candidates, why, reason):
    """
    After the commit of create_rerelease_builds: the log of the re-release build (why, what), the notifications and
    the pickup of the top builds. The re-release build is building until finish_rounds ends it.
    """
    if not rerelease:
        return
    await rerelease.build_added()
    lines = [f"I: re-release of {rerelease.projectversion.fullname}: {reason}\n",
             f"I: requested by: {rerelease.requested_by}\n"]
    for build, candidate in zip(builds, [c for c in candidates if not c["skipped"]]):
        kind = "CI build" if candidate["is_ci"] else "release"
        lines.append(f"I: {build.sourcename} {candidate['version']} -> {candidate['new_version']} ({kind}, commit "
                     f"{candidate['commit']}): build {build.id}, outdated: {', '.join(why.get(build.id, [])) or '-'}\n")
    for candidate in candidates:
        if candidate["skipped"]:
            lines.append(f"W: {candidate['sourcename']} {candidate['version']}: skipped: {candidate['skipped']}\n")
    await rerelease.log("".join(lines))
    await rerelease.set_building()
    session.commit()
    for build in builds:
        await build.build_added()
    from .scheduler import scheduler
    await scheduler.pickup()  # prepares them when the repositories are ready


def mirrors_updating(session, projectversion):
    """The names of the mirrors of the projectversion (base mirror and dependencies, recursive) that are updating."""
    ids = {dep_id for dep_id, _ in get_projectversion_deps(projectversion.id, session)}
    if projectversion.basemirror_id:
        ids.add(projectversion.basemirror_id)
    if not ids:
        return []
    mirrors = session.query(ProjectVersion).filter(ProjectVersion.id.in_(ids)).all()
    busy = {m.id for m in mirrors if m.project.is_mirror and m.mirror_state in ("updating", "publishing")}
    running = session.query(Build.projectversion_id).filter(Build.buildtype == "mirror",
                                                            Build.projectversion_id.in_(ids),
                                                            Build.buildstate.in_(MIRROR_BUILD_RUNNING)).all()
    busy.update(row[0] for row in running)
    return sorted(m.fullname for m in mirrors if m.id in busy and m.project.is_mirror)


def auto_rerelease_projectversions(session, mirror_id):
    """The projectversions using the mirror (directly or through other projectversions) with auto_rerelease on."""
    rows = session.execute(text("""
        WITH RECURSIVE affected(id) AS (
            SELECT projectversion_id FROM projectversiondependency WHERE dependency_id = :mirror_id
            UNION
            SELECT id FROM projectversion WHERE basemirror_id = :mirror_id
            UNION
            SELECT d.projectversion_id FROM projectversiondependency d JOIN affected a ON d.dependency_id = a.id
        )
        SELECT id FROM projectversion
        WHERE id IN (SELECT id FROM affected) AND auto_rerelease IS true AND is_locked IS NOT true
          AND is_deleted IS NOT true
    """), {"mirror_id": mirror_id})
    ids = [row[0] for row in rows]
    return session.query(ProjectVersion).filter(ProjectVersion.id.in_(ids)).order_by(ProjectVersion.id).all() \
        if ids else []


def _rerelease_projectversion(session, pv):
    """
    Creates a re-release round of the projectversion if no round runs and none of its mirrors is updating. Commits.
    Returns the arguments of start_round, or None.
    """
    running = running_round(session, pv)
    if running:
        logger.info("auto re-release: %s: waits for the end of re-release %d", pv.fullname, running.id)
        return None
    busy = mirrors_updating(session, pv)
    if busy:
        logger.info("auto re-release: %s: waits for the mirror update of %s", pv.fullname, ", ".join(busy))
        return None
    rerelease, builds, candidates, why = create_rerelease_builds(session, pv, AUTO_REQUESTER)
    session.commit()
    if not rerelease:
        return None
    logger.info("auto re-release: %s: re-release %d of %d out of date build(s)", pv.fullname, rerelease.id,
                len(builds))
    return rerelease, builds, candidates, why


async def auto_rerelease(session, mirror_id):
    """
    Called at the end of an update of the mirror: re-releases the out of date builds of the projectversions using
    it with auto_rerelease on, once none of their mirrors is updating and no round runs. Not in maintenance mode. Logs
    to the server log (the build log of the mirror update is closed). Returns the number of top builds started.
    """
    if maintenance_active(session):
        return 0
    mirror = session.query(ProjectVersion).filter(ProjectVersion.id == mirror_id).first()
    reason = f"update of mirror {mirror.fullname}" if mirror else "mirror update"
    started = 0
    for pv in auto_rerelease_projectversions(session, mirror_id):
        if not pv.project.is_mirror:
            started += await _start(session, _rerelease_projectversion(session, pv), reason)
    return started


async def _start(session, round_args, reason):
    if not round_args:
        return 0
    await start_round(session, *round_args, reason)
    return len(round_args[1])


async def auto_rerelease_enabled(session, pv):
    """
    The option auto_rerelease was turned on: re-releases the out of date builds of the projectversion now (not
    locked, not in maintenance mode, none of its mirrors updating, no round running; else the end of the next mirror
    update or of the round does it). Returns the number of top builds started.
    """
    if pv.is_locked or pv.project.is_mirror or maintenance_active(session):
        return 0
    return await _start(session, _rerelease_projectversion(session, pv), "option auto re-release turned on")


def auto_rerelease_all_projectversions(session):
    """The projectversions with auto_rerelease on, not locked, not deleted, not mirrors."""
    return [pv for pv in session.query(ProjectVersion).filter(ProjectVersion.auto_rerelease.is_(True),
                                                              ProjectVersion.is_locked.isnot(True),
                                                              ProjectVersion.is_deleted.isnot(True))
                                                      .order_by(ProjectVersion.id).all()
            if not pv.project.is_mirror]


async def auto_rerelease_startup():
    """
    At molior startup (after the mirror updates are continued): re-releases the out of date builds of all
    projectversions with auto_rerelease on whose mirrors are not updating and without a running round (the end of the
    update or of the round does the others). Not in maintenance mode. Errors are logged.
    """
    from ..model.database import Session
    try:
        with Session() as session:
            if maintenance_active(session):
                return 0
            started = 0
            for pv in auto_rerelease_all_projectversions(session):
                started += await _start(session, _rerelease_projectversion(session, pv), "molior startup")
            return started
    except Exception as exc:
        logger.exception(exc)
        logger.error("auto re-release at startup failed: %s", exc)
        return 0


async def finish_round(session, rerelease):
    """
    Ends the round of the re-release build if none of its top builds runs: logs their results, successful if all are
    successful, else failed. Commits. Returns True if the round has ended.
    """
    builds = session.query(Build).filter(Build.rerelease_id == rerelease.id).order_by(Build.id).all()
    if any(build.buildstate in TOP_BUILD_RUNNING for build in builds):
        return False
    failed = [build for build in builds if build.buildstate != "successful"]
    lines = [f"I: build {build.id} {build.sourcename} {build.force_version}: {build.buildstate}\n" for build in builds]
    lines.append(f"I: {len(builds) - len(failed)} of {len(builds)} build(s) successful\n")
    await rerelease.log("".join(lines))
    if failed:
        await rerelease.set_failed()
    else:
        await rerelease.set_successful()
    await rerelease.logtitle("Done", no_footer_newline=True, no_header_newline=False)
    await rerelease.logdone()
    session.commit()
    logger.info("re-release %d of %s ended: %d of %d build(s) successful", rerelease.id,
                rerelease.projectversion.fullname, len(builds) - len(failed), len(builds))
    return True


async def finish_rounds():
    """
    Ends the rounds whose top builds have all ended (also after a restart) and starts the next round of the builds
    outdated by then (auto_rerelease on; not locked, not in maintenance mode, none of its mirrors updating: else the end
    of the mirror update does it). Called by the mirror watchdog every minute. Errors are logged.
    """
    from ..model.database import Session
    try:
        with Session() as session:
            rounds = session.query(Build).filter(Build.buildtype == "rerelease_projectversion",
                                                 Build.buildstate.in_(ROUND_RUNNING)).order_by(Build.id).all()
            for rerelease in rounds:
                if not await finish_round(session, rerelease):
                    continue
                pv = rerelease.projectversion
                if pv and pv.auto_rerelease and not pv.is_locked and not pv.is_deleted and \
                        not maintenance_active(session):
                    await _start(session, _rerelease_projectversion(session, pv), f"end of re-release {rerelease.id}")
    except Exception as exc:
        logger.exception(exc)
        logger.error("ending the re-release rounds failed: %s", exc)


async def auto_rerelease_after_mirror(mirror_id):
    """
    The end of an update of the mirror (published, failed or already up to date):
    auto_rerelease in its own session. Errors are logged, the mirror update is not affected.
    """
    from ..model.database import Session
    try:
        with Session() as session:
            await auto_rerelease(session, mirror_id)
    except Exception as exc:
        logger.exception(exc)
        logger.error("auto re-release after the update of mirror %d failed: %s", mirror_id, exc)
