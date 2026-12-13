"""
/api2/project/{project_name}/{project_version}  (project version operations)
Replaces molior/api2/projectversion.py
"""

import json
from typing import List, Optional

import shutil
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, BackgroundTasks
from fastapi.responses import PlainTextResponse, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session, aliased

from ...auth import CurrentUser, authenticated, build_maintainer, require_admin, require_role
from sqlalchemy.orm import sessionmaker as _sessionmaker
from ...db import get_db
from ....model.database import database
from ...responses import PaginationParams
from ._helpers import resolve_projectversion
from ....logger import logger
from ....model.build import Build
from ....model.metadata import MetaData, maintenance_active
from ....model.project import Project
from ....model.projectversion import (
    ProjectVersion, find_basemirror_or_baseproject,
    get_projectversion_byname, get_projectversion_deps,
)
from ....model.projectversiondependency import ProjectVersionDependency
from ....model.sourcerepository import SourceRepository
from ....model.sourepprover import SouRepProVer
from ....molior.configuration import Configuration
from ....aptly.api import get_aptly_connection
from ....molior.queues import buildlog, buildlogdone, buildlogtitle
from ....molior.scheduler import scheduler
from ....molior.versions import older_version, rerelease_candidates
from ....ops.deb_build import find_buildorder_repo, get_dependencies_recursive
from ....tools import array2db, db2array, escape_for_like, is_name_valid

# Session factory for background tasks (no request context / no get_db dependency)
_bg_session = _sessionmaker(bind=database.engine)

router = APIRouter(prefix="/api2", tags=["projectversions"])

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _copy_dependants(db, pv, topbuilds):
    """
    The number of copied repositories waiting for each copied repository, directly (build_after of their latest source
    build, resolved as the scheduler does in the projectversion and its dependencies) or through other copied
    repositories (transitive, each counted once). Returns {repository id: count}.
    topbuilds: (top build, source build) of the latest builds.
    """
    projectversion_ids = [pv.id]
    get_dependencies_recursive(pv.dependencies, projectversion_ids)
    copied = {topbuild.sourcerepository_id for topbuild, _ in topbuilds}
    waiting = {}
    resolved = {}
    for topbuild, source in topbuilds:
        for builddep in source.builddeps or []:
            if builddep not in resolved:
                resolved[builddep] = find_buildorder_repo(db, builddep, projectversion_ids)
            repo = resolved[builddep]
            if repo and repo.id in copied and repo.id != topbuild.sourcerepository_id:
                waiting.setdefault(repo.id, set()).add(topbuild.sourcerepository_id)

    def dependants(repo_id):
        seen = set()
        todo = list(waiting.get(repo_id, ()))
        while todo:
            waiter = todo.pop()
            if waiter in seen or waiter == repo_id:
                continue
            seen.add(waiter)
            todo.extend(waiting.get(waiter, ()))
        return len(seen)

    return {repo_id: dependants(repo_id) for repo_id in waiting}


def _latest_project_builds(db, projectversion_id):
    """Return latest successful deb builds per source repo for a project version."""
    latest_builds_subq = db.query(
        func.max(Build.id).label("latest_id")
    ).filter(
        Build.projectversion_id == projectversion_id,
        Build.is_ci.is_(False),
        Build.sourcerepository_id.isnot(None),
        Build.buildtype == "deb",
        Build.buildstate == "successful",
    ).group_by(Build.sourcerepository_id)

    SourceBuild = aliased(Build)
    latest_upload_subq = db.query(
        func.max(Build.id).label("latest_id")
    ).join(SourceBuild, SourceBuild.id == Build.parent_id).filter(
        Build.projectversion_id == projectversion_id,
        Build.is_ci.is_(False),
        Build.sourcerepository_id.is_(None),
        Build.buildtype == "deb",
        Build.buildstate == "successful",
    ).group_by(SourceBuild.sourcename)

    union_subq = latest_builds_subq.union_all(latest_upload_subq).subquery()
    return (
        db.query(Build)
        .join(union_subq, Build.id == union_subq.c.latest_id)
        .order_by(Build.sourcename, Build.id.desc())
        .all()
    )


def _do_lock(projectversion_id: int, db: Session):
    pv = db.query(ProjectVersion).filter(ProjectVersion.id == projectversion_id).first()
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    for dep_id, _ in get_projectversion_deps(pv.id, db):
        dep = db.query(ProjectVersion).filter(ProjectVersion.id == dep_id).first()
        if dep and not dep.is_locked:
            raise HTTPException(status_code=400,
                                detail="Dependencies of given projectversion must be locked")
    pv.is_locked = True
    pv.ci_builds_enabled = False
    db.commit()
    logger.info("ProjectVersion '%s/%s' locked", pv.project.name, pv.name)
    return "Locked Project Version"


def _do_unlock(projectversion_id: int, db: Session):
    pv = db.query(ProjectVersion).filter(ProjectVersion.id == projectversion_id).first()
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    pv.is_locked = False
    pv.ci_builds_enabled = False
    db.commit()
    logger.info("ProjectVersion '%s/%s' unlocked", pv.project.name, pv.name)
    return "Unlocked Project Version"


