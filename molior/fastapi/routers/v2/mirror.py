"""
/api2/mirror
Replaces molior/api2/mirror.py
"""

import re
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from ...auth import CurrentUser, authenticated, build_maintainer, require_admin
from ...db import get_db
from ...responses import PaginationParams
from ....logger import logger
from ....model.build import Build
from ....model.mirror import Mirror, MirrorVersion, get_mirrorversion, mirror_can_update
from ....model.mirrorkey import MirrorKey
from ....model.project import Project
from ....model.projectversion import ProjectVersion
from ....molior.configuration import Configuration
from ....molior.mirror_update import start_mirror_update
from ....molior.mirror_watchdog import UPDATE_INTERVALS, UPDATE_INTERVAL_DEFAULT
from ....molior.queues import enqueue_aptly
from ....molior.worker_aptly import create_chroots
from ....tools import array2db, db2array, escape_for_like

router = APIRouter(prefix="/api2", tags=["mirrors"])


def _update_interval(value) -> int:
    """The update interval of a mirror that is updated automatically (minutes), one of UPDATE_INTERVALS."""
    if value is None:
        return UPDATE_INTERVAL_DEFAULT
    if value not in UPDATE_INTERVALS:
        raise HTTPException(status_code=400, detail="Invalid update interval {}, valid: {}".format(
            value, ", ".join(str(i) for i in UPDATE_INTERVALS)))
    return value


def _flat_distribution(dist: str) -> str:
    """Aptly takes a distribution as flat only if it starts with '.' and ends with '/', e.g. './'."""
    if dist in ("/", "."):
        return "./"
    if dist.startswith(".") and not dist.endswith("/"):
        return dist + "/"
    return dist


def _lookup_mirror(name: str, version: str, db: Session):
    return (
        db.query(ProjectVersion)
        .join(Project, Project.id == ProjectVersion.project_id)
        .filter(
            Project.is_mirror.is_(True),
            func.lower(Project.name) == name.lower(),
            func.lower(ProjectVersion.name) == version.lower(),
        )
        .first()
    )


