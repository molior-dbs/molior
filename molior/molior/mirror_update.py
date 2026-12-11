"""
Starting a mirror init or update from the API (mirror update, mirror edit, retry of a mirror build).
"""

from ..model.build import Build
from .scheduler import scheduler


async def start_mirror_update(db, mirror, build=None, init_states=("new", "init_error"), maintainer=None):
    """
    Enqueues the init (state in init_states) or the update of a mirror, for the given mirror build.
    The given build is the retried one (retry of a mirror build): it is reused, with a new log.
    Without a build (mirror update, mirror edit, mirror watchdog) a new mirror build is created, so that each
    update is in the build list.
    maintainer: the user who started it (a reused build without one gets it, a scheduled update has none).
    Returns the id of the mirror build.
    """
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
        # Retry of a failed build: new log with the title of the build (it keeps its title, e.g.
        # "Copy Mirror"), reset timestamps
        await build.reset_log()
        if maintainer and not build.maintainer:
            build.maintainer = maintainer
        build.startstamp = None
        build.endstamp = None
        db.commit()
        build.log_state("resumed")
        await build.build_changed()

    if task == "init_mirror":
        await scheduler.init_mirror(mirror.id, build.id)
    else:
        await scheduler.update_mirror(mirror.id, build.id)
    return build.id
