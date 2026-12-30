import asyncio
import logging
from typing import Any
from uuid import UUID

from app.core.celery_app import celery_app
from app.core.database import (
    async_engine,
    async_session_factory,
    reset_tenant_scope,
    set_tenant_scope,
)
from app.modules.academic_structure import services
from app.modules.academic_structure.models import ClassGroup
from app.modules.academic_structure.schemas import ClassGroupPromoteRequest
from app.modules.audit.services import AuditContext
from app.modules.identity.models import User

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    name="app.modules.academic_structure.tasks.promote_class_group_task",
)
def promote_class_group_task(
    self,
    school_id: str,
    class_group_id: str,
    actor_user_id: str,
    actor_ip: str,
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    return asyncio.run(
        _run_promotion(
            UUID(school_id),
            UUID(class_group_id),
            UUID(actor_user_id),
            actor_ip,
            request_payload,
        )
    )


async def _run_promotion(
    school_id: UUID,
    class_group_id: UUID,
    actor_user_id: UUID,
    actor_ip: str,
    request_payload: dict[str, Any],
) -> dict[str, Any]:
    tokens = set_tenant_scope(school_id=school_id, is_super_admin=False)
    try:
        async with async_session_factory() as db:
            try:
                current_user = await db.get(User, actor_user_id)
                if current_user is None or not current_user.is_active:
                    raise ValueError("Promotion actor user is missing or inactive.")
                req = ClassGroupPromoteRequest.model_validate(request_payload)
                audit = AuditContext(school_id=school_id, actor_id=actor_user_id, actor_ip=actor_ip)
                result = await services.promote_class_group(
                    db, school_id, class_group_id, req, current_user, audit
                )
                summary = result.model_dump(mode="json")
                cg = await db.get(ClassGroup, class_group_id)
                if cg is not None:
                    cg.promotion_status = "COMPLETED"
                    cg.promotion_summary = summary
                    await db.commit()
                return {"status": "COMPLETED", **summary}
            except Exception as exc:
                logger.exception("Class group promotion failed for %s", class_group_id)
                await db.rollback()
                error_message = str(exc)
                cg = await db.get(ClassGroup, class_group_id)
                if cg is not None:
                    cg.promotion_status = "FAILED"
                    cg.promotion_summary = {"success": False, "error": error_message}
                    await db.commit()
                return {"status": "FAILED", "error": error_message}
    finally:
        reset_tenant_scope(tokens)
        await async_engine.dispose()
