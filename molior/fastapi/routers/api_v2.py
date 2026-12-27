"""
API v2 router — aggregates all /api2/ sub-routers.

Each sub-module mirrors a file in molior/api2/.
"""

from fastapi import APIRouter, Depends

from ..auth import check_maintenance
from .v2 import admin, build, integration, mirror, project, projectversion, sourcerepository, token, user

# in maintenance mode only administrators change anything (check_maintenance)
router = APIRouter(dependencies=[Depends(check_maintenance)])

router.include_router(admin.router)
router.include_router(build.router)
router.include_router(integration.router)
router.include_router(mirror.router)
router.include_router(project.router)
router.include_router(projectversion.router)
router.include_router(sourcerepository.router)
router.include_router(token.router)
router.include_router(user.router)
