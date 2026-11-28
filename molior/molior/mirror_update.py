"""
Starting a mirror init or update from the API (mirror update, mirror edit, retry of a mirror build).
"""

from ..model.build import Build
from ..model.mirror import MIRROR_RETRY_STATES
from .queues import enqueue_aptly


async def start_mirror_update(db, mirror, build=None, init_states=("new", "init_error")):
    """
    Enqueues the init (state in init_states) or the update of a mirror, for the given mirror build.
    Without a build: a ready (rolling) mirror gets a new mirror build, so that each update is in the build list;
    a new or failed mirror continues its latest mirror build.
    Returns the id of the mirror build, None if the worker takes the latest one.
    """
    if not build and mirror.mirror_state not in MIRROR_RETRY_STATES:
        build = Build(
            version=mirror.name,
            git_ref=None,
            ci_branch=None,
            is_ci=False,
            sourcename=mirror.project.name,
            buildstate="new",
            buildtype="mirror",
            sourcerepository=None,
            maintainer=None,
            projectversion_id=mirror.id,
        )
        db.add(build)
        db.commit()
        build.log_state("created")
        await build.build_added()

    build_id = build.id if build else None
    task = "init_mirror" if mirror.mirror_state in init_states else "update_mirror"
    await enqueue_aptly({task: [mirror.id, build_id] if build_id else [mirror.id]})
    return build_id
