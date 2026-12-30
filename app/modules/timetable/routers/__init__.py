"""Composed FastAPI router for Timetable Scheduling."""

from fastapi import APIRouter

from app.modules.timetable.routers.resources import router as resources_router
from app.modules.timetable.routers.schedules import router as schedules_router
from app.modules.timetable.routers.views import router as views_router

router = APIRouter(prefix="/timetable", tags=["Timetable Scheduling"])
router.include_router(resources_router)
router.include_router(schedules_router)
router.include_router(views_router)
