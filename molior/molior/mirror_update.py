"""
Starting a mirror init or update from the API (mirror update, mirror edit, retry of a mirror build).
"""

import os

from ..model.build import Build
from ..model.mirror import MIRROR_RETRY_STATES
from .queues import enqueue_aptly
from ..molior.configuration import Configuration


async def start_mirror_update(db, mirror, build=None, init_states=("new", "init_error")):
    """
    Enqueues the init (state in init_states) or the update of a mirror, for the given mirror build.
    Without a build: a ready (rolling) mirror gets a new mirror build, so that each update is in the build list;
    a new or failed mirror continues its latest mirror build.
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

    if not build:
        build = Build(
            version=mirror.name,
            git_ref=None,
            ci_branch=None,
            is_ci=False,
            sourcename="Update Mirror {}/{}".format(mirror.project.name, mirror.name),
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
    else:
        # Reusing an existing failed/interrupted build: clear log and reset timestamps
        log_path = os.path.join(Configuration().working_dir, "buildout", str(build.id), "build.log")
        try:
            if os.path.exists(log_path):
                os.remove(log_path)
        except OSError:
            pass
        build.startstamp = None
        build.endstamp = None
        db.commit()
        build.log_state("resumed")
        await build.build_changed()

    build_id = build.id if build else None
    task = "init_mirror" if mirror.mirror_state in init_states else "update_mirror"
    await enqueue_aptly({task: [mirror.id, build_id] if build_id else [mirror.id]})
    return build_id
