"""
Re-release of the out of date builds of a projectversion: by hand (POST /api2/project/{p}/{v}/rerelease) and
automatically after the mirror updates (projectversion option auto_rerelease).

The automatic re-release runs when the option is turned on, and at the end of every update of a mirror (successful,
failed or already up to date): for each projectversion using the mirror (as base mirror or dependency, also through
other projectversions) with the option on, not locked, when none of its mirrors is updating any more. So several
mirrors updated one after the other (base, security, updates) give one re-release, after the last one. Not time based.
Also at molior startup (an update that ended while molior was down, or a hook lost by the restart), and when a
re-release build is published while its deb build was flagged outdated (a mirror switched during the build: the
re-release of that mirror update was skipped, as the re-release was still running). No loop: a re-release is only
outdated when a mirror was updated during its build.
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


def rerelease_pending(session, projectversion, repo):
    """True if a re-release build of the repository into the projectversion has not ended yet."""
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


def create_rerelease_builds(session, projectversion, requested_by):
    """
    Creates the top builds of a re-release of the out of date builds of the projectversion (rerelease_candidates):
    per repository the latest release as <version>+u<N> and the latest CI build after it as a new CI build, each from
    the exact commit of the build. A repository whose re-release has not ended yet is skipped. The caller commits,
    notifies (build_added) and runs the pickup. Returns (builds, candidates).
    """
    builds = []
    candidates = rerelease_list(session, projectversion)
    for candidate in candidates:
        if candidate["skipped"]:
            continue
        repo = candidate["repository"]
        is_ci = candidate["is_ci"]
        build = Build(
            version=None, git_ref=candidate["commit"], ci_branch=candidate.get("ci_branch"), is_ci=is_ci,
            sourcename=repo.name, buildstate="new", buildtype="build", title="Molior Build", sourcerepository=repo,
            maintainer=None, targets=array2db([f"{projectversion.project.name}/{projectversion.name}"]),
            force_ci=is_ci, force_release=not is_ci, force_version=candidate["force_version"],
            requested_by=requested_by,
        )
        session.add(build)
        # one INSERT per build: SQLAlchemy sends several rows of one flush as one INSERT with VARCHAR parameters,
        # which PostgreSQL refuses for the array columns (build.targets is varchar[])
        session.flush()
        builds.append(build)
    return builds, candidates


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


async def _start(builds):
    for build in builds:
        await build.build_added()
    if builds:
        from .scheduler import scheduler
        await scheduler.pickup()  # prepares them when the repositories are ready


def _rerelease_projectversion(session, pv):
    """Creates the re-release builds of the projectversion if none of its mirrors is updating. Commits."""
    busy = mirrors_updating(session, pv)
    if busy:
        logger.info("auto re-release: %s: waits for the mirror update of %s", pv.fullname, ", ".join(busy))
        return []
    builds, _ = create_rerelease_builds(session, pv, AUTO_REQUESTER)
    session.commit()
    if builds:
        logger.info("auto re-release: %s: re-releasing %d out of date build(s)", pv.fullname, len(builds))
    return builds


async def auto_rerelease(session, mirror_id):
    """
    Called at the end of an update of the mirror: re-releases the out of date builds of the projectversions using
    it with auto_rerelease on, once none of their mirrors is updating. Not in maintenance mode. Logs to the server
    log (the build log of the mirror update is closed). Returns the number of builds started.
    """
    if maintenance_active(session):
        return 0
    started = []
    for pv in auto_rerelease_projectversions(session, mirror_id):
        if not pv.project.is_mirror:
            started.extend(_rerelease_projectversion(session, pv))
    await _start(started)
    return len(started)


async def auto_rerelease_enabled(session, pv):
    """
    The option auto_rerelease was turned on: re-releases the out of date builds of the projectversion now (not
    locked, not in maintenance mode, none of its mirrors updating; else the end of the next mirror update does it).
    Returns the number of builds started.
    """
    if pv.is_locked or pv.project.is_mirror or maintenance_active(session):
        return 0
    builds = _rerelease_projectversion(session, pv)
    await _start(builds)
    return len(builds)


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
    projectversions with auto_rerelease on whose mirrors are not updating (the end of the update does the others).
    Not in maintenance mode. Errors are logged.
    """
    from ..model.database import Session
    try:
        with Session() as session:
            if maintenance_active(session):
                return 0
            started = []
            for pv in auto_rerelease_all_projectversions(session):
                started.extend(_rerelease_projectversion(session, pv))
            await _start(started)
            return len(started)
    except Exception as exc:
        logger.exception(exc)
        logger.error("auto re-release at startup failed: %s", exc)
        return 0


async def auto_rerelease_after_build(projectversion_id):
    """
    A deb build of a re-release (top build with force_version) was published while flagged outdated (a mirror
    switched during the build): re-releases the projectversion again once the re-release has ended (auto_rerelease
    on). The re-release of the mirror update was skipped while it ran (rerelease_pending). Errors are logged.
    """
    from ..model.database import Session
    try:
        with Session() as session:
            pv = session.query(ProjectVersion).filter(ProjectVersion.id == projectversion_id).first()
            if pv and pv.auto_rerelease and not pv.is_deleted:
                await auto_rerelease_enabled(session, pv)
    except Exception as exc:
        logger.exception(exc)
        logger.error("auto re-release after a re-release build in projectversion %d failed: %s",
                     projectversion_id, exc)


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
