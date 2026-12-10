"""
Starting a mirror init or update from the API (mirror update, mirror edit, retry of a mirror build).
"""

from ..model.build import Build
from ..model.mirror import MIRROR_RETRY_STATES
from .scheduler import scheduler


async def start_mirror_update(db, mirror, build=None, init_states=("new", "init_error"), maintainer=None):
    """
    Enqueues the init (state in init_states) or the update of a mirror, for the given mirror build.
    Without a build: a ready (rolling) mirror gets a new mirror build, so that each update is in the build list;
    a new or failed mirror continues its latest mirror build.
    maintainer: the user who started it (a reused build without one gets it, a scheduled update has none).
    Returns the id of the mirror build, None if the worker takes the latest one.
    """
    if not build and mirror.mirror_state in MIRROR_RETRY_STATES:
        # Find the latest failed/new/init_error build for this mirror to reuse it
        build = (
            db.query(Build)
            .filter(
                Build.projectversion_id == mirror.id,
                Build.buildtype == "mirror",
                Build.buildstate.in_(("new", "building", "build_failed")),
            )
            .order_by(Build.id.desc())
            .first()
        )

    task = "init_mirror" if mirror.mirror_state in init_states else "update_mirror"
    title = "Create Mirror" if task == "init_mirror" else "Update Mirror"
    if not build:
        build = Build(
            version=mirror.name,
            git_ref=None,
            ci_branch=None,
            is_ci=False,
            sourcename="Update Mirror {}/{}".format(mirror.project.name, mirror.name),
            buildstate="new",
            buildtype="mirror",
            title=title,
            sourcerepository=None,
            maintainer=maintainer,
            projectversion_id=mirror.id,
        )
        db.add(build)
        db.commit()
        build.log_state("created")
        await build.build_added()
    else:
        # Reusing an existing failed/interrupted build: new log with the title of the build (it keeps its title, e.g.
        # "Copy Mirror"), reset timestamps
        await build.reset_log()
        if maintainer and not build.maintainer:
            build.maintainer = maintainer
        build.startstamp = None
        build.endstamp = None
        db.commit()
        build.log_state("resumed")
        await build.build_changed()

    build_id = build.id if build else None
    if task == "init_mirror":
        await scheduler.init_mirror(mirror.id, build_id)
    else:
        await scheduler.update_mirror(mirror.id, build_id)
    return build_id
