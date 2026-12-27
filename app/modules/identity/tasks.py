import asyncio
import base64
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
from app.core.email_templates import (
    build_email_verification_email,
    build_password_changed_alert_email,
    build_password_reset_email,
    build_school_archive_ready_email,
    build_staff_invitation_email,
)
from app.core.mail import EmailDeliveryError, mail_client
from app.core.redis import close_redis, get_redis
from app.core.security import create_archive_download_token
from app.core.storage import storage_service
from app.modules.common.models import generate_uuid7
from app.modules.identity import services
from app.modules.identity.bulk_import import parse_staff_import_file

logger = logging.getLogger(__name__)

STAGING_KEY = "bulk_import:staff:{school_id}:{job_id}"
STAGING_TTL_SECONDS = 60 * 60


def _result(school_id: str, status: str, **payload: Any) -> dict[str, Any]:
    return {"status": status, "school_id": school_id, **payload}


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.send_staff_invitation_email",
    autoretry_for=(EmailDeliveryError,),
    retry_backoff=True,
    max_retries=3,
)
def send_staff_invitation_email(
    self,
    email: str,
    first_name: str,
    school_name: str,
    invitation_token: str,
) -> dict[str, Any]:
    settings = get_settings()
    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    invite_url = f"{frontend_url}/accept-invite?token={invitation_token}"
    subject, html = build_staff_invitation_email(
        first_name=first_name,
        school_name=school_name,
        invite_url=invite_url,
        app_url=app_url,
    )
    message_id = mail_client.send_sync(
        to_email=email,
        to_name=first_name,
        subject=subject,
        html=html,
    )
    logger.info(
        "Staff invitation email sent task_id=%s message_id=%s retries=%s",
        self.request.id,
        message_id,
        self.request.retries,
    )
    return {"status": "sent", "email": email, "message_id": message_id}


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.send_email_verification_email",
    autoretry_for=(EmailDeliveryError,),
    retry_backoff=True,
    max_retries=3,
)
def send_email_verification_email(
    self,
    email: str,
    first_name: str,
    school_name: str,
    verify_token: str,
) -> dict[str, Any]:
    settings = get_settings()
    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    verify_base_url = settings.FRONTEND_VERIFY_EMAIL_URL or f"{frontend_url}/verify-email"
    sep = "&" if "?" in verify_base_url else "?"
    verify_url = f"{verify_base_url}{sep}token={verify_token}"
    subject, html = build_email_verification_email(
        first_name=first_name,
        school_name=school_name,
        verify_url=verify_url,
        expire_hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS,
        app_url=app_url,
    )
    message_id = mail_client.send_sync(
        to_email=email,
        to_name=first_name,
        subject=subject,
        html=html,
    )
    logger.info(
        "Email verification sent task_id=%s message_id=%s retries=%s",
        self.request.id,
        message_id,
        self.request.retries,
    )
    return {"status": "sent", "email": email, "message_id": message_id}


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.send_password_reset_email",
    autoretry_for=(EmailDeliveryError,),
    retry_backoff=True,
    max_retries=3,
)
def send_password_reset_email(
    self,
    email: str,
    first_name: str,
    reset_token: str,
) -> dict[str, Any]:
    settings = get_settings()
    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    reset_base_url = settings.FRONTEND_RESET_PASSWORD_URL or f"{frontend_url}/reset-password"
    sep = "&" if "?" in reset_base_url else "?"
    reset_url = f"{reset_base_url}{sep}token={reset_token}"
    subject, html = build_password_reset_email(
        first_name=first_name,
        reset_url=reset_url,
        expire_minutes=settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES,
        app_url=app_url,
    )
    message_id = mail_client.send_sync(
        to_email=email,
        to_name=first_name,
        subject=subject,
        html=html,
    )
    logger.info(
        "Password reset email sent task_id=%s message_id=%s retries=%s",
        self.request.id,
        message_id,
        self.request.retries,
    )
    return {"status": "sent", "email": email, "message_id": message_id}


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.send_password_changed_alert_email",
    autoretry_for=(EmailDeliveryError,),
    retry_backoff=True,
    max_retries=3,
)
def send_password_changed_alert_email(
    self,
    email: str,
    first_name: str,
) -> dict[str, Any]:
    app_url = get_settings().APP_URL.rstrip("/")
    subject, html = build_password_changed_alert_email(
        first_name=first_name,
        app_url=app_url,
    )
    message_id = mail_client.send_sync(
        to_email=email,
        to_name=first_name,
        subject=subject,
        html=html,
    )
    logger.info(
        "Password changed alert email sent task_id=%s message_id=%s retries=%s",
        self.request.id,
        message_id,
        self.request.retries,
    )
    return {"status": "sent", "email": email, "message_id": message_id}


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.process_staff_bulk_import",
)
def process_staff_bulk_import(
    self,
    job_id: str,
    school_id: str,
    granter_id: str,
    filename: str,
) -> dict[str, Any]:
    return asyncio.run(_process_staff_bulk_import(job_id, school_id, granter_id, filename))


