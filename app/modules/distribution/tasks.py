import asyncio
import logging
from typing import Any
from uuid import UUID

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.core.database import (
    async_engine,
    async_session_factory,
    reset_tenant_scope,
    set_tenant_scope,
)
from app.core.email_templates import build_term_result_email
from app.core.mail import mail_client
from app.core.redis import close_redis

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    name="app.modules.distribution.tasks.send_term_result_notifications",
)
def send_term_result_notifications(
    self,
    *,
    school_name: str,
    term_name: str,
    session_name: str,
    recipients: list[dict[str, str]],
) -> dict[str, Any]:
    settings = get_settings()
    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    sent = 0
    failed = 0
    logger.info(
        "Sending term result notifications task_id=%s school=%s term=%s session=%s recipients=%s",
        self.request.id,
        school_name,
        term_name,
        session_name,
        len(recipients),
    )
    for item in recipients:
        token = item["token"]
        guardian_email = item["guardian_email"]
        guardian_name = item.get("guardian_name", "")
        student_name = item.get("student_name", "your ward")
        magic_link = f"{frontend_url}/results/verify?token={token}"
        subject, html = build_term_result_email(
            school_name=school_name,
            term_name=term_name,
            session_name=session_name,
            guardian_name=guardian_name,
            student_name=student_name,
            magic_link=magic_link,
            app_url=app_url,
        )
        try:
            mail_client.send_sync(
                to_email=guardian_email,
                to_name=guardian_name,
                subject=subject,
                html=html,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.exception("Failed sending result notification task_id=%s", self.request.id)

    if failed > 0:
        logger.warning(
            "Completed term result notifications with failures task_id=%s sent=%s failed=%s",
            self.request.id,
            sent,
            failed,
        )
    else:
        logger.info(
            "Completed term result notifications task_id=%s sent=%s failed=%s",
            self.request.id,
            sent,
            failed,
        )
    return {"sent": sent, "failed": failed}


async def _run_dispatch_due_result_email_schedules() -> list[tuple[str, str]]:
    from app.modules.distribution.scheduling_services import claim_due_result_email_schedules

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        async with async_session_factory() as session:
            return await claim_due_result_email_schedules(session, limit=50)
    finally:
        reset_tenant_scope(tokens)
        await close_redis()
        await async_engine.dispose()


async def _run_execute_result_email_schedule(schedule_id: UUID, school_id: UUID) -> dict[str, Any]:
    from app.modules.distribution.scheduling_services import execute_result_email_schedule_async

    tokens = set_tenant_scope(school_id, is_super_admin=False)
    try:
        async with async_session_factory() as session:
            return await execute_result_email_schedule_async(
                session,
                schedule_id=schedule_id,
                school_id=school_id,
            )
    finally:
        reset_tenant_scope(tokens)
        await close_redis()
        await async_engine.dispose()


@celery_app.task(
    bind=True,
    name="app.modules.distribution.tasks.dispatch_due_result_email_schedules",
)
def dispatch_due_result_email_schedules(self) -> dict[str, Any]:
    claimed = asyncio.run(_run_dispatch_due_result_email_schedules())
    for schedule_id, school_id in claimed:
        execute_result_email_schedule.delay(schedule_id, school_id)
    if claimed:
        logger.info(
            "Dispatched %s due result email schedule(s) task_id=%s",
            len(claimed),
            self.request.id,
        )
    return {"dispatched": len(claimed)}


@celery_app.task(
    bind=True,
    name="app.modules.distribution.tasks.execute_result_email_schedule",
)
def execute_result_email_schedule(
    self,
    schedule_id: str,
    school_id: str,
) -> dict[str, Any]:
    result = asyncio.run(_run_execute_result_email_schedule(UUID(schedule_id), UUID(school_id)))
    logger.info(
        "Executed result email schedule task_id=%s schedule_id=%s result=%s",
        self.request.id,
        schedule_id,
        result,
    )
    return result
