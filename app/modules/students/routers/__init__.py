"""Composed FastAPI router for Students & Enrollments."""

from fastapi import APIRouter

from app.modules.students.routers.enrollments import router as enrollments_router
from app.modules.students.routers.guardians import router as guardians_router
from app.modules.students.routers.students import router as students_router

router = APIRouter(tags=["Students & Enrollments"])
router.include_router(students_router)
router.include_router(enrollments_router)
router.include_router(guardians_router)