async def _process_staff_bulk_import(
    job_id: str,
    school_id: str,
    granter_id: str,
    filename: str,
) -> dict[str, Any]:
    try:
        return await _process_staff_bulk_import_inner(job_id, school_id, granter_id, filename)
    finally:
        await close_redis()
        await async_engine.dispose()


async def _process_staff_bulk_import_inner(
    job_id: str,
    school_id: str,
    granter_id: str,
    filename: str,
) -> dict[str, Any]:
    key = STAGING_KEY.format(school_id=school_id, job_id=job_id)

    try:
        client = get_redis()
        encoded_file = await client.get(key)
        await client.delete(key)
    except Exception:
        logger.exception("Could not read a staged staff import from Redis")
        return _result(
            school_id,
            "failed",
            created=0,
            invitations_queued=0,
            errors=[
                {
                    "row": 0,
                    "message": (
                        "We couldn't read the uploaded staff file from temporary "
                        "storage. Please upload it again."
                    ),
                }
            ],
        )

    if not encoded_file:
        return _result(
            school_id,
            "failed",
            created=0,
            invitations_queued=0,
            errors=[
                {
                    "row": 0,
                    "message": (
                        "The uploaded staff file has expired before it could be "
                        "processed. Please upload it again."
                    ),
                }
            ],
        )

    try:
        file_bytes = base64.b64decode(encoded_file)
    except Exception:
        return _result(
            school_id,
            "failed",
            created=0,
            invitations_queued=0,
            errors=[
                {
                    "row": 0,
                    "message": (
                        "The uploaded staff file could not be decoded. Please upload it again."
                    ),
                }
            ],
        )

    parsed = parse_staff_import_file(filename, file_bytes)
    if not parsed.is_valid:
        return _result(
            school_id,
            "failed_validation",
            created=0,
            invitations_queued=0,
            errors=parsed.errors,
        )

    school_uuid = UUID(school_id)
    tokens = set_tenant_scope(school_uuid, False)
    try:
        async with async_session_factory() as session:
            provisioned = await services.provision_staff_batch(
                session, school_uuid, UUID(granter_id), parsed.rows
            )
    finally:
        reset_tenant_scope(tokens)

    if provisioned.errors:
        return _result(
            school_id,
            "failed_validation",
            created=0,
            invitations_queued=0,
            errors=provisioned.errors,
        )

    first_names = {row.data.email.lower(): row.data.first_name for row in parsed.rows}
    invitations_queued = 0
    email_errors = 0
    for invitation in provisioned.invitations:
        try:
            send_staff_invitation_email.delay(
                invitation.email,
                first_names.get(invitation.email.lower(), "there"),
                provisioned.school_name,
                invitation.invitation_token,
            )
            invitations_queued += 1
        except Exception:
            email_errors += 1
            logger.exception("Could not queue a staff invitation email")

    logger.info(
        "Completed staff bulk import job=%s school_id=%s created=%s invitations_queued=%s email_errors=%s",
        job_id,
        school_id,
        provisioned.created,
        invitations_queued,
        email_errors,
    )
    return _result(
        school_id,
        "completed",
        created=provisioned.created,
        invitations_queued=invitations_queued,
        email_errors=email_errors,
        errors=[],
    )


async def _run_export_school_archive(school_id: UUID) -> tuple[str, str, bytes, dict[str, int]]:
    tokens = set_tenant_scope(school_id, False)
    try:
        async with async_session_factory() as session:
            return await services.build_school_archive_zip(session, school_id)
    finally:
        reset_tenant_scope(tokens)
        await close_redis()
        await async_engine.dispose()


@celery_app.task(
    bind=True,
    name="app.modules.identity.tasks.export_school_archive_task",
    autoretry_for=(EmailDeliveryError,),
    retry_backoff=True,
    max_retries=3,
)
def export_school_archive_task(
    self,
    school_id: str,
    recipient_email: str,
    recipient_name: str,
) -> dict[str, Any]:
    settings = get_settings()
    school_uuid = UUID(school_id)
    slug, school_name, zip_bytes, counts = asyncio.run(_run_export_school_archive(school_uuid))

    export_id = str(generate_uuid7())
    storage_path = storage_service.save_school_export_archive_sync(
        school_slug=slug,
        export_id=export_id,
        content=zip_bytes,
    )
    expire_days = 7
    download_token = create_archive_download_token(
        school_id=school_id,
        storage_path=storage_path,
        expires_days=expire_days,
    )
    download_url = (
        f"{settings.APP_URL.rstrip('/')}/api/v1/identity/schools/{school_id}"
        f"/export-archive/download?token={download_token}"
    )
    subject, html = build_school_archive_ready_email(
        first_name=recipient_name or "Administrator",
        school_name=school_name,
        download_url=download_url,
        expire_days=expire_days,
        summary_counts=counts,
        app_url=settings.APP_URL.rstrip("/"),
    )
    message_id = mail_client.send_sync(
        to_email=recipient_email,
        to_name=recipient_name,
        subject=subject,
        html=html,
    )
    logger.info(
        "School archive export emailed task_id=%s school_id=%s message_id=%s",
        self.request.id,
        school_id,
        message_id,
    )
    return _result(school_id, "sent", email=recipient_email, message_id=message_id, **counts)
