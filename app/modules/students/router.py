"""Re-export composed Students router and monkeypatch-compatible symbols."""

from app.core.redis import get_redis
from app.modules.students.routers import router
from app.modules.students.tasks import process_student_bulk_import

__all__ = ["get_redis", "process_student_bulk_import", "router"]
