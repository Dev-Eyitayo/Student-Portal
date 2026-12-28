"""Composed FastAPI router for School Finances & Tuition Management."""

from fastapi import APIRouter

from app.modules.finances.routers.admin import router as admin_router
from app.modules.finances.routers.public_pay import router as public_pay_router
from app.modules.finances.routers.webhooks import router as webhooks_router

router = APIRouter(prefix="/finances", tags=["Finances"])
router.include_router(admin_router)
router.include_router(public_pay_router)
router.include_router(webhooks_router)
