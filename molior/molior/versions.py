"""
Prevents building older versions: a build (release or CI) of a version lower than the latest release deb build of the
same source in a projectversion is refused, also if that build failed. CI builds do not count as the latest build, so
a release of a version after its CI builds is allowed. A CI build without a given version is based on the latest
release if debian/changelog is lower (ci_base_version), so it is newer than the release.
"""
import asyncio
import re

from sqlalchemy import or_

from ..model.build import Build
from ..tools import db2array


async def version_lower(version, other):
    """True if the Debian version version is lower than other (dpkg --compare-versions)."""
    process = await asyncio.create_subprocess_exec("dpkg", "--compare-versions", version, "lt", other,
                                                   stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
    return await process.wait() == 0


def latest_release_build(session, projectversion_id, sourcerepository_id=None, sourcename=None,
                         exclude_parent_id=None):
    """
    Returns the latest release deb build (by id, any state) of a source in a projectversion, or None.

    The source is the source repository; uploaded builds have none and are matched by the source name.
    exclude_parent_id: the deb builds of this source build are skipped (the upload in progress).
    """
    query = session.query(Build).filter(Build.buildtype == "deb",
                                        Build.is_ci.isnot(True),
                                        Build.projectversion_id == projectversion_id)
    if sourcerepository_id is not None:
        query = query.filter(Build.sourcerepository_id == sourcerepository_id)
    else:
        query = query.filter(Build.sourcename == sourcename)
    if exclude_parent_id is not None:
        query = query.filter(or_(Build.parent_id.is_(None), Build.parent_id != exclude_parent_id))
    return query.order_by(Build.id.desc()).first()


def latest_failed_builds(session, projectversion_id):
    """
    The failed builds of a projectversion to retry: (deb builds, source builds). Per source repository only the ones
    of its latest top build (by id) with a deb or source build in the projectversion: older failed builds of the
    repository are not built again. Deb builds without a repository (uploads) are all kept. Deb builds of a source
    build which is not built are left out (the retry of the source build builds them).
    """
    def in_pv(build):
        return str(projectversion_id) in [str(p) for p in db2array(build.projectversions)]

    def top_id(build):
        if build.buildtype == "source":
            return build.parent_id
        return build.parent.parent_id if build.parent else None

    failed = ["build_failed", "publish_failed"]
    debs = session.query(Build).filter(Build.projectversion_id == projectversion_id,
                                       Build.buildtype == "deb",
                                       Build.buildstate.in_(failed),
                                       Build.is_deleted.isnot(True)).all()
    sources = [b for b in session.query(Build).filter(Build.buildtype == "source",
                                                      Build.buildstate.in_(failed),
                                                      Build.is_deleted.isnot(True)).all() if in_pv(b)]

    repo_ids = {b.sourcerepository_id for b in debs + sources if b.sourcerepository_id is not None}
    latest = {}  # repository id -> id of its latest top build with a deb or source build in the projectversion
    if repo_ids:
        newer = session.query(Build).filter(Build.buildtype == "deb",
                                            Build.projectversion_id == projectversion_id,
                                            Build.sourcerepository_id.in_(repo_ids),
                                            Build.is_deleted.isnot(True)).all()
        newer += [b for b in session.query(Build).filter(Build.buildtype == "source",
                                                         Build.sourcerepository_id.in_(repo_ids),
                                                         Build.is_deleted.isnot(True)).all() if in_pv(b)]
        for build in newer:
            top = top_id(build)
            if top and top > latest.get(build.sourcerepository_id, 0):
                latest[build.sourcerepository_id] = top

    def is_latest(build):
        return build.sourcerepository_id is None or top_id(build) == latest.get(build.sourcerepository_id)

    # a deb build of a source build which is not built: the retry of the source build builds it (its publish)
    debs = [b for b in debs if b.parent and b.parent.buildstate == "successful"]
    return [b for b in debs if is_latest(b)], [b for b in sources if is_latest(b)]


def latest_release_version(session, projectversion_id, sourcerepository_id=None, sourcename=None,
                           exclude_parent_id=None):
    """Returns the version of the latest release deb build of a source in a projectversion (latest_release_build)."""
    previous = latest_release_build(session, projectversion_id, sourcerepository_id=sourcerepository_id,
                                    sourcename=sourcename, exclude_parent_id=exclude_parent_id)
    return previous.version if previous else None


async def older_version(session, version, projectversion_id, sourcerepository_id=None, sourcename=None,
                        exclude_parent_id=None):
    """Returns the existing higher version if a release build of version is refused, else None."""
    existing = latest_release_version(session, projectversion_id, sourcerepository_id=sourcerepository_id,
                                      sourcename=sourcename, exclude_parent_id=exclude_parent_id)
    if existing and version and await version_lower(version, existing):
        return existing
    return None


async def ci_base_version(session, version, projectversion_ids, sourcerepository_id):
    """
    The version a CI build adds its suffix to: version (debian/changelog), or the highest latest release build of the
    source in the projectversions if that is higher (a branch with an older debian/changelog after a release), so the
    CI build (<base>+git...) is newer than the latest release in all of them.
    """
    base = version
    for projectversion_id in projectversion_ids:
        existing = latest_release_version(session, projectversion_id, sourcerepository_id=sourcerepository_id)
        if existing and await version_lower(base, existing):
            base = existing
    return base


RERELEASE_SUFFIX = re.compile(r"\+u([0-9]+)$")
CI_SUFFIX = re.compile(r"\+git[0-9]{14}\.[0-9a-f]+$")
COMMIT_HASH = re.compile(r"^[0-9a-f]{40}$")


def rerelease_version(version, taken):
    """
    The version of a re-release of version: version with the suffix +u<N>, N one higher than the highest N of
    version+u<N> in taken (the versions of all builds of the source: source packages are unique), also of their CI
    builds (version+u<N>+git...). A re-release of a re-release counts on from the original version (1.0+u1 ->
    1.0+u2). Sorts after the version and before the next one (1.0 < 1.0+u1 < 1.0.1, 1.0-1 < 1.0-1+u1 < 1.0-1.1 <
    1.0-2, 1.0~beta1 < 1.0~beta1+u1 < 1.0~beta2), also with the CI suffix (1.0+u1 < 1.0+u1+git... < 1.0.1). Not before
    a next version that only appends a number to a version ending in a letter: 1.0+dfsg+u1 > 1.0+dfsg1 (no suffix can
    sort before it).
    """
    base = RERELEASE_SUFFIX.sub("", version)
    pattern = re.compile(re.escape(base) + r"\+u([0-9]+)(\+git.*)?$")
    numbers = [int(m.group(1)) for m in (pattern.match(t) for t in taken) if m]
    return f"{base}+u{max(numbers, default=0) + 1}"


def taken_versions(session, repo, sourcename):
    """The versions (built and forced) of all builds of the source, in all projectversions."""
    taken = set()
    for version, forced in session.query(Build.version, Build.force_version).filter(
            or_(Build.sourcerepository_id == repo.id, Build.sourcename == sourcename)):
        taken.update(v for v in (version, forced) if v)
    return taken


def outdated_deb(session, projectversion, repo, **filters):
    """The latest outdated deb build of the repository in the projectversion with the given column values, or None."""
    return session.query(Build).filter_by(buildtype="deb", projectversion_id=projectversion.id,
                                          sourcerepository_id=repo.id, outdated=True, **filters) \
                               .order_by(Build.id.desc()).first()


async def mark_replaced_ci_builds(session, release):
    """
    Flags the CI deb builds that the published release deb build replaces as outdated: same repository, architecture
    and projectversion, a lower version, not flagged yet. A CI build of the released version (<version>+git...) is
    newer and is not flagged. Release builds are only flagged by mirror updates (mark_outdated_builds). The re-release
    does not build these CI builds again (rerelease_candidates: only the CI builds after the latest release). The
    caller commits and notifies the web clients. Returns the ids of the builds flagged.
    """
    if release.is_ci or not release.sourcerepository_id or not release.version:
        return []
    builds = session.query(Build).filter(Build.buildtype == "deb",
                                         Build.is_ci.is_(True),
                                         Build.outdated.isnot(True),
                                         Build.projectversion_id == release.projectversion_id,
                                         Build.sourcerepository_id == release.sourcerepository_id,
                                         Build.architecture == release.architecture,
                                         Build.id != release.id).all()
    flagged = []
    for build in builds:
        if build.version and await version_lower(build.version, release.version):
            build.outdated = True
            flagged.append(build.id)
    return flagged


def rerelease_candidate(repo, build, is_ci):
    """A candidate of rerelease_candidates for the deb build, skipped without a commit hash."""
    candidate = {"repository": repo, "sourcename": build.sourcename, "version": build.version, "commit": build.git_ref,
                 "is_ci": is_ci, "ci_branch": build.ci_branch if is_ci else None, "new_version": None,
                 "force_version": None, "skipped": None}
    if not build.git_ref or not COMMIT_HASH.match(build.git_ref):
        candidate["skipped"] = f"no commit hash (git ref: {build.git_ref or 'none'})"
    return candidate


def rerelease_candidates(session, projectversion):
    """
    The builds a re-release of the out of date builds of the projectversion builds again, as a list of dicts:
    repository, sourcename, version, commit, is_ci, ci_branch (CI builds), new_version (the version shown),
    force_version (the version to build, CI builds: PrepareBuilds adds the CI suffix), and skipped (None, or why it
    cannot be re-released: builds without a commit hash, old builds with a tag name or no git ref). Each build is
    built from its exact commit. Uploaded builds (no repository) are not included.
    Per repository, each at most once (not once per architecture):
    - release: the latest release version (latest_release_build), if a deb build of it is outdated (OUTDATED_STATES:
      successful, scheduled, building, (waiting for) publishing; a latest version that failed or has not started
      yet is not outdated, an older version is not re-released). Built as <version>+u<N> (rerelease_version).
    - CI: the latest CI version built after the latest release build, if a deb build of it is outdated. CI builds
      before the latest release are not re-released, the release replaced them. A CI build of the latest release
      version (<version>+git...) is built as a CI build of the re-released version (<version>+u<N>+git...), so it
      stays newer than the re-release; a CI build of another version as a new CI build of that version.
    """
    candidates = []
    for repo in sorted(projectversion.sourcerepositories, key=lambda r: r.name):
        latest = latest_release_build(session, projectversion.id, sourcerepository_id=repo.id)
        released = {}  # the release version -> its re-released version
        build = latest and outdated_deb(session, projectversion, repo, is_ci=False, version=latest.version)
        if build:
            candidate = rerelease_candidate(repo, build, is_ci=False)
            if not candidate["skipped"]:
                new_version = rerelease_version(build.version, taken_versions(session, repo, build.sourcename))
                candidate["new_version"] = candidate["force_version"] = new_version
                released[build.version] = new_version
            candidates.append(candidate)

        latest_ci = session.query(Build).filter(Build.buildtype == "deb",
                                                Build.is_ci.is_(True),
                                                Build.projectversion_id == projectversion.id,
                                                Build.sourcerepository_id == repo.id,
                                                Build.id > (latest.id if latest else 0)) \
                                        .order_by(Build.id.desc()).first()
        build = latest_ci and outdated_deb(session, projectversion, repo, is_ci=True, version=latest_ci.version)
        if build:
            candidate = rerelease_candidate(repo, build, is_ci=True)
            if not candidate["skipped"]:
                base = CI_SUFFIX.sub("", build.version)
                base = released.get(base, base)
                candidate["force_version"] = base
                candidate["new_version"] = f"{base}+git<timestamp>.{build.git_ref[:6]}"
            candidates.append(candidate)
    return candidates
