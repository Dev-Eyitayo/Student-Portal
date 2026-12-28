"""Composed routers for Subjects."""

from app.modules.subjects.routers.catalog import router
from app.modules.subjects.routers.class_subjects import class_subjects_router
from app.modules.subjects.routers.registrations import enrollment_registrations_router

__all__ = ["class_subjects_router", "enrollment_registrations_router", "router"]
