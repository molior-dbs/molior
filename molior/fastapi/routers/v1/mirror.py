"""
/api/mirror, /api/mirrors, /api/mirror/{id}
"""

import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.sql import or_

from ...auth import CurrentUser, authenticated, build_maintainer, require_admin
from ...db import get_db
from ...responses import PaginationParams
from ....model.mirror import MirrorVersion, mirror_can_update
from ....model.mirrorkey import MirrorKey
from ....model.project import Project
from ....model.projectversion import ProjectVersion
from ....molior.mirror_update import start_mirror_update
from ....molior.mirror_watchdog import UPDATE_INTERVAL_DEFAULT
from ....tools import db2array, escape_for_like

router = APIRouter(tags=["mirrors"])


def _mirror_data(mirror, db):
    mirrorkey = db.query(MirrorKey).filter_by(projectversion_id=mirror.id).first()
    mirrorkeyurl = mirrorkeyids = mirrorkeyserver = ""
    if mirrorkey:
        mirrorkeyurl = mirrorkey.keyurl or ""
        mirrorkeyids = " ".join(db2array(mirrorkey.keyids)) if mirrorkey.keyids else ""
        mirrorkeyserver = mirrorkey.keyserver or ""
    mirrorversion = db.query(MirrorVersion).filter(MirrorVersion.projectversion_id == mirror.id).first()

    base_mirror_id = -1
    base_mirror_url = base_mirror_name = ""
    if not mirror.is_basemirror and mirror.basemirror:
        base_mirror_id = mirror.basemirror.id
        base_mirror_url = mirror.basemirror.get_apt_repo(url_only=True)
        base_mirror_name = f"{mirror.basemirror.project.name}/{mirror.basemirror.name}"

    # Find locked dependents (for unlock gating in the edit form)
    locked_dependents = []
    dependents = list(mirror.dependents)
    if mirror.is_basemirror:
        dependents.extend(db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == mirror.id
        ).all())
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
        "basemirror_id": base_mirror_id,
        "basemirror_url": base_mirror_url,
        "basemirror_name": base_mirror_name,
        "distribution": mirror.mirror_distribution,
        "components": mirror.mirror_components,
        "is_basemirror": mirror.is_basemirror,
        "architectures": db2array(mirror.mirror_architectures),
        "is_locked": mirror.is_locked,
        "with_sources": mirror.mirror_with_sources,
        "with_installer": mirror.mirror_with_installer,
        "project_id": mirror.project.id,
        "state": mirror.mirror_state,
        "apt_url": mirror.get_apt_repo(url_only=True),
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


@router.get("/api/mirror")
@router.get("/api/mirrors")
def get_mirrors(
    q: Optional[str] = Query(default=""),
    mirror: Optional[str] = Query(default=""),
    basemirror: Optional[bool] = Query(default=False),
    is_basemirror: Optional[bool] = Query(default=False),
    q_basemirror: Optional[str] = Query(default=""),
    url: Optional[str] = Query(default=""),
    pagination: PaginationParams = Depends(),
    _: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    query = db.query(ProjectVersion).join(Project).filter(
        Project.is_mirror.is_(True), ProjectVersion.is_deleted.is_(False)
    )

    if mirror:
        query = query.filter(func.lower(Project.name) == mirror.lower())

    if q:
        for term in re.split("[/ ]", q):
            if term:
                term = escape_for_like(term)
                query = query.filter(or_(
                    Project.name.ilike(f"%{term}%"),
                    ProjectVersion.name.ilike(f"%{term}%"),
                ))

    if q_basemirror:
        bm_query = db.query(ProjectVersion).join(Project).filter(
            ProjectVersion.is_basemirror, ProjectVersion.is_deleted.is_(False)
        )
        for term in re.split("[/ ]", q_basemirror):
            if term:
                bm_query = bm_query.filter(or_(
                    Project.name.ilike(f"%{term}%"),
                    ProjectVersion.name.ilike(f"%{term}%"),
                ))
        bm_ids = [b.id for b in bm_query.all()]
        query = query.filter(ProjectVersion.basemirror_id.in_(bm_ids))

    if url:
        query = query.filter(ProjectVersion.mirror_url.ilike(f"%{url}%"))
    if basemirror:
        query = query.filter(ProjectVersion.is_basemirror, ProjectVersion.mirror_state == "ready")
    elif is_basemirror:
        query = query.filter(ProjectVersion.is_basemirror)

    query = query.order_by(func.lower(Project.name), func.lower(ProjectVersion.name).desc())
    total = query.count()
    results = pagination.apply(query).all()
    return {"total_result_count": total, "results": [_mirror_data(m, db) for m in results]}


@router.put("/api/mirror/{id}")
@router.post("/api/mirror/{id}/update")
async def update_mirror(
    id: int,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    mirror = db.query(ProjectVersion).filter(ProjectVersion.id == id).first()
    if not mirror:
        raise HTTPException(status_code=404, detail="Mirror not found")
    # a new or failed mirror, or a ready rolling (not locked) one
    if not mirror_can_update(mirror):
        if mirror.mirror_state == "ready":
            raise HTTPException(status_code=400, detail="Mirror is locked")
        raise HTTPException(status_code=400, detail=f"Mirror cannot be updated in state {mirror.mirror_state}")

    await start_mirror_update(db, mirror, maintainer=build_maintainer(db, current_user))
    return "Successfully started update on mirror"
