"""Re-export composed Academic Structure routers."""

from app.modules.academic_structure.routers import (
    class_groups_router,
    dashboard_router,
    router,
)

__all__ = ["class_groups_router", "dashboard_router", "router"]
