"""
Prevents building older versions: a build (release or CI) of a version lower than the latest release deb build of the
same source in a projectversion is refused, also if that build failed. CI builds do not count as the latest build, so
a release of a version after its CI builds is allowed.
"""
import asyncio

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
