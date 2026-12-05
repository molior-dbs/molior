"""
/api2/cleanup, /api2/retention, /api2/maintenance
Replaces molior/api2/admin.py

Fixed: original endpoints had no auth. Now protected with require_admin.
"""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ...auth import CurrentUser, require_admin
from ...db import get_db
from ....model.metadata import MetaData
from ....model.project import Project
from ....model.projectversion import ProjectVersion
from ....molior.cleanup_job import schedule_cleanup
from ....molior.queues import enqueue_aptly
from ....molior.worker_aptly import CLEANUP_MAX_DEFAULT

router = APIRouter(prefix="/api2", tags=["admin"])


def _upsert(db: Session, name: str, value):
    row = db.query(MetaData).filter_by(name=name).first()
    if row:
        row.value = str(value) if value is not None else None
    else:
        db.add(MetaData(name=name, value=str(value) if value is not None else None))


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------

class CleanupBody(BaseModel):
    cleanup_active: Optional[str] = None
    cleanup_weekdays: Optional[str] = None
    cleanup_time: Optional[str] = None
    cleanup_dryrun: Optional[str] = None
    cleanup_max: Optional[int] = None


@router.get("/cleanup")
def get_cleanup(current_user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    active = db.query(MetaData).filter_by(name="cleanup_active").first()
    time_ = db.query(MetaData).filter_by(name="cleanup_time").first()
    weekdays = db.query(MetaData).filter_by(name="cleanup_weekdays").first()
    dryrun = db.query(MetaData).filter_by(name="cleanup_dryrun").first()
    cleanup_max = db.query(MetaData).filter_by(name="cleanup_max").first()
    return {
        "cleanup_active": active.value if active else None,
        "cleanup_time": time_.value if time_ else None,
        "cleanup_weekdays": weekdays.value.split(",") if weekdays else None,
        # missing: dry run, as in the cleanup job
        "cleanup_dryrun": dryrun.value if dryrun else "true",
        # versions deleted per run
        "cleanup_max": int(cleanup_max.value) if cleanup_max else CLEANUP_MAX_DEFAULT,
    }


@router.put("/cleanup")
async def set_cleanup(
    body: CleanupBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _upsert(db, "cleanup_active", body.cleanup_active)
    _upsert(db, "cleanup_weekdays", body.cleanup_weekdays)
    _upsert(db, "cleanup_time", body.cleanup_time)
    if body.cleanup_dryrun is not None:
        _upsert(db, "cleanup_dryrun", body.cleanup_dryrun)
    if body.cleanup_max is not None:
        if body.cleanup_max < 1:
            raise HTTPException(status_code=400, detail="Max versions per run must be at least 1")
        _upsert(db, "cleanup_max", str(body.cleanup_max))
    db.commit()
    # the weekly job uses the new active flag, weekdays and time without a restart
    schedule_cleanup()
    return "Cleanup job is being configured"


class CleanupRunBody(BaseModel):
    dryrun: bool = True
    aptly_cleanup: bool = True   # run aptly db cleanup at the end (only manual runs can skip it)


@router.post("/cleanup/run")
async def run_cleanup(
    body: CleanupRunBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """
    Runs the cleanup job now (a cleanup build in the build list), also when the weekly job is not active. The dry run
    deletes nothing, it logs what a run would delete.
    """
    if not body.dryrun:
        busy = db.query(ProjectVersion).join(Project).filter(
            Project.is_mirror.is_(True), ProjectVersion.mirror_state.in_(("updating", "publishing"))).first()
        if busy:
            raise HTTPException(status_code=400, detail=f"Mirror {busy.project.name}/{busy.name} is "
                                f"{busy.mirror_state}, the cleanup cannot run now (a dry run can)")
    await enqueue_aptly({"cleanup": {"dryrun": body.dryrun, "aptly_cleanup": body.aptly_cleanup,
                                     "user": current_user.username}})
    return "Cleanup started"


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------

class RetentionBody(BaseModel):
    retention_successful_builds: Optional[int] = None
    retention_failed_builds: Optional[int] = None


@router.get("/retention")
def get_retention(current_user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    successful = db.query(MetaData).filter_by(name="retention_successful_builds").first()
    failed = db.query(MetaData).filter_by(name="retention_failed_builds").first()
    return {
        "retention_successful_builds": successful.value if successful else None,
        "retention_failed_builds": failed.value if failed else None,
    }


@router.put("/retention")
def set_retention(
    body: RetentionBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _upsert(db, "retention_successful_builds", body.retention_successful_builds)
    _upsert(db, "retention_failed_builds", body.retention_failed_builds)
    db.commit()
    return "Package Retention is being configured"


# ---------------------------------------------------------------------------
# Maintenance
# ---------------------------------------------------------------------------

class MaintenanceBody(BaseModel):
    maintenance_mode: Optional[str] = None
    maintenance_message: Optional[str] = None


@router.get("/maintenance")
def get_maintenance(current_user: CurrentUser = Depends(require_admin), db: Session = Depends(get_db)):
    mode = db.query(MetaData).filter_by(name="maintenance_mode").first()
    msg = db.query(MetaData).filter_by(name="maintenance_message").first()
    return {
        "maintenance_mode": mode.value if mode else None,
        "maintenance_message": msg.value if msg else None,
    }


@router.put("/maintenance")
def set_maintenance(
    body: MaintenanceBody,
    current_user: CurrentUser = Depends(require_admin),
    db: Session = Depends(get_db),
):
    _upsert(db, "maintenance_mode", body.maintenance_mode)
    _upsert(db, "maintenance_message", body.maintenance_message)
    db.commit()
    return "Maintenance details are being changed"