@router.get("/mirrors")
def list_mirrors(
    q: Optional[str] = Query(default=""),
    pagination: PaginationParams = Depends(),
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    """The mirrors (mirror projects with versions), with the number of versions, base mirror versions and versions
    per state. The versions of a mirror: GET /api/mirrors?mirror=<name>."""
    versions = db.query(ProjectVersion.id).filter(
        ProjectVersion.project_id == Project.id, ProjectVersion.is_deleted.is_(False))
    query = db.query(Project).filter(Project.is_mirror.is_(True), versions.exists())
    if q:
        query = query.filter(Project.name.ilike("%{}%".format(escape_for_like(q))))
    query = query.order_by(func.lower(Project.name))
    total = query.count()
    mirrors = pagination.apply(query).all()

    stats = {m.id: {"versions": 0, "basemirrors": 0, "states": {}} for m in mirrors}
    rows = (
        db.query(ProjectVersion.project_id, ProjectVersion.mirror_state, MirrorVersion.is_basemirror)
        .outerjoin(MirrorVersion, MirrorVersion.projectversion_id == ProjectVersion.id)
        .filter(ProjectVersion.project_id.in_(list(stats)), ProjectVersion.is_deleted.is_(False))
        .all()
    )
    for project_id, state, is_basemirror in rows:
        s = stats[project_id]
        s["versions"] += 1
        if is_basemirror:
            s["basemirrors"] += 1
        state = state or "new"
        s["states"][state] = s["states"].get(state, 0) + 1

    return {
        "total_result_count": total,
        "results": [
            {"id": m.id, "name": m.name, "description": m.description, **stats[m.id]} for m in mirrors
        ],
    }


@router.get("/mirror/{name}/{version}")
def get_mirror(name: str, version: str, current_user: CurrentUser = Depends(authenticated), db: Session = Depends(get_db)):
    mirror = _lookup_mirror(name, version, db)
    if not mirror:
        raise HTTPException(status_code=404, detail="Mirror not found")

    mirrorkey = db.query(MirrorKey).filter(MirrorKey.projectversion_id == mirror.id).first()
    mirrorkeyurl = mirrorkey.keyurl if mirrorkey else ""
    mirrorkeyids = mirrorkey.keyids[1:-1] if mirrorkey and mirrorkey.keyids else ""
    mirrorkeyserver = mirrorkey.keyserver if mirrorkey else ""

    mirrorversion = db.query(MirrorVersion).filter(MirrorVersion.projectversion_id == mirror.id).first()

    apt_url = mirror.get_apt_repo(url_only=True)
    basemirror_id = -1
    basemirror_url = ""
    basemirror_name = ""
    if not mirror.is_basemirror and mirror.basemirror:
        basemirror_id = mirror.basemirror.id
        basemirror_url = mirror.basemirror.get_apt_repo(url_only=True)
        basemirror_name = (
            mirror.basemirror.project.name + "/" + mirror.basemirror.name
        )

    # Find locked dependents (for unlock gating)
    locked_dependents = []
    dependents = _get_dependents(db, mirror)
    for dep in dependents:
        if dep.is_locked:
            locked_dependents.append({
                "id": dep.id,
                "project_name": dep.project.name,
                "name": dep.name,
            })

    return {
        "id": mirror.id,
        "name": mirror.project.name,
        "version": mirror.name,
        "url": mirror.mirror_url,
        "basemirror_id": basemirror_id,
        "basemirror_url": basemirror_url,
        "basemirror_name": basemirror_name,
        "distribution": mirror.mirror_distribution,
        "components": mirror.mirror_components,
        "is_basemirror": mirror.is_basemirror,
        "architectures": db2array(mirror.mirror_architectures),
        "is_locked": mirror.is_locked,
        "with_sources": mirror.mirror_with_sources,
        "with_installer": mirror.mirror_with_installer,
        "project_id": mirror.project.id,
        "state": mirror.mirror_state,
        "apt_url": apt_url,
        "mirrorkeyurl": mirrorkeyurl,
        "mirrorkeyids": mirrorkeyids,
        "mirrorkeyserver": mirrorkeyserver,
        "external_repo": mirror.external_repo,
        "dependency_policy": mirror.dependency_policy,
        "mirrorfilter": mirror.mirror_filter,
        "mirrorfilterwithdeps": bool(mirror.mirror_filter_with_deps),
        "autoupdate": bool(mirrorversion and mirrorversion.autoupdate),
        "update_interval": mirrorversion.update_interval if mirrorversion else UPDATE_INTERVAL_DEFAULT,
        "last_update": mirrorversion.last_update.isoformat() if mirrorversion and mirrorversion.last_update else None,
        "locked_dependents": locked_dependents,
    }


@router.get("/mirror/{name}/{version}/dependents")
def get_mirror_dependents(
    name: str,
    version: str,
    q: Optional[str] = Query(default=None),
    pagination: PaginationParams = Depends(),
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    mirror = _lookup_mirror(name, version, db)
    if not mirror:
        raise HTTPException(status_code=400, detail="Mirror not found")

    dependents = []
    nb_results = 0
    if mirror.is_basemirror:
        query = db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == mirror.id
        )
        if q:
            query = query.filter(
                ProjectVersion.fullname.ilike(f"%{escape_for_like(q)}%")
            )
        nb_results = query.count()
        query = pagination.apply(query)
        dependents = query.all()

    dependents = list(dependents) + list(mirror.dependents)
    nb_results += len(mirror.dependents)

    return {
        "total_result_count": nb_results,
        "results": [d.data() for d in dependents],
    }


@router.get("/mirror/{name}/{version}/aptsources", response_class=PlainTextResponse)
def get_mirror_aptsources(name: str, version: str, db: Session = Depends(get_db)):
    mirror = _lookup_mirror(name, version, db)
    if not mirror:
        raise HTTPException(status_code=404, detail="Mirror not found")

    cfg = Configuration()
    apt_url = cfg.aptly.get("apt_url_public") or cfg.aptly.get("apt_url")
    keyfile = cfg.aptly.get("key")

    sources = f"# APT Sources for mirror {name} {version}\n"
    sources += f"# GPG-Key: {apt_url}/{keyfile}\n\n"
    if mirror.is_basemirror:
        sources += "{}\n".format(mirror.get_apt_repo())
    elif mirror.basemirror:
        sources += "{}\n".format(mirror.basemirror.get_apt_repo())
        sources += "{}\n".format(mirror.get_apt_repo())
    return sources


class CreateMirrorBody(BaseModel):
    mirrorname: str
    mirrorversion: str
    mirrortype: str
    basemirror: Optional[str] = ""
    external: Optional[bool] = False
    mirrorurl: Optional[str] = ""
    mirrordist: Optional[str] = ""
    mirrorcomponents: Optional[str] = ""
    architectures: Optional[List[str]] = []
    mirrorsrc: Optional[bool] = False
    mirrorinst: Optional[bool] = False
    mirrorkeyurl: Optional[str] = ""
    mirrorkeyids: Optional[str] = ""
    mirrorkeyserver: Optional[str] = ""
    dependencylevel: Optional[str] = "strict"
    mirrorfilter: Optional[str] = ""
    mirrorfilterwithdeps: Optional[bool] = False
    rolling: Optional[bool] = False
    autoupdate: Optional[bool] = False
    update_interval: Optional[int] = UPDATE_INTERVAL_DEFAULT  # minutes, see UPDATE_INTERVALS
    copy_from: Optional[str] = ""  # "<mirror>/<version>": the mirror is a copy of it (the title of the mirror build)


@router.post("/mirror")
async def create_mirror(
    body: CreateMirrorBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    mirrorname = body.mirrorname.strip()
    mirrorversion = body.mirrorversion.strip()
    mirrortype = body.mirrortype.strip()
    update_interval = _update_interval(body.update_interval)
    basemirror = body.basemirror.strip()
    external_repo = body.external
    mirrorurl = body.mirrorurl.strip()
    mirrordist = body.mirrordist.strip()
    mirrorcomponents = re.split(r"[, ]", body.mirrorcomponents.strip()) if body.mirrorcomponents else []
    architectures = body.architectures or []
    mirrorsrc = body.mirrorsrc
    mirrorinst = body.mirrorinst
    mirrorkeyurl = body.mirrorkeyurl.strip()
    mirrorkeyids = body.mirrorkeyids.strip()
    mirrorkeyserver = body.mirrorkeyserver.strip()
    dependency_policy = body.dependencylevel.strip()
    mirrorfilter = body.mirrorfilter.strip()
    mirrorfilterwithdeps = bool(body.mirrorfilterwithdeps) and bool(mirrorfilter)

    existing = db.query(ProjectVersion).join(Project).filter(
        func.lower(ProjectVersion.name) == mirrorversion.lower(),
        func.lower(Project.name) == mirrorname.lower(),
    ).first()
    if existing:
        raise HTTPException(
            status_code=400,
            detail=f"Mirror {mirrorname}/{mirrorversion} already exists",
        )

    copy_source = None
    if body.copy_from and body.copy_from.strip():
        copy_name, _, copy_version = body.copy_from.strip().partition("/")
        copy_source = db.query(ProjectVersion).join(Project).filter(
            Project.is_mirror.is_(True),
            func.lower(Project.name) == copy_name.lower(),
            func.lower(ProjectVersion.name) == copy_version.lower(),
        ).first()
        if not copy_source:
            raise HTTPException(status_code=404, detail=f"Mirror not found {body.copy_from.strip()}")

    basemirror_id = None
    if mirrortype == "2":
        base_project, base_version = basemirror.split("/")
        bm_entry = (
            db.query(ProjectVersion)
            .join(Project, Project.id == ProjectVersion.project_id)
            .filter(
                Project.is_mirror.is_(True),
                func.lower(Project.name) == base_project.lower(),
                func.lower(ProjectVersion.name) == base_version.lower(),
            )
            .first()
        )
        if not bm_entry:
            raise HTTPException(status_code=400, detail="Invalid basemirror")
        basemirror_id = bm_entry.id

    is_basemirror = mirrortype == "1"
    if is_basemirror:
        dependency_policy = "strict"

    if mirrorkeyurl:
        mirrorkeyids = []
        mirrorkeyserver = ""
    elif mirrorkeyids:
        mirrorkeyurl = ""
        mirrorkeyids = re.split(r"[, ]", mirrorkeyids)
    else:
        mirrorkeyurl = ""
        mirrorkeyids = []
        mirrorkeyserver = ""

    mirrordist = _flat_distribution(mirrordist)

    mirror_project = db.query(Project).filter(
        func.lower(Project.name) == mirrorname.lower(),
        Project.is_mirror.is_(True),
    ).first()
    if not mirror_project:
        mirror_project = Project(name=mirrorname, is_mirror=True)
        db.add(mirror_project)

    # the mirror row of the project: created with a new mirror project, or by upgrade-70 for the existing ones
    mirror_entry = None
    if mirror_project.id:
        mirror_entry = db.query(Mirror).filter(Mirror.project_id == mirror_project.id).first()
    if not mirror_entry:
        mirror_entry = Mirror(project=mirror_project)
        db.add(mirror_entry)

    mirror = ProjectVersion(
        name=mirrorversion,
        project=mirror_project,
        mirror_url=mirrorurl,
        mirror_distribution=mirrordist,
        mirror_components=",".join(mirrorcomponents),
        mirror_architectures=array2db(architectures),
        mirror_with_sources=mirrorsrc,
        mirror_with_installer=mirrorinst,
        mirror_state="new",
        basemirror_id=basemirror_id,
        external_repo=external_repo,
        dependency_policy=dependency_policy,
        mirror_filter=mirrorfilter,
        mirror_filter_with_deps=mirrorfilterwithdeps,
        # a rolling mirror is not locked, it can be updated again
        is_locked=not body.rolling,
    )
    db.add(mirror)
    db.add(MirrorVersion(mirror=mirror_entry, projectversion=mirror, is_basemirror=is_basemirror,
                         autoupdate=bool(body.rolling) and bool(body.autoupdate), update_interval=update_interval))
    db.commit()

    mirrorkey = MirrorKey(
        projectversion_id=mirror.id,
        keyurl=mirrorkeyurl,
        keyids=array2db(mirrorkeyids),
        keyserver=mirrorkeyserver,
    )
    db.add(mirrorkey)

    # a copy is created as a new mirror from the same source, its build is named as the copy of a projectversion
    if copy_source:
        title = "Copy Mirror"
        sourcename = "Copy Mirror {}/{} to {}/{}".format(copy_source.project.name, copy_source.name, mirrorname,
                                                         mirrorversion)
    else:
        title = "Create Mirror"
        sourcename = "Create Mirror {}/{}".format(mirrorname, mirrorversion)
    build = Build(
        version=mirrorversion,
        git_ref=None,
        ci_branch=None,
        is_ci=False,
        sourcename=sourcename,
        buildstate="new",
        buildtype="mirror",
        title=title,
        sourcerepository=None,
        maintainer=build_maintainer(db, current_user),
        projectversion_id=mirror.id,
    )
    db.add(build)
    db.commit()
    build.log_state("created")
    await build.build_added()

    await enqueue_aptly({"init_mirror": [mirror.id]})
    return {"build_id": build.id}


class EditMirrorBody(BaseModel):
    mirrortype: str
    basemirror: Optional[str] = ""
    mirrorurl: Optional[str] = ""
    mirrordist: Optional[str] = ""
    mirrorcomponents: Optional[str] = ""
    architectures: Optional[List[str]] = []
    mirrorsrc: Optional[bool] = False
    mirrorinst: Optional[bool] = False
    mirrorkeyurl: Optional[str] = ""
    mirrorkeyids: Optional[str] = ""
    mirrorkeyserver: Optional[str] = ""
    dependencylevel: Optional[str] = "strict"
    mirrorfilter: Optional[str] = ""
    mirrorfilterwithdeps: Optional[bool] = False
    rolling: Optional[bool] = False
    autoupdate: Optional[bool] = False
    update_interval: Optional[int] = UPDATE_INTERVAL_DEFAULT  # minutes, see UPDATE_INTERVALS


def _get_dependents(db, mirror):
    """Return all project versions that depend on this mirror (directly or as basemirror)."""
    dependents = list(mirror.dependents)
    if mirror.is_basemirror:
        dependents.extend(db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == mirror.id
        ).all())
    return dependents


@router.put("/mirror/{name}/{version}")
async def update_mirror(
    name: str,
    version: str,
    body: EditMirrorBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    mirror = db.query(ProjectVersion).join(Project).filter(
        ProjectVersion.project_id == Project.id,
        func.lower(ProjectVersion.name) == version.lower(),
        func.lower(Project.name) == name.lower(),
    ).first()
    if not mirror:
        raise HTTPException(status_code=400, detail=f"Mirror not found {name}/{version}")

    mirrorkey = db.query(MirrorKey).filter(MirrorKey.projectversion_id == mirror.id).first()
    if not mirrorkey:
        raise HTTPException(status_code=400, detail=f"Mirror keys not found for mirror {mirror.id}")

    # the type is set when the mirror is created
    if (body.mirrortype.strip() == "1") != mirror.is_basemirror:
        raise HTTPException(status_code=400, detail="The mirror type cannot be changed")

    # a new or failed mirror, or a ready rolling (not locked) one
    if not mirror_can_update(mirror):
        if mirror.mirror_state == "ready":
            if body.rolling:
                # Allow unlocking: check if any dependents are locked
                dependents = _get_dependents(db, mirror)
                locked_deps = [d for d in dependents if d.is_locked]
                dep_list = [(d.project.name, d.name) for d in locked_deps]
                logger.info("unlock attempt: mirror=%s/%s rolling=%s locked_deps=%s",
                            name, version, body.rolling, dep_list)
                if locked_deps:
                    dep_names = ", ".join(f"{d.project.name}/{d.name}" for d in locked_deps)
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Cannot unlock: the following dependent project(s) are also locked "
                            f"and must be unlocked first: {dep_names}"
                        ),
                    )
            else:
                raise HTTPException(status_code=400, detail="Mirror is locked")
        elif mirror.mirror_state != "ready":
            raise HTTPException(status_code=400, detail=f"Mirror cannot be edited in state {mirror.mirror_state}")

    update_interval = _update_interval(body.update_interval)
    basemirror = body.basemirror.strip()
    mirrorurl = body.mirrorurl.strip()
    mirrordist = body.mirrordist.strip()
    architectures = body.architectures or []
    mirrorsrc = body.mirrorsrc
    mirrorinst = body.mirrorinst
    mirrorkeyurl = body.mirrorkeyurl.strip()
    mirrorkeyids = body.mirrorkeyids.strip()
    mirrorkeyserver = body.mirrorkeyserver.strip()
    dependency_policy = body.dependencylevel.strip()
    mirrorfilter = body.mirrorfilter.strip()

    mirrordist = _flat_distribution(mirrordist)

    if basemirror:
        bm_name, bm_version = basemirror.split("/")
        bm = db.query(ProjectVersion).join(Project).filter(
            func.lower(Project.name) == bm_name.lower(),
            func.lower(ProjectVersion.name) == bm_version.lower(),
        ).first()
        if not bm:
            raise HTTPException(status_code=400, detail=f"Basemirror not found: {basemirror}")
        mirror.basemirror = bm

    mirror.mirror_url = mirrorurl
    mirror.mirror_distribution = mirrordist
    mirror.mirror_components = body.mirrorcomponents.strip() if body.mirrorcomponents else ""
    mirror.mirror_architectures = "{" + ", ".join(architectures) + "}"
    mirror.mirror_with_sources = mirrorsrc
    mirror.mirror_with_installer = mirrorinst
    mirror.mirror_filter = mirrorfilter
    mirror.mirror_filter_with_deps = bool(body.mirrorfilterwithdeps) and bool(mirrorfilter)
    mirror.is_locked = not body.rolling
    mirrorversion = get_mirrorversion(db, mirror)
    mirrorversion.autoupdate = bool(body.rolling) and bool(body.autoupdate)
    mirrorversion.update_interval = update_interval

    # Unlock dependent project versions when unlocking a previously locked mirror
    if body.rolling and mirror.is_locked is False:
        dependents = _get_dependents(db, mirror)
        for dep in dependents:
            if dep.is_locked:
                dep.is_locked = False
    if not mirror.is_basemirror:
        mirror.dependency_policy = dependency_policy

    if mirrorkeyurl:
        mirrorkeyids_list = []
        mirrorkeyserver = ""
    elif mirrorkeyids:
        mirrorkeyurl = ""
        mirrorkeyids_list = re.split(r"[, ]", mirrorkeyids)
    else:
        mirrorkeyurl = ""
        mirrorkeyids_list = []
        mirrorkeyserver = ""

    mirrorkey.keyurl = mirrorkeyurl
    mirrorkey.keyids = array2db(mirrorkeyids_list)
    mirrorkey.keyserver = mirrorkeyserver
    # Only trigger a mirror update when the mirror is not in ready state
    needs_update = mirror.mirror_state != "ready"
    db.commit()

    if needs_update:
        await start_mirror_update(db, mirror, init_states=("init_error",),
                                  maintainer=build_maintainer(db, current_user))
        return "Mirror update started"