def _do_overlay(name: str, projectversion_id: int, db: Session):
    if not name:
        raise HTTPException(status_code=400,
                            detail="No valid name for the projectversion received")
    if not is_name_valid(name):
        raise HTTPException(status_code=400, detail="Invalid project name")

    pv = db.query(ProjectVersion).filter(ProjectVersion.id == projectversion_id).first()
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")

    existing = db.query(ProjectVersion).filter(
        func.lower(ProjectVersion.name) == name.lower(),
        ProjectVersion.project_id == pv.project_id,
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Overlay already exists")

    overlay = ProjectVersion(
        name=name,
        project=pv.project,
        dependencies=[pv],
        mirror_architectures=pv.mirror_architectures,
        basemirror=pv.basemirror,
        description=pv.description,
        dependency_policy=pv.dependency_policy,
        ci_builds_enabled=pv.ci_builds_enabled,
        projectversiontype="overlay",
        baseprojectversion_id=pv.id,
    )
    db.add(overlay)
    db.commit()

    return overlay


# ---------------------------------------------------------------------------
# Get / Export
# ---------------------------------------------------------------------------

@router.get("/project/{project_name}/{project_version}")
def get_projectversion(
    project_name: str,
    project_version: str,
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_name, project_version, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.project.is_mirror:
        raise HTTPException(status_code=400, detail="Projectversion is mirror")
    return pv.data()


@router.get("/project/{project_name}/{project_version}/export")
def export_projectversion(
    project_name: str,
    project_version: str,
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_name, project_version, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.project.is_mirror:
        raise HTTPException(status_code=400, detail="Projectversion is mirror")

    query = db.query(ProjectVersion, SouRepProVer, SourceRepository).join(
        ProjectVersion, ProjectVersion.id == SouRepProVer.projectversion_id
    ).join(
        SourceRepository, SouRepProVer.sourcerepository_id == SourceRepository.id
    ).filter(ProjectVersion.name == pv.name).all()

    sourcerepositories_data = [
        {
            "id": sr.id,
            "name": sr.name,
            "url": sr.url,
            "run_lintian": srpv.run_lintian,
            "architectures": db2array(srpv.architectures),
        }
        for _pv, srpv, sr in query
    ]

    data_object = pv.data()
    data_object["sourcerepositories"] = sourcerepositories_data
    json_data = json.dumps(data_object, indent=4)

    filename = f"{pv.project.name}_{pv.name}.projectversion_export.json"
    return Response(
        content=json_data,
        media_type="application/json",
        headers={"Content-Disposition": f"Attachment; filename={filename}"},
    )


# ---------------------------------------------------------------------------
# APT Sources
# ---------------------------------------------------------------------------

@router.get("/project/{project_name}/{project_version}/aptsources",
            response_class=PlainTextResponse)
def get_aptsources(
    project_name: str,
    project_version: str,
    unstable: Optional[bool] = Query(default=False),
    internal: Optional[bool] = Query(default=False),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_name, project_version, db)
    if not pv:
        raise HTTPException(status_code=400, detail="projectversion not found")

    deps = [(pv.id, pv.ci_builds_enabled)] + get_projectversion_deps(pv.id, db)

    cfg = Configuration()
    apt_url = (None if internal else cfg.aptly.get("apt_url_public")) or cfg.aptly.get("apt_url")
    keyfile = cfg.aptly.get("key")

    sources = f"# APT Sources for project {pv.project.name} {pv.name}\n"
    sources += f"# GPG-Key: {apt_url}/{keyfile}\n"
    if not pv.is_basemirror and pv.basemirror:
        sources += "\n# Base Mirror\n"
        sources += "{}\n".format(pv.basemirror.get_apt_repo(internal=internal))
    sources += "\n# Project Sources\n"
    for dep_id, use_ci in deps:
        dep = db.query(ProjectVersion).filter(ProjectVersion.id == dep_id).first()
        if not dep:
            logger.error("projectsources: projectversion %d not found", dep_id)
            continue
        sources += "{}\n".format(dep.get_apt_repo(internal=internal))
        if unstable and use_ci and dep.ci_builds_enabled:
            sources += "{}\n".format(dep.get_apt_repo(dist="unstable", internal=internal))
    return sources


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------

def _projectversion_page(db, ids, q, page, page_size):
    """
    The dependencies or dependents with the given ids in one query (sorted like the candidates: projects before
    mirrors, then by name), with the build counts of the page in one query. Pages only if page or page_size is
    given (the web UI sends both; other callers get the whole list as before). total_result_count is the number
    of all matches.
    """
    query = db.query(ProjectVersion).join(Project).filter(ProjectVersion.id.in_(set(ids)))
    if q:
        # Project is joined: match "project/version" directly (ProjectVersion.fullname is a correlated subquery
        # on project, which SQLAlchemy correlates away here: "returned no FROM clauses")
        query = query.filter(func.concat(Project.name, "/", ProjectVersion.name).ilike(f"%{escape_for_like(q)}%"))
    query = query.order_by(Project.is_mirror, func.lower(Project.name), func.lower(ProjectVersion.name))
    total = query.count()
    if page or page_size:
        query = PaginationParams(page=page, page_size=page_size, per_page=None).apply(query)
    return {"total_result_count": total, "results": ProjectVersion.data_list(db, query.all())}


@router.get("/project/{project_id}/{projectversion_id}/dependencies")
def list_dependencies(
    project_id: str,
    projectversion_id: str,
    candidates: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    filter_name: Optional[str] = Query(default=None),
    page: Optional[int] = Query(default=None, ge=1),
    page_size: Optional[int] = Query(default=None, ge=1),
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")

    dep_ids = [d.id for d in pv.dependencies]

    if candidates:
        BaseMirror = aliased(ProjectVersion)
        cands = db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == pv.basemirror_id,
            ProjectVersion.id != pv.id,
            ProjectVersion.id.notin_(dep_ids),
        )
        dist_q = db.query(ProjectVersion).join(
            BaseMirror, BaseMirror.id == ProjectVersion.basemirror_id
        ).filter(
            ProjectVersion.dependency_policy == "distribution",
            BaseMirror.project_id == pv.basemirror.project_id,
            BaseMirror.id != pv.basemirror_id,
            ProjectVersion.id.notin_(dep_ids),
        )
        any_q = db.query(ProjectVersion).filter(
            ProjectVersion.dependency_policy == "any",
            ProjectVersion.id != pv.id,
            ProjectVersion.id.notin_(dep_ids),
        )
        if q:
            cands = cands.filter(ProjectVersion.fullname.ilike(f"%{escape_for_like(q)}%"))
            dist_q = dist_q.filter(ProjectVersion.fullname.ilike(f"%{escape_for_like(q)}%"))
            any_q = any_q.filter(ProjectVersion.fullname.ilike(f"%{escape_for_like(q)}%"))
        results = ProjectVersion.data_list(db, cands.all() + dist_q.all() + any_q.all())
        return {"total_result_count": len(results), "results": results}

    # existing dependencies (de-duplicated by the query); the web UI sends the filter as filter_name
    return _projectversion_page(db, dep_ids, q or filter_name, page, page_size)


class AddDependencyBody(BaseModel):
    dependency: str
    use_cibuilds: Optional[bool] = False


@router.post("/project/{project_id}/{projectversion_id}/dependencies")
def add_dependency(
    project_id: str,
    projectversion_id: str,
    body: AddDependencyBody,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.project.is_mirror:
        raise HTTPException(status_code=400, detail="Cannot add dependencies to a mirror")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Cannot add dependencies on a locked projectversion")

    dependency = get_projectversion_byname(body.dependency, db)
    if not dependency:
        raise HTTPException(status_code=400, detail="Dependency not found")
    if dependency.id == pv.id:
        raise HTTPException(status_code=400, detail="Cannot add dependency on itself")
    if dependency.is_basemirror:
        raise HTTPException(status_code=400, detail="Cannot add a basemirror as dependency")

    if dependency.dependency_policy == "strict":
        if dependency.basemirror_id != pv.basemirror_id:
            raise HTTPException(status_code=400,
                                detail="Cannot add dependency with different basemirror (strict policy)")
    elif dependency.dependency_policy == "distribution":
        if dependency.basemirror.project.id != pv.basemirror.project.id:
            raise HTTPException(status_code=400,
                                detail="Cannot add dependency from different distribution (distribution policy)")

    deps = get_projectversion_deps(dependency.id, db)
    dep_ids = [d[0] for d in deps]
    if pv.id in dep_ids:
        raise HTTPException(status_code=400, detail="Circular dependency detected")
    if dependency.id in dep_ids:
        raise HTTPException(status_code=400, detail="Dependency already exists")

    use_ci = False if dependency.project.is_mirror else body.use_cibuilds
    db.add(ProjectVersionDependency(
        projectversion_id=pv.id, dependency_id=dependency.id, use_cibuilds=use_ci
    ))
    db.commit()
    return "Dependency added"


@router.delete("/project/{project_id}/{projectversion_id}/dependency"
               "/{dependency_name}/{dependency_version}")
def remove_dependency(
    project_id: str,
    projectversion_id: str,
    dependency_name: str,
    dependency_version: str,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.project.is_mirror:
        raise HTTPException(status_code=400, detail="Cannot remove dependencies from a mirror")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    dependency = get_projectversion_byname(f"{dependency_name}/{dependency_version}", db)
    if not dependency or dependency not in pv.dependencies:
        raise HTTPException(status_code=400, detail="Dependency not found")

    pv.dependencies.remove(dependency)
    db.commit()
    return "Dependency deleted"


# ---------------------------------------------------------------------------
# Copy
# ---------------------------------------------------------------------------

class CopyBody(BaseModel):
    name: str
    description: Optional[str] = None
    dependency_policy: Optional[str] = None
    basemirror: Optional[str] = None
    baseproject: Optional[str] = None
    architectures: List[str]
    cibuilds: Optional[bool] = False
    buildlatest: Optional[bool] = False
    retention_successful_builds: Optional[int] = None
    retention_failed_builds: Optional[int] = None


@router.post("/project/{project_id}/{projectversion_id}/copy")
async def copy_projectversion(
    project_id: str,
    projectversion_id: str,
    body: CopyBody,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    if not is_name_valid(body.name):
        raise HTTPException(status_code=400, detail="Invalid project name!")
    if body.basemirror and "/" not in body.basemirror:
        raise HTTPException(status_code=400, detail="Invalid basemirror format (name/version)")
    if body.baseproject and "/" not in body.baseproject:
        raise HTTPException(status_code=400, detail="Invalid baseproject format (name/version)")
    if not body.architectures:
        raise HTTPException(status_code=400, detail="No architecture received")

    retention_ok = body.retention_successful_builds
    retention_fail = body.retention_failed_builds
    if retention_ok is None:
        row = db.query(MetaData).filter_by(name="retention_successful_builds").first()
        retention_ok = row.value if row else None
    if retention_fail is None:
        row = db.query(MetaData).filter_by(name="retention_failed_builds").first()
        retention_fail = row.value if row else None

    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=404, detail="Projectversion not found")

    existing = db.query(ProjectVersion).join(Project).filter(
        func.lower(ProjectVersion.name) == body.name.lower(),
        Project.id == pv.project_id,
    ).first()
    if existing:
        raise HTTPException(status_code=400, detail="Projectversion already exists.")

    err, bpv, bm = find_basemirror_or_baseproject(db, body.basemirror, body.baseproject)
    if err:
        raise HTTPException(status_code=400, detail=err)

    new_pv = pv.copy(db, body.name, body.description, body.dependency_policy,
                     bm.id, body.architectures, body.cibuilds, retention_ok, retention_fail)

    if body.baseproject:
        db.add(ProjectVersionDependency(
            projectversion_id=new_pv.id, dependency_id=bpv.id, use_cibuilds=False
        ))
        db.commit()

    # the copy build first, then the builds of the latest versions
    copy_build = Build(
        version=body.name, git_ref=None, ci_branch=None, is_ci=False,
        sourcename=f"Copy Project {pv.project.name}/{pv.name} to {pv.project.name}/{body.name}",
        buildstate="new", buildtype="copy_projectversion", title="Copy Projectversion",
        sourcerepository=None, maintainer=build_maintainer(db, current_user),
    )
    db.add(copy_build)
    db.commit()
    await copy_build.build_added()
    await copy_build.set_building()
    db.commit()

    src, dst = f"{pv.project.name}/{pv.name}", f"{new_pv.project.name}/{new_pv.name}"
    log = copy_build.log
    await log(f"I: copying projectversion {src} to {dst}\n")
    await log(f"I: base mirror: {new_pv.basemirror.project.name}/{new_pv.basemirror.name}\n")
    await log(f"I: architectures: {', '.join(body.architectures)}\n")
    if body.dependency_policy:
        await log(f"I: dependency policy: {body.dependency_policy}\n")
    deps = ", ".join(f"{d.project.name}/{d.name}" for d in new_pv.dependencies)
    await log(f"I: dependencies: {deps or 'none'}\n")
    skipped = [f"{d.project.name}/{d.name}" for d in pv.dependencies if d not in new_pv.dependencies]
    if skipped:
        await log(f"W: dependencies not copied (dependency policy of the other base mirror): {', '.join(skipped)}\n")
    await log(f"I: source repositories: {len(new_pv.sourcerepositories)}\n")
    for repo in new_pv.sourcerepositories:
        await log(f"I:   {repo.name} ({repo.url})\n")
    await log(f"I: CI builds: {'enabled' if body.cibuilds else 'disabled'}, retention: keep {retention_ok} successful"
              f" versions, failed builds {retention_fail} days\n")

    # the rebuilds are new top builds with the copy as target, the pickup starts them. They are committed after the
    # init of the repositories is queued: the aptly queue runs it before their publish (order per projectversion)
    builds = []
    if not body.buildlatest:
        await log("I: no rebuild of the latest versions requested, the new repository stays empty\n")
    else:
        await log("I: rebuilding the latest versions of the source repositories:\n")
        topbuilds = []
        for latest_build in _latest_project_builds(db, pv.id):
            topbuild = latest_build.parent.parent
            if topbuild.sourcerepository is None:
                await log(f"W:   {topbuild.sourcename} {topbuild.version}: uploaded build, not rebuilt\n")
                continue
            if topbuild.sourcerepository not in new_pv.sourcerepositories:
                continue
            topbuilds.append((topbuild, latest_build.parent))
        # most dependants first: the ids follow this order, the pickup and the scheduler start builds in id order
        # within a priority, so the builds that others wait for are built first
        dependants = _copy_dependants(db, pv, topbuilds)
        topbuilds.sort(key=lambda t: (-dependants.get(t[0].sourcerepository_id, 0), t[0].sourcename))
        for topbuild, _ in topbuilds:
            build = Build(
                version=topbuild.version, git_ref=topbuild.git_ref,
                ci_branch=topbuild.ci_branch, is_ci=False, sourcename=topbuild.sourcename,
                buildstate="new", buildtype="build", title="Molior Build",
                sourcerepository=topbuild.sourcerepository, maintainer=None,
                targets=array2db([f"{new_pv.project.name}/{new_pv.name}"]), force_ci=False,
            )
            db.add(build)
            db.flush()  # the id in this order
            builds.append(build)
        for build in builds:
            count = dependants.get(build.sourcerepository_id, 0)
            await log(f"I:   {build.sourcename} {build.version} (build #{build.id}, {count} waiting)\n")
        if not builds:
            await log("I:   no successful builds found\n")

    trigger_builds = [build.id for build in builds]
    await scheduler.init_repository(bm.project.name, bm.name, pv.project.name, body.name,
                                    body.architectures, trigger_builds, copy_build.id)
    db.commit()
    for build in builds:
        await build.build_added()
    return {"build_id": copy_build.id, "rebuild_ids": trigger_builds}


# ---------------------------------------------------------------------------
# Lock / Unlock / Overlay / Snapshot
# ---------------------------------------------------------------------------

@router.post("/project/{project_id}/{projectversion_id}/lock")
def lock_projectversion(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.basemirror.external_repo:
        raise HTTPException(status_code=400,
                            detail="Projectversion is based on external mirror")
    return _do_lock(pv.id, db)


@router.post("/project/{project_id}/{projectversion_id}/unlock")
def unlock_projectversion(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.basemirror.external_repo:
        raise HTTPException(status_code=400,
                            detail="Projectversion is based on external mirror")
    return _do_unlock(pv.id, db)


class NameBody(BaseModel):
    name: str


@router.post("/project/{project_id}/{projectversion_id}/overlay")
async def overlay_projectversion(
    project_id: str,
    projectversion_id: str,
    body: NameBody,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    overlay = _do_overlay(body.name, pv.id, db)
    bm = overlay.basemirror
    await scheduler.init_repository(bm.project.name, bm.name, overlay.project.name, overlay.name,
                                    db2array(overlay.mirror_architectures), [])
    return {"id": overlay.id, "name": overlay.name}


@router.post("/project/{project_id}/{projectversion_id}/snapshot")
async def snapshot_projectversion(
    project_id: str,
    projectversion_id: str,
    body: NameBody,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.basemirror.external_repo:
        raise HTTPException(status_code=400, detail="Projectversion is based on external mirror")
    if pv.projectversiontype == "snapshot":
        raise HTTPException(status_code=400, detail="Cannot snapshot snapshots")
    if not is_name_valid(body.name):
        raise HTTPException(status_code=400, detail="Invalid project name")

    if db.query(ProjectVersion).join(Project).filter(
        func.lower(ProjectVersion.name) == body.name.lower(),
        Project.id == pv.project_id,
    ).first():
        raise HTTPException(status_code=400,
                            detail=f"Projectversion '{body.name}' already exists")

    for dep in pv.dependencies:
        if not dep.is_locked:
            raise HTTPException(
                status_code=400,
                detail=f"Dependency '{dep.project.name}/{dep.name}' is not locked",
            )

    latest_debbuilds_ids = []
    for latest_build in _latest_project_builds(db, pv.id):
        for debbuild in latest_build.parent.children:
            if debbuild.projectversion_id != pv.id:
                continue
            if not debbuild.debianpackages:
                raise HTTPException(
                    status_code=400,
                    detail=f"No debian packages found for {debbuild.sourcename}/{debbuild.version}",
                )
            latest_debbuilds_ids.append(debbuild.id)

    if not latest_debbuilds_ids:
        raise HTTPException(status_code=400, detail="No snapshotable builds found")

    new_pv = ProjectVersion(
        name=body.name,
        project=pv.project,
        dependencies=pv.dependencies,
        mirror_architectures=pv.mirror_architectures,
        basemirror_id=pv.basemirror_id,
        sourcerepositories=pv.sourcerepositories,
        ci_builds_enabled=False,
        is_locked=True,
        projectversiontype="snapshot",
        baseprojectversion_id=pv.id,
        dependency_policy=pv.dependency_policy,
    )
    db.add(new_pv)
    db.flush()

    for repo in new_pv.sourcerepositories:
        old_srpv = db.query(SouRepProVer).filter(
            SouRepProVer.sourcerepository_id == repo.id,
            SouRepProVer.projectversion_id == pv.id,
        ).first()
        new_srpv = db.query(SouRepProVer).filter(
            SouRepProVer.sourcerepository_id == repo.id,
            SouRepProVer.projectversion_id == new_pv.id,
        ).first()
        if old_srpv and new_srpv:
            new_srpv.architectures = old_srpv.architectures

    db.commit()

    await scheduler.snapshot_repository(pv.basemirror.project.name, pv.basemirror.name,
                                        pv.project.name, pv.name,
                                        db2array(pv.mirror_architectures),
                                        new_pv.name, new_pv.id, latest_debbuilds_ids)
    return {"id": new_pv.id, "name": new_pv.name}


# ---------------------------------------------------------------------------
# Delete project version
# ---------------------------------------------------------------------------

@router.delete("/project/{project_id}/{projectversion_id}")
async def delete_projectversion(
    project_id: str,
    projectversion_id: str,
    forceremoval: Optional[bool] = Query(default=False),
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    blocking = [
        f"{d.project.name}/{d.name}"
        for d in pv.dependents
        if not d.is_deleted
    ]
    if blocking:
        raise HTTPException(
            status_code=400,
            detail="Projectversions '{}' are still depending on this version".format(
                ", ".join(blocking)
            ),
        )

    if forceremoval:
        if not current_user.is_admin:
            raise HTTPException(status_code=403, detail="Admin privileges required")
        # abort all unfinished builds first (the abort runs at once, the delete waits in the aptly queue)
        await scheduler.abort_projectversion(pv.id)
    else:
        active = db.query(Build).filter(
            Build.projectversion_id == pv.id,
            Build.buildtype == "deb",
            or_(
                Build.buildstate == "needs_build",
                Build.buildstate == "scheduled",
                Build.buildstate == "building",
                Build.buildstate == "needs_publish",
                Build.buildstate == "publishing",
            ),
        ).first()
        if active:
            raise HTTPException(status_code=400,
                                detail="Builds are still running, cannot delete")

    pv.is_deleted = True
    pv.is_locked = True
    pv.ci_builds_enabled = False

    delete_build = Build(
        version=pv.name, git_ref=None, ci_branch=None, is_ci=False,
        sourcename=f"Delete Project {pv.project.name}/{pv.name}",
        buildstate="new", buildtype="delete_projectversion", title="Delete Projectversion",
        sourcerepository=None, maintainer=build_maintainer(db, current_user),
    )
    db.add(delete_build)
    db.commit()
    await delete_build.build_added()
    await delete_build.set_building()
    db.commit()

    await scheduler.delete_repository(pv.id, delete_build.id)
    return {"build_id": delete_build.id}


# ---------------------------------------------------------------------------
# Abort / retry all builds (admin)
# ---------------------------------------------------------------------------

@router.post("/project/{project_id}/{projectversion_id}/abort")
async def abort_projectversion_builds(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    logger.info("aborting all builds of projectversion %d", pv.id)
    await scheduler.abort_projectversion(pv.id)
    return "Abort initiated"


@router.post("/project/{project_id}/{projectversion_id}/retry")
async def retry_projectversion_builds(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    failed = ["build_failed", "publish_failed"]
    debs = db.query(Build).filter(
        Build.projectversion_id == pv.id,
        Build.buildtype == "deb",
        Build.buildstate.in_(failed),
        or_(Build.is_deleted.is_(None), Build.is_deleted.is_(False)),
    ).all()
    # source builds of this projectversion (the array may contain several projectversions)
    sources = db.query(Build).filter(
        Build.buildtype == "source",
        Build.buildstate.in_(failed),
        or_(Build.is_deleted.is_(None), Build.is_deleted.is_(False)),
        text("%d = ANY(build.projectversions)" % pv.id),
    ).all()

    tasks = []
    for build in debs + sources:
        oldstate = build.buildstate
        await build.set_needs_build()
        tasks.append([build.id, oldstate, False])
    db.commit()

    for task in tasks:
        await scheduler.rebuild(*task)
    if debs:
        await scheduler.schedule()
    logger.info("retrying %d deb and %d source builds of projectversion %d", len(debs), len(sources), pv.id)
    return {"deb_builds": len(debs), "source_builds": len(sources)}


def _rerelease_data(candidate):
    return {"repository_id": candidate["repository"].id, "repository": candidate["repository"].url,
            "sourcename": candidate["sourcename"], "version": candidate["version"],
            "commit": candidate["commit"], "is_ci": candidate["is_ci"], "new_version": candidate["new_version"],
            "skipped": candidate["skipped"]}


def _rerelease_pv(project_id, projectversion_id, db):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")
    return pv


@router.get("/project/{project_id}/{projectversion_id}/rerelease")
def list_rerelease(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    """The out of date builds a re-release would build again, with their new version (rerelease_candidates)."""
    pv = _rerelease_pv(project_id, projectversion_id, db)
    return {"results": [_rerelease_data(c) for c in rerelease_candidates(db, pv)]}


@router.post("/project/{project_id}/{projectversion_id}/rerelease")
async def rerelease_builds(
    project_id: str,
    projectversion_id: str,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    """
    Builds the out of date builds of this projectversion again (rerelease_candidates): per repository the latest
    release as <version>+u<N> and the latest CI build after it as a new CI build, each from the exact commit of the
    build. Uses the build trigger with a version (POST /api/build): PrepareBuilds writes the version to
    debian/changelog (CI builds: plus the CI suffix).
    """
    if maintenance_active(db):
        raise HTTPException(status_code=503, detail="Maintenance Mode")
    pv = _rerelease_pv(project_id, projectversion_id, db)
    builds = []
    candidates = rerelease_candidates(db, pv)
    for candidate in candidates:
        if candidate["skipped"]:
            continue
        repo = candidate["repository"]
        is_ci = candidate["is_ci"]
        build = Build(
            version=None, git_ref=candidate["commit"], ci_branch=candidate.get("ci_branch"), is_ci=is_ci,
            sourcename=repo.name, buildstate="new", buildtype="build", title="Molior Build", sourcerepository=repo,
            maintainer=None, targets=array2db([f"{pv.project.name}/{pv.name}"]), force_ci=is_ci,
            force_release=not is_ci, force_version=candidate["force_version"], requested_by=current_user.username,
        )
        db.add(build)
        # one INSERT per build: SQLAlchemy sends several rows of one flush as one INSERT with VARCHAR parameters,
        # which PostgreSQL refuses for the array columns (build.targets is varchar[])
        db.flush()
        builds.append(build)
    db.commit()
    for build in builds:
        await build.build_added()
    if builds:
        await scheduler.pickup()  # prepares them when the repositories are ready
    logger.info("re-releasing %d builds of projectversion %d", len(builds), pv.id)
    return {"build_ids": [build.id for build in builds],
            "skipped": [_rerelease_data(c) for c in candidates if c["skipped"]]}


# ---------------------------------------------------------------------------
# Dependents
# ---------------------------------------------------------------------------

@router.get("/project/{project_id}/{projectversion_id}/dependents")
def list_dependents(
    project_id: str,
    projectversion_id: str,
    candidates: Optional[bool] = Query(default=None),
    q: Optional[str] = Query(default=None),
    filter_name: Optional[str] = Query(default=None),
    page: Optional[int] = Query(default=None, ge=1),
    page_size: Optional[int] = Query(default=None, ge=1),
    current_user: CurrentUser = Depends(authenticated),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")

    dep_ids = [d.id for d in pv.dependents]

    if candidates:
        BaseMirror = aliased(ProjectVersion)
        cands = db.query(ProjectVersion).filter(
            ProjectVersion.basemirror_id == pv.basemirror_id,
            ProjectVersion.id != pv.id,
            ProjectVersion.id.notin_(dep_ids),
        )
        dist_q = db.query(ProjectVersion).join(
            BaseMirror, BaseMirror.id == ProjectVersion.basemirror_id
        ).filter(
            ProjectVersion.dependency_policy == "distribution",
            BaseMirror.project_id == pv.basemirror.project_id,
            BaseMirror.id != pv.basemirror_id,
            ProjectVersion.id.notin_(dep_ids),
        )
        any_q = db.query(ProjectVersion).filter(
            ProjectVersion.dependency_policy == "any",
            ProjectVersion.id != pv.id,
            ProjectVersion.id.notin_(dep_ids),
        )
        union = cands.union(dist_q, any_q).join(Project).order_by(
            Project.is_mirror, func.lower(Project.name), func.lower(ProjectVersion.name)
        )
        if q:
            union = union.filter(ProjectVersion.fullname.ilike(f"%{q}%"))
        results = ProjectVersion.data_list(db, union.all())
        return {"total_result_count": len(results), "results": results}

    # the web UI sends the filter as filter_name
    return _projectversion_page(db, dep_ids, q or filter_name, page, page_size)


# ---------------------------------------------------------------------------
# Repositories (list, add, get, edit, remove)
# ---------------------------------------------------------------------------

@router.get("/project/{project_id}/{projectversion_id}/repositories")
def list_repositories(
    project_id: str,
    projectversion_id: str,
    filter_url: Optional[str] = Query(default=""),
    pagination: PaginationParams = Depends(),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")

    query = db.query(SourceRepository, SouRepProVer).filter(
        SouRepProVer.sourcerepository_id == SourceRepository.id,
        SouRepProVer.projectversion_id == pv.id,
    ).filter(SourceRepository.projectversions.any(id=pv.id))

    if filter_url:
        query = query.filter(SourceRepository.url.ilike(f"%{filter_url}%"))

    count = query.count()
    query = query.order_by(SourceRepository.name)
    results_raw = pagination.apply(query).all()

    def _last_gitref(repo):
        b = db.query(Build).filter(
            Build.sourcerepository_id == repo.id,
            Build.buildtype == "source",
        ).order_by(Build.id.desc()).first()
        return b.git_ref if b else None

    def _last_build(repo):
        return db.query(Build).filter(
            Build.sourcerepository_id == repo.id,
            Build.projectversion_id == pv.id,
            Build.buildtype == "deb",
        ).order_by(Build.id.desc()).first()

    def _last_successful_build(repo):
        return db.query(Build).filter(
            Build.sourcerepository_id == repo.id,
            Build.projectversion_id == pv.id,
            Build.buildtype == "deb",
            Build.buildstate == "successful",
        ).order_by(Build.id.desc()).first()

    results = []
    for repo, srpv in results_raw:
        entry = {
            "id": repo.id,
            "name": repo.name,
            "url": repo.url,
            "state": repo.state,
            "last_gitref": _last_gitref(repo),
            "architectures": db2array(srpv.architectures),
            "run_lintian": srpv.run_lintian,
        }
        build = _last_build(repo)
        if build:
            entry["last_build"] = {
                "id": build.id, "version": build.version,
                "buildstate": build.buildstate, "sourcename": build.sourcename,
            }
            if build.buildstate != "successful":
                suc = _last_successful_build(repo)
                if suc:
                    entry["last_successful_build"] = {
                        "id": suc.id, "version": suc.version,
                        "buildstate": suc.buildstate, "sourcename": suc.sourcename,
                    }
        results.append(entry)

    return {"total_result_count": count, "results": results}


class AddRepositoryBody(BaseModel):
    url: str
    architectures: List[str]
    startbuild: Optional[bool] = True
    run_lintian: Optional[bool] = False


@router.post("/project/{project_id}/{projectversion_id}/repositories")
async def add_repository(
    project_id: str,
    projectversion_id: str,
    body: AddRepositoryBody,
    current_user: CurrentUser = Depends(require_role(["member", "owner"])),
    db: Session = Depends(get_db),
):
    from ....giturl import parse_git_url, GitUrlError

    if not body.url:
        raise HTTPException(status_code=400, detail="No URL received")
    if not body.architectures:
        raise HTTPException(status_code=400, detail="No architectures received")

    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    try:
        repoinfo = parse_git_url(body.url)
    except GitUrlError:
        raise HTTPException(status_code=400, detail="Invalid git URL")

    for arch in body.architectures:
        if arch not in db2array(pv.mirror_architectures):
            raise HTTPException(status_code=400, detail=f"Invalid architecture: {arch}")

    repo = db.query(SourceRepository).filter(SourceRepository.url == body.url).first()
    if not repo:
        q = db.query(SourceRepository).filter(or_(
            SourceRepository.url.ilike(
                f"%{repoinfo.resource}%{repoinfo.owner}%/{repoinfo.name}"
            ),
            SourceRepository.url.ilike(
                f"%{repoinfo.resource}%{repoinfo.owner}%/{repoinfo.name}.git"
            ),
        ))
        if q.count() >= 1:
            repo = q.first()
            logger.info("found similar repo %s", repo.url)
        else:
            repo = SourceRepository(url=body.url, name=repoinfo.name.lower(), state="new")
            db.add(repo)

    already_attached = repo in pv.sourcerepositories
    if not already_attached:
        pv.sourcerepositories.append(repo)
        db.commit()

    srpv = db.query(SouRepProVer).filter(
        SouRepProVer.sourcerepository_id == repo.id,
        SouRepProVer.projectversion_id == pv.id,
    ).first()
    if not already_attached:
        srpv.architectures = array2db(body.architectures)
    srpv.run_lintian = body.run_lintian
    db.commit()

    if repo.state == "new":
        build = Build(
            version=None, git_ref=None, ci_branch=None, is_ci=None,
            sourcename=repo.name, buildstate="new", buildtype="build", title="Molior Build",
            sourcerepository=repo, maintainer=None,
        )
        db.add(build)
        repo.set_cloning()  # with the top build: the pickup starts it when the clone has ended
        db.commit()
        await build.build_added()
        await scheduler.clone(build.id, repo.id)
    elif body.startbuild:
        build = Build(
            version=None, git_ref=None, ci_branch=None, is_ci=None,
            sourcename=repo.name, buildstate="new", buildtype="build", title="Molior Build",
            sourcerepository=repo, maintainer=None,
        )
        db.add(build)
        db.commit()
        await build.build_added()
        await scheduler.pickup()  # builds the latest tag when the repository is ready

    return "SourceRepository added"


@router.get("/project/{project_id}/{projectversion_id}/repository/{sourcerepository_id}")
def get_repository(
    project_id: str,
    projectversion_id: str,
    sourcerepository_id: int,
    current_user: CurrentUser = Depends(require_role(["member", "owner"])),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=404, detail="Project not found")

    srpv = db.query(SouRepProVer).filter(
        SouRepProVer.sourcerepository_id == sourcerepository_id,
        SouRepProVer.projectversion_id == pv.id,
    ).first()
    if not srpv:
        raise HTTPException(status_code=404, detail="SourceRepository not found in project")

    repo = db.query(SourceRepository).filter(
        SourceRepository.id == sourcerepository_id
    ).first()
    return {
        "id": repo.id, "name": repo.name, "url": repo.url, "state": repo.state,
        "architectures": db2array(srpv.architectures),
        "run_lintian": srpv.run_lintian,
    }


class EditRepositoryBody(BaseModel):
    architectures: List[str]
    run_lintian: Optional[bool] = False


@router.put("/project/{project_id}/{projectversion_id}/repository/{sourcerepository_id}")
def update_repository(
    project_id: str,
    projectversion_id: str,
    sourcerepository_id: int,
    body: EditRepositoryBody,
    current_user: CurrentUser = Depends(require_role(["member", "owner"])),
    db: Session = Depends(get_db),
):
    if not body.architectures:
        raise HTTPException(status_code=400, detail="No architectures received")

    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=404, detail="Project not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    for arch in body.architectures:
        if arch not in db2array(pv.mirror_architectures):
            raise HTTPException(status_code=400,
                                detail=f"Architecture not supported in this projectversion: {arch}")

    srpv = db.query(SouRepProVer).filter(
        SouRepProVer.sourcerepository_id == sourcerepository_id,
        SouRepProVer.projectversion_id == pv.id,
    ).first()
    if not srpv:
        raise HTTPException(status_code=404, detail="SourceRepository not found in project")

    srpv.architectures = array2db(body.architectures)
    srpv.run_lintian = body.run_lintian
    db.commit()
    return "SourceRepository changed"


@router.delete("/project/{project_id}/{projectversion_id}/repository/{sourcerepository_id}")
def remove_repository(
    project_id: str,
    projectversion_id: str,
    sourcerepository_id: int,
    current_user: CurrentUser = Depends(require_role(["member", "owner"])),
    db: Session = Depends(get_db),
):
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    repo = db.query(SourceRepository).filter(
        SourceRepository.id == sourcerepository_id
    ).first()
    if not repo:
        raise HTTPException(status_code=400,
                            detail=f"Sourcerepository {sourcerepository_id} not found")

    srpv = db.query(SouRepProVer).filter(
        SouRepProVer.sourcerepository_id == sourcerepository_id,
        SouRepProVer.projectversion_id == pv.id,
    ).first()
    if not srpv:
        raise HTTPException(status_code=400,
                            detail="Could not find the sourcerepository for the projectversion")

    pv.sourcerepositories.remove(repo)
    db.commit()
    return "Sourcerepository removed from projectversion"


# ---------------------------------------------------------------------------
# S3 publish
# ---------------------------------------------------------------------------


class S3Body(BaseModel):
    publish_s3: bool = False
    s3_endpoint: Optional[str] = None
    s3_path: Optional[str] = None


@router.post("/project/{project_id}/{projectversion_id}/s3", status_code=201)
async def publish_s3(
    project_id: str,
    projectversion_id: str,
    body: S3Body,
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    """Configure publishing to S3 for a project version."""
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    if maintenance_active(db):
        raise HTTPException(status_code=503, detail="Maintenance mode")

    old_publish = pv.publish_s3
    old_endpoint = pv.s3_endpoint
    old_path = pv.s3_path

    pv.publish_s3 = body.publish_s3
    pv.s3_endpoint = body.s3_endpoint
    pv.s3_path = body.s3_path
    db.commit()

    if body.publish_s3 and not old_publish:
        await scheduler.publish_s3(pv.id)
    elif not body.publish_s3 and old_publish:
        await scheduler.remove_s3(pv.id, old_endpoint, old_path)
    elif body.publish_s3 and old_publish:
        if old_endpoint != body.s3_endpoint or old_path != body.s3_path:
            await scheduler.remove_s3(pv.id, old_endpoint, old_path)
            await scheduler.publish_s3(pv.id)

    return {"ok": True}


@router.get("/s3")
async def s3_endpoints(
    current_user: CurrentUser = Depends(require_role("admin")),
):
    """List configured S3 endpoints from Aptly."""
    aptly = get_aptly_connection()
    data = await aptly.s3_endpoints()
    return data


# ---------------------------------------------------------------------------
# External build upload
# ---------------------------------------------------------------------------


def _upload_arch_ok(arch, architectures):
    """An uploaded file must be for an architecture of the projectversion, or for all (built as amd64).
    Without architectures in the projectversion nothing is checked."""
    return arch == "all" or not architectures or arch in architectures


async def _finalize_extbuild(build_id, projectversion_id, srcbuild_id, files, architectures=()):
    """Process uploaded external build files and trigger publishing.

    Files for an architecture that is not in architectures (of the projectversion) are skipped with an error in the
    build log."""
    cfg = Configuration()
    buildout_path = Path(cfg.working_dir) / "buildout"
    build_version = None
    sourcename = None
    source_pkg = None
    dsc_file = None
    source_upload = False
    has_changes_file = False
    has_buildinfo_file = False
    changes_file = None
    logs = []

    async def get_debbuild(arch, version, srcbuild_id, projectversion_id):
        if arch == "all":
            arch = "amd64"
        with _bg_session() as db:
            debbuild = db.query(Build).filter(
                Build.version == version,
                Build.buildstate == "new",
                Build.buildtype == "deb",
                Build.parent_id == srcbuild_id,
                Build.projectversion_id == projectversion_id,
                Build.architecture == arch,
            ).first()
            if not debbuild:
                debbuild = Build(
                    version=version, git_ref=None, ci_branch=None, is_ci=False,
                    sourcename="external build upload", buildstate="new",
                    buildtype="deb", title="External Debian Package Upload", parent_id=srcbuild_id,
                    sourcerepository=None, maintainer=None,
                    projectversion_id=projectversion_id, architecture=arch,
                )
                db.add(debbuild)
                db.commit()
                await debbuild.build_added()
            return debbuild.id

    with _bg_session() as db:
        build = db.query(Build).filter(Build.id == build_id).first()
        if not build:
            await buildlog(build_id, "E: build not found: '%d'\n" % build_id)
            return False
        await build.log("I: Receiving uploaded files\n")

    for filename, tmp_path in files:
        # sanitise
        for ch in ("/", "$", "`", "'", '"', "\\"):
            filename = filename.replace(ch, "")

        await buildlog(build_id, " - %s\n" % filename)

        destbuild_id = None
        arch = pkgname = version = None

        if filename.endswith(".deb"):
            s = filename[:-4].split("_", 3)
            if len(s) != 3:
                logs.append("W: invalid filename: '%s'\n" % filename)
                continue
            pkgname, version, arch = s
            if not _upload_arch_ok(arch, architectures):
                logs.append("E: invalid architecture: '%s'\n" % arch)
                Path(tmp_path).unlink(missing_ok=True)
                continue
            destbuild_id = await get_debbuild(arch, version, srcbuild_id, projectversion_id)

        elif filename.endswith(".changes"):
            s = filename[:-8].split("_", 3)
            if len(s) != 3:
                logs.append("W: invalid filename: '%s'\n" % filename)
                continue
            pkgname, version, arch = s
            arch = arch.split(".")[0]
            if not _upload_arch_ok(arch, architectures):
                logs.append("E: invalid architecture: '%s'\n" % arch)
                Path(tmp_path).unlink(missing_ok=True)
                continue
            has_changes_file = True
            if not sourcename:
                sourcename = pkgname
            destbuild_id = await get_debbuild(arch, version, srcbuild_id, projectversion_id)
            changes_file = buildout_path / str(destbuild_id) / filename

        elif filename.endswith(".buildinfo"):
            s = filename[:-10].split("_", 3)
            if len(s) != 3:
                logs.append("W: invalid filename: '%s'\n" % filename)
                continue
            pkgname, version, arch = s
            arch = arch.split(".")[0]
            if not _upload_arch_ok(arch, architectures):
                logs.append("E: invalid architecture: '%s'\n" % arch)
                Path(tmp_path).unlink(missing_ok=True)
                continue
            has_buildinfo_file = True
            if not sourcename:
                sourcename = pkgname
            destbuild_id = await get_debbuild(arch, version, srcbuild_id, projectversion_id)

        elif filename.endswith(".dsc"):
            s = filename[:-4].split("_", 2)
            if len(s) != 2:
                logs.append("W: invalid filename: '%s'\n" % filename)
                continue
            dsc_file = filename
            pkgname, version = s
            destbuild_id = srcbuild_id
            if not sourcename:
                sourcename = pkgname

        elif filename.endswith(".tar.gz") or filename.endswith(".tar.xz"):
            if source_upload:
                logs.append("W: only one source package allowed: '%s'\n" % filename)
                continue
            source_pkg = filename
            ext_len = 7 if filename.endswith(".tar.gz") else 7  # .tar.xz is also 7
            s = filename[:-ext_len].split("_", 2)
            if len(s) == 2:
                pkgname, version = s
                destbuild_id = srcbuild_id
                source_upload = True
                if not sourcename:
                    sourcename = pkgname
        else:
            logs.append("W: ignoring unknown file type: '%s'\n" % filename)
            continue

        if not build_version:
            build_version = version
        elif version != build_version:
            logs.append("E: version mismatch in uploaded files: '%s'\n" % version)
            shutil.rmtree(str(buildout_path / str(build_id)), ignore_errors=True)
            return False

        # move temp file to destination
        if destbuild_id is not None:
            dest_dir = buildout_path / str(destbuild_id)
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(tmp_path), str(dest_dir / filename))
        else:
            Path(tmp_path).unlink(missing_ok=True)

    with _bg_session() as db:
        build = db.query(Build).filter(Build.id == build_id).first()
        srcbuild = db.query(Build).filter(Build.id == srcbuild_id).first()
        debbuilds = db.query(Build).filter(Build.parent_id == srcbuild_id).all()

        for log in logs:
            await buildlog(build_id, log)

        await buildlog(build_id, "I: Verifying uploaded files...\n")

        if not has_changes_file:
            await buildlog(build_id, "E: Missing *.changes file\n")
            await build.set_failed()
            await srcbuild.set_failed()
            for deb in debbuilds:
                await deb.set_failed()
            db.commit()
            return False

        if not has_buildinfo_file:
            await buildlog(build_id, "E: Missing *.buildinfo file\n")
            await build.set_failed()
            await srcbuild.set_failed()
            for deb in debbuilds:
                await deb.set_failed()
            db.commit()
            return False

        await buildlog(build_id, "I: Found external build: %s/%s\n" % (sourcename, build_version))

        if source_upload and dsc_file and changes_file:
            from launchy import Launchy

            async def outh(line):
                if line.strip():
                    logger.info(line)

            d = dsc_file.replace(".", "\\.")
            s = source_pkg.replace(".", "\\.")
            cmd = "sed -i -e '/%s$/d' -e '/%s$/d' %s" % (d, s, changes_file)
            process = Launchy(cmd, outh, outh)
            await process.launch()
            await process.wait()

        build.sourcename = sourcename
        srcbuild.sourcename = sourcename
        for deb in debbuilds:
            deb.sourcename = sourcename
        build.version = build_version
        srcbuild.version = build_version
        db.commit()

        existing = db.query(Build).filter(
            Build.buildtype == "build",
            Build.sourcerepository_id.is_(None),
            Build.projectversion_id == projectversion_id,
            Build.buildstate == "successful",
            Build.is_deleted.is_(False),
            Build.sourcename == sourcename,
            Build.version == build_version,
        ).first()
        error = None
        if existing:
            error = "E: build for %s/%s already exists\n" % (sourcename, build_version)
        else:
            # prevent releasing older versions, as for the builds from git
            higher = await older_version(db, build_version, projectversion_id, sourcename=sourcename,
                                         exclude_parent_id=srcbuild_id)
            if higher:
                error = "E: version %s is lower than existing %s\n" % (build_version, higher)
        if error:
            await buildlog(build_id, error)
            await build.set_failed()
            await buildlogtitle(build_id, "Done", no_footer_newline=True, no_header_newline=False)
            await srcbuild.set_failed()
            for deb in debbuilds:
                await deb.set_failed()
            db.commit()
            return False

        await build.set_building()
        db.commit()

        if source_upload:
            await srcbuild.set_needs_publish()
            db.commit()
            await srcbuild.log("I: verifying source package\n")
            await scheduler.publish(srcbuild.id)
        else:
            await srcbuild.log("W: no source package to publish\n")
            await srcbuild.set_nothing_done()
            db.commit()
            await buildlogtitle(srcbuild.id, "Done", no_footer_newline=True, no_header_newline=True)
            await buildlogdone(srcbuild.id)

        for deb in debbuilds:
            await deb.set_needs_publish()
            db.commit()
            await deb.log("I: verifying debian packages\n")
            await scheduler.publish(deb.id)

    return True


@router.post("/project/{project_id}/{projectversion_id}/extbuild", status_code=201)
async def extbuild(
    project_id: str,
    projectversion_id: str,
    background_tasks: BackgroundTasks,
    files: List[UploadFile] = File(...),
    current_user: CurrentUser = Depends(require_role("owner")),
    db: Session = Depends(get_db),
):
    """Accept external build artefacts (.deb, .changes, .buildinfo, .dsc, .tar.gz/.xz)."""
    pv = resolve_projectversion(project_id, projectversion_id, db)
    if not pv:
        raise HTTPException(status_code=400, detail="Projectversion not found")
    if pv.project.is_mirror:
        raise HTTPException(status_code=400, detail="Cannot upload to a mirror")
    if pv.is_locked:
        raise HTTPException(status_code=400, detail="Projectversion is locked")

    if maintenance_active(db):
        raise HTTPException(status_code=503, detail="Maintenance mode")

    build = Build(
        version=None, git_ref=None, ci_branch=None, is_ci=False,
        sourcename="external build upload", buildstate="new", buildtype="build", title="External Build Upload",
        sourcerepository=None, maintainer=None, projectversion_id=pv.id,
    )
    db.add(build)
    db.commit()
    await build.build_added()

    srcbuild = Build(
        version="unknown", git_ref=None, ci_branch=None, is_ci=False,
        sourcename="external build upload", buildstate="new", buildtype="source", title="External Source Upload",
        parent_id=build.id, sourcerepository=None, maintainer=None,
        projectversion_id=pv.id, projectversions=array2db([str(pv.id)]),
    )
    db.add(srcbuild)
    db.commit()
    await srcbuild.build_added()

    # Buffer uploaded files to temp paths so we can close the request
    cfg = Configuration()
    upload_dir = Path(cfg.working_dir) / "upload"
    upload_dir.mkdir(parents=True, exist_ok=True)
    buffered = []
    try:
        for f in files:
            with tempfile.NamedTemporaryFile(dir=upload_dir, delete=False) as tmp:
                tmp_path = Path(tmp.name)
                while True:
                    chunk = await f.read(1 << 20)
                    if not chunk:
                        break
                    tmp.write(chunk)
            buffered.append((f.filename, tmp_path))
    except Exception as exc:
        logger.exception(exc)
        raise HTTPException(status_code=500, detail="Upload failed")

    background_tasks.add_task(
        _finalize_extbuild, build.id, pv.id, srcbuild.id, buffered, db2array(pv.mirror_architectures)
    )

    return {"build_id": build.id}
