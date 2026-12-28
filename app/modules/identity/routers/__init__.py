"""Composed FastAPI router for Identity & Access Management."""

from fastapi import APIRouter

from app.modules.identity.routers.auth import router as auth_router
from app.modules.identity.routers.rbac import router as rbac_router
from app.modules.identity.routers.schools import router as schools_router
from app.modules.identity.routers.staff import router as staff_router

router = APIRouter(prefix="/identity", tags=["Identity & Access Management"])
router.include_router(schools_router)
router.include_router(auth_router)
router.include_router(staff_router)
router.include_router(rbac_router)