@router.post("/mirror/{name}/{version}/buildenv")
async def rebuild_buildenv(
    name: str,
    version: str,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Rebuild Environments of a base mirror (also a locked one): a new mirror build with a new chroot build per
    architecture. The mirror is updating and the builds of the base mirror wait until the build environments are
    built. The old builds are kept.
    """
    mirror = db.query(ProjectVersion).join(Project).filter(
        ProjectVersion.project_id == Project.id,
        func.lower(ProjectVersion.name) == version.lower(),
        func.lower(Project.name) == name.lower(),
        Project.is_mirror.is_(True),
    ).first()
    if not mirror:
        raise HTTPException(status_code=404, detail=f"Mirror not found {name}/{version}")
    if not mirror.is_basemirror:
        raise HTTPException(status_code=400, detail="Only a base mirror has build environments")
    if mirror.mirror_state not in ("ready", "error"):
        raise HTTPException(status_code=400,
                            detail=f"Build environments cannot be rebuilt in mirror state {mirror.mirror_state}")
    running = db.query(Build).filter(
        Build.projectversion_id == mirror.id,
        Build.buildtype == "chroot",
        Build.buildstate.notin_(("successful", "build_failed", "publish_failed")),
    ).first()
    if running:
        raise HTTPException(status_code=400, detail="The build environments are being built")

    build = Build(
        version=mirror.name,
        git_ref=None,
        ci_branch=None,
        is_ci=False,
        sourcename=f"Rebuild Environments {mirror.project.name}/{mirror.name}",
        buildstate="new",
        buildtype="mirror",
        title="Rebuild Environments",
        sourcerepository=None,
        maintainer=build_maintainer(db, current_user),
        projectversion_id=mirror.id,
    )
    db.add(build)
    db.commit()
    build.log_state("created")
    await build.build_added()
    await build.set_building()
    await build.log(f"I: rebuilding the build environments of base mirror {mirror.project.name}/{mirror.name} "
                    f"(state {mirror.mirror_state}{', locked' if mirror.is_locked else ''}, "
                    f"requested by {current_user.username})\n")
    await mirror.set_mirror_state("updating")
    db.commit()

    logger.info("rebuilding the build environments of mirror %s/%s", mirror.project.name, mirror.name)
    await create_chroots(mirror, build, mirror.project.name, mirror.name, db)
    await build.log("\n")
    await build.logtitle("Done", no_footer_newline=True)
    await build.logdone()
    return {"build_id": build.id}


@router.delete("/mirror/{name}/{version}")
async def delete_mirror(
    name: str,
    version: str,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    mirror = db.query(ProjectVersion).join(Project).filter(
        ProjectVersion.project_id == Project.id,
        func.lower(ProjectVersion.name) == version.lower(),
        func.lower(Project.name) == name.lower(),
        Project.is_mirror.is_(True),
    ).first()
    if not mirror:
        raise HTTPException(status_code=400, detail=f"Mirror not found {name}/{version}")

    mirrorname = f"{mirror.project.name}-{mirror.name}"

    if mirror.sourcerepositories:
        logger.warning("error deleting mirror '%s': referenced by source repositories", mirrorname)
        raise HTTPException(
            status_code=412,
            detail=f"Error deleting mirror {mirrorname}: still referenced from source repositories",
        )
    if mirror.dependents:
        logger.warning("error deleting mirror '%s': referenced by project versions", mirrorname)
        raise HTTPException(
            status_code=412,
            detail=f"Error deleting mirror {mirrorname}: still referenced from project versions",
        )
    if mirror.is_basemirror:
        dependents = db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == mirror.id
        ).all()
        if dependents:
            logger.warning("error deleting mirror '%s': used as basemirror", mirrorname)
            raise HTTPException(
                status_code=412,
                detail=(
                    f"Error deleting mirror {mirrorname}: "
                    "still used as base mirror by one or more project versions"
                ),
            )

    mirror.is_deleted = True

    # not linked to the mirror (projectversion_id): the mirror and its builds are deleted
    delete_build = Build(
        version=mirror.name, git_ref=None, ci_branch=None, is_ci=False,
        sourcename=f"Delete Mirror {mirror.project.name}/{mirror.name}",
        buildstate="new", buildtype="mirror", title="Delete Mirror",
        sourcerepository=None, maintainer=build_maintainer(db, current_user),
    )
    db.add(delete_build)
    db.commit()
    await delete_build.build_added()
    await delete_build.set_building()
    db.commit()

    await enqueue_aptly({"delete_mirror": [mirror.id, delete_build.id]})
    return f"Successfully deleted mirror: {mirrorname}"
