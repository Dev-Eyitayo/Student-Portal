"""Composed routers for Academic Structure."""

from fastapi import APIRouter

from app.modules.academic_structure.routers.class_groups import class_groups_router
from app.modules.academic_structure.routers.dashboard import dashboard_router
from app.modules.academic_structure.routers.sessions_terms import (
    router as sessions_terms_router,
)
from app.modules.academic_structure.routers.taxonomy import router as taxonomy_router

router = APIRouter(prefix="/structure", tags=["Academic Structure"])
router.include_router(sessions_terms_router)
router.include_router(taxonomy_router)

__all__ = ["class_groups_router", "dashboard_router", "router"]
