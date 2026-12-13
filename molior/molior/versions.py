"""
Prevents building older versions: a build (release or CI) of a version lower than the latest release deb build of the
same source in a projectversion is refused, also if that build failed. CI builds do not count as the latest build, so
a release of a version after its CI builds is allowed.
"""
import asyncio
import re

from sqlalchemy import or_

from ..model.build import Build


async def version_lower(version, other):
    """True if the Debian version version is lower than other (dpkg --compare-versions)."""
    process = await asyncio.create_subprocess_exec("dpkg", "--compare-versions", version, "lt", other,
                                                   stdout=asyncio.subprocess.DEVNULL,
                                                   stderr=asyncio.subprocess.DEVNULL)
    return await process.wait() == 0


def latest_release_version(session, projectversion_id, sourcerepository_id=None, sourcename=None,
                           exclude_parent_id=None):
    """
    Returns the version of the latest release deb build (by id, any state) of a source in a projectversion, or None.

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
    previous = query.order_by(Build.id.desc()).first()
    return previous.version if previous else None


async def older_version(session, version, projectversion_id, sourcerepository_id=None, sourcename=None,
                        exclude_parent_id=None):
    """Returns the existing higher version if a release build of version is refused, else None."""
    existing = latest_release_version(session, projectversion_id, sourcerepository_id=sourcerepository_id,
                                      sourcename=sourcename, exclude_parent_id=exclude_parent_id)
    if existing and version and await version_lower(version, existing):
        return existing
    return None


RERELEASE_SUFFIX = re.compile(r"\+u([0-9]+)$")
COMMIT_HASH = re.compile(r"^[0-9a-f]{40}$")


def rerelease_version(version, taken):
    """
    The version of a re-release of version: version with the suffix +u<N>, N the lowest number from 1 on that is not
    in taken (the versions of all builds of the source: source packages are unique). A re-release of a re-release
    counts on from the original version (1.0+u1 -> 1.0+u2). Sorts after the version and before the next one
    (1.0 < 1.0+u1 < 1.0.1, 1.0-1 < 1.0-1+u1 < 1.0-1.1 < 1.0-2, 1.0~beta1 < 1.0~beta1+u1 < 1.0~beta2), also with the
    CI suffix (1.0+u1 < 1.0+u1+git... < 1.0.1). Not before a next version that only appends a number to a version
    ending in a letter: 1.0+dfsg+u1 > 1.0+dfsg1 (no suffix can sort before it).
    """
    base = RERELEASE_SUFFIX.sub("", version)
    n = 1
    while f"{base}+u{n}" in taken:
        n += 1
    return f"{base}+u{n}"


def rerelease_candidates(session, projectversion):
    """
    The latest release builds of the repositories of the projectversion with an outdated deb build, as a list of
    dicts: repository, sourcename, version, commit, new_version, and skipped (None, or why it cannot be
    re-released). Outdated are successful builds and builds that are scheduled, building or (waiting for) publishing
    (OUTDATED_STATES); a latest version that failed or has not started yet has no outdated deb build, so an older
    outdated version is not re-released (a lower version than the latest is refused anyway). A re-release builds the
    exact commit of the build: builds without a commit hash (old builds with a tag name or no git ref) are skipped.
    Uploaded builds (no repository) are not included.
    """
    candidates = []
    for repo in sorted(projectversion.sourcerepositories, key=lambda r: r.name):
        version = latest_release_version(session, projectversion.id, sourcerepository_id=repo.id)
        if not version:
            continue
        outdated = session.query(Build).filter(Build.buildtype == "deb",
                                               Build.is_ci.isnot(True),
                                               Build.projectversion_id == projectversion.id,
                                               Build.sourcerepository_id == repo.id,
                                               Build.version == version,
                                               Build.outdated.is_(True)).order_by(Build.id.desc()).first()
        if not outdated:
            continue
        sourcename = outdated.sourcename
        commit = outdated.git_ref
        candidate = {"repository": repo, "sourcename": sourcename, "version": version, "commit": commit,
                     "new_version": None, "skipped": None}
        if not commit or not COMMIT_HASH.match(commit):
            candidate["skipped"] = f"no commit hash (git ref: {commit or 'none'})"
        else:
            taken = set()
            for v, forced in session.query(Build.version, Build.force_version).filter(
                    or_(Build.sourcerepository_id == repo.id, Build.sourcename == sourcename)):
                taken.update(x for x in (v, forced) if x)
            candidate["new_version"] = rerelease_version(version, taken)
        candidates.append(candidate)
    return candidates
