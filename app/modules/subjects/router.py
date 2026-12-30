"""Re-export composed Subjects routers."""

from app.modules.subjects.routers import (
    class_subjects_router,
    enrollment_registrations_router,
    router,
)

__all__ = ["class_subjects_router", "enrollment_registrations_router", "router"]
