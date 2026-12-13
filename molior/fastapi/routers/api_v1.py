"""
Aggregator router for all v1 (/api/) endpoints.
"""

from fastapi import APIRouter, Depends

from ..auth import check_maintenance
from .v1 import (
    auth,
    build,
    buildstate,
    info,
    mirror,
    project,
    projectuserrole,
    projectversion,
    sourcerepository,
    status,
    upload,
    user,
    userrole,
)

router = APIRouter()

# not in maintenance mode: login and logout, the internal endpoints of the build jobs (upload, build log)
router.include_router(auth.router)
router.include_router(upload.router)

maintenance = [Depends(check_maintenance)]
router.include_router(build.router, dependencies=maintenance)
router.include_router(buildstate.router, dependencies=maintenance)
router.include_router(info.router, dependencies=maintenance)
router.include_router(mirror.router, dependencies=maintenance)
router.include_router(project.router, dependencies=maintenance)
router.include_router(projectuserrole.router, dependencies=maintenance)
router.include_router(projectversion.router, dependencies=maintenance)
router.include_router(sourcerepository.router, dependencies=maintenance)
router.include_router(status.router, dependencies=maintenance)
router.include_router(user.router, dependencies=maintenance)
router.include_router(userrole.router, dependencies=maintenance)
