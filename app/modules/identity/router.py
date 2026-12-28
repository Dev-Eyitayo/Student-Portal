"""Re-export composed Identity router and monkeypatch-compatible symbols."""

from app.core.redis import get_redis
from app.modules.identity.routers import router
from app.modules.identity.tasks import (
    export_school_archive_task,
    process_staff_bulk_import,
)

__all__ = [
    "export_school_archive_task",
    "get_redis",
    "process_staff_bulk_import",
    "router",
]
