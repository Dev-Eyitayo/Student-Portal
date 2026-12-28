from __future__ import annotations

import csv
import hashlib
import hmac
import io
import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException, status
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import reset_tenant_scope, set_tenant_scope
from app.core.email_templates import build_term_result_email
from app.core.exceptions import ConflictException, ResourceNotFoundException, ValidationException
from app.core.mail import mail_client
from app.core.redis import get_redis
from app.modules.academic_structure.models import AcademicSession, AcademicTerm
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.computation.models import TermReportCard
from app.modules.distribution.models import (
    ResultAccessToken,
    ResultEmailDelivery,
    ResultEmailSchedule,
)
from app.modules.distribution.schemas import (
    ResultEmailAudienceBreakdown,
    ResultEmailScheduleCreateRequest,
    ResultEmailScheduleItem,
    ResultEmailScheduleOverviewResponse,
)
from app.modules.identity.models import School, SchoolConfiguration
from app.modules.students.models import Student, StudentEnrollment

logger = logging.getLogger(__name__)


def ensure_result_email_dispatch_enabled() -> None:
    """Gates parent result email dispatch until enabled for the school/environment."""
    if not get_settings().RESULT_EMAIL_DISPATCH_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Parent result email sending is not enabled yet. You can still publish results "
                "and download the Result Links CSV from the Actions menu."
            ),
        )


def _hash_token(plain_token: str) -> str:
    return hashlib.sha256(plain_token.encode("utf-8")).hexdigest()


def _resolve_school_timezone(raw_tz: str | None) -> tuple[str, ZoneInfo]:
    candidate = (raw_tz or "Africa/Lagos").strip() or "Africa/Lagos"
    try:
        return candidate, ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return "Africa/Lagos", ZoneInfo("Africa/Lagos")


def _normalize_scheduled_for(raw_dt: datetime | None, school_tz: ZoneInfo) -> datetime:
    if raw_dt is None:
        raise ValidationException("Please choose a date and time for the scheduled send.")
    localized = raw_dt.replace(tzinfo=school_tz) if raw_dt.tzinfo is None else raw_dt
    utc_dt = localized.astimezone(UTC)
    now = datetime.now(UTC)
    if utc_dt <= now + timedelta(minutes=1):
        raise ValidationException(
            "Scheduled time must be at least 1 minute in the future. Use Send now for immediate delivery."
        )
    if utc_dt > now + timedelta(days=180):
        raise ValidationException("Result emails can be scheduled up to 180 days in advance.")
    return utc_dt


async def _load_term_audience_rows(
    db: AsyncSession, school_id: UUID, academic_term_id: UUID
) -> tuple[
    list[tuple[TermReportCard, StudentEnrollment, Student]],
    dict[UUID, ResultEmailDelivery],
]:
    card_rows = (
        await db.execute(
            select(TermReportCard, StudentEnrollment, Student)
            .join(
                StudentEnrollment,
                StudentEnrollment.id == TermReportCard.student_enrollment_id,
            )
            .join(Student, Student.id == StudentEnrollment.student_id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == academic_term_id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
        )
    ).all()

    deliveries = (
        (
            await db.execute(
                select(ResultEmailDelivery).where(
                    ResultEmailDelivery.school_id == school_id,
                    ResultEmailDelivery.academic_term_id == academic_term_id,
                    ResultEmailDelivery.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    delivery_by_enrollment = {d.student_enrollment_id: d for d in deliveries}
    return card_rows, delivery_by_enrollment


def _compute_audience_breakdown(
    card_rows: list[tuple[TermReportCard, StudentEnrollment, Student]],
    delivery_by_enrollment: dict[UUID, ResultEmailDelivery],
) -> ResultEmailAudienceBreakdown:
    total_published = len(card_rows)
    cleared_with_email = 0
    unsent_cleared_with_email = 0
    failed_or_bounced_with_email = 0
    already_sent_or_delivered = 0
    withheld_count = 0
    missing_email_count = 0

    for card, enrollment, student in card_rows:
        if card.is_withheld:
            withheld_count += 1
            continue
        email = (student.guardian_email or "").strip()
        if not email:
            missing_email_count += 1
            continue

        cleared_with_email += 1
        delivery = delivery_by_enrollment.get(enrollment.id)
        if delivery and delivery.status in {"SENT", "DELIVERED"}:
            already_sent_or_delivered += 1
        elif delivery and delivery.status in {"FAILED", "BOUNCED"}:
            failed_or_bounced_with_email += 1
            unsent_cleared_with_email += 1
        else:
            unsent_cleared_with_email += 1

    return ResultEmailAudienceBreakdown(
        total_published=total_published,
        cleared_with_email=cleared_with_email,
        unsent_cleared_with_email=unsent_cleared_with_email,
        failed_or_bounced_with_email=failed_or_bounced_with_email,
        already_sent_or_delivered=already_sent_or_delivered,
        withheld_count=withheld_count,
        missing_email_count=missing_email_count,
    )


async def get_result_email_schedule_overview(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
) -> ResultEmailScheduleOverviewResponse:
    term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if term is None:
        raise ResourceNotFoundException("academic term", academic_term_id)

    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    tz_name, _ = _resolve_school_timezone(config.timezone if config else None)

    card_rows, delivery_by_enrollment = await _load_term_audience_rows(
        db, school_id, academic_term_id
    )
    audience = _compute_audience_breakdown(card_rows, delivery_by_enrollment)

    schedules = (
        (
            await db.execute(
                select(ResultEmailSchedule)
                .where(
                    ResultEmailSchedule.school_id == school_id,
                    ResultEmailSchedule.academic_term_id == academic_term_id,
                    ResultEmailSchedule.deleted_at.is_(None),
                )
                .order_by(ResultEmailSchedule.created_at.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )

    active = next((s for s in schedules if s.status in {"SCHEDULED", "PROCESSING"}), None)
    latest = schedules[0] if schedules else None

    return ResultEmailScheduleOverviewResponse(
        academic_term_id=academic_term_id,
        school_timezone=tz_name,
        is_term_published=audience.total_published > 0,
        email_dispatch_enabled=get_settings().RESULT_EMAIL_DISPATCH_ENABLED,
        audience=audience,
        active_schedule=ResultEmailScheduleItem.model_validate(active) if active else None,
        latest_schedule=ResultEmailScheduleItem.model_validate(latest) if latest else None,
    )


async def create_result_email_schedule(
    db: AsyncSession,
    school_id: UUID,
    req: ResultEmailScheduleCreateRequest,
    actor_user_id: UUID,
    audit: AuditContext,
) -> ResultEmailScheduleOverviewResponse:
    ensure_result_email_dispatch_enabled()
    overview = await get_result_email_schedule_overview(db, school_id, req.academic_term_id)
    if not overview.is_term_published:
        raise ConflictException(
            "Publish the term results first before sending or scheduling parent emails."
        )
    if overview.active_schedule is not None:
        raise ConflictException(
            "A result email send is already scheduled or in progress for this term. Reschedule, send now, or cancel it first."
        )

    if req.target_mode == "unsent_cleared":
        eligible_count = overview.audience.unsent_cleared_with_email
    elif req.target_mode == "retry_failed":
        eligible_count = overview.audience.failed_or_bounced_with_email
    else:
        eligible_count = overview.audience.cleared_with_email

    if eligible_count == 0:
        raise ValidationException(
            "There are no eligible cleared students with a guardian email address for this send."
        )

    _, school_tz = _resolve_school_timezone(overview.school_timezone)
    now = datetime.now(UTC)
    if req.send_mode == "scheduled":
        scheduled_for = _normalize_scheduled_for(req.scheduled_for, school_tz)
        initial_status = "SCHEDULED"
        processing_started_at = None
    else:
        scheduled_for = now
        initial_status = "PROCESSING"
        processing_started_at = now

    schedule = ResultEmailSchedule(
        school_id=school_id,
        academic_term_id=req.academic_term_id,
        created_by_user_id=actor_user_id,
        scheduled_for=scheduled_for,
        send_mode=req.send_mode,
        target_mode=req.target_mode,
        status=initial_status,
        total_eligible=eligible_count,
        processing_started_at=processing_started_at,
    )
    db.add(schedule)
    await db.flush()

    record_audit_log(
        db,
        audit,
        action=(
            "RESULT_EMAIL_SCHEDULE_CREATED"
            if req.send_mode == "scheduled"
            else "RESULT_EMAIL_IMMEDIATE_QUEUED"
        ),
        resource_type="ResultEmailSchedule",
        resource_id=schedule.id,
        diff_payload={
            "academic_term_id": str(req.academic_term_id),
            "send_mode": req.send_mode,
            "target_mode": req.target_mode,
            "scheduled_for": scheduled_for.isoformat(),
            "total_eligible": eligible_count,
        },
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(
            "A result email send is already scheduled or in progress for this term."
        ) from exc

    if req.send_mode == "immediate":
        from app.modules.distribution.tasks import execute_result_email_schedule

        execute_result_email_schedule.delay(str(schedule.id), str(school_id))

    return await get_result_email_schedule_overview(db, school_id, req.academic_term_id)


async def reschedule_result_email_schedule(
    db: AsyncSession,
    school_id: UUID,
    schedule_id: UUID,
    scheduled_for: datetime,
    audit: AuditContext,
) -> ResultEmailScheduleOverviewResponse:
    ensure_result_email_dispatch_enabled()
    schedule = (
        await db.execute(
            select(ResultEmailSchedule)
            .where(
                ResultEmailSchedule.id == schedule_id,
                ResultEmailSchedule.school_id == school_id,
                ResultEmailSchedule.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if schedule is None:
        raise ResourceNotFoundException("result email schedule", schedule_id)
    if schedule.status != "SCHEDULED":
        raise ConflictException("Only a pending scheduled send can be rescheduled.")

    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    _, school_tz = _resolve_school_timezone(config.timezone if config else None)
    new_utc_dt = _normalize_scheduled_for(scheduled_for, school_tz)

    old_iso = schedule.scheduled_for.isoformat()
    schedule.scheduled_for = new_utc_dt
    record_audit_log(
        db,
        audit,
        action="RESULT_EMAIL_SCHEDULE_RESCHEDULED",
        resource_type="ResultEmailSchedule",
        resource_id=schedule.id,
        diff_payload={"before": old_iso, "after": new_utc_dt.isoformat()},
    )
    await db.commit()
    return await get_result_email_schedule_overview(db, school_id, schedule.academic_term_id)


async def cancel_result_email_schedule(
    db: AsyncSession,
    school_id: UUID,
    schedule_id: UUID,
    audit: AuditContext,
) -> ResultEmailScheduleOverviewResponse:
    schedule = (
        await db.execute(
            select(ResultEmailSchedule)
            .where(
                ResultEmailSchedule.id == schedule_id,
                ResultEmailSchedule.school_id == school_id,
                ResultEmailSchedule.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if schedule is None:
        raise ResourceNotFoundException("result email schedule", schedule_id)
    if schedule.status != "SCHEDULED":
        raise ConflictException("Only a pending scheduled send can be cancelled.")

    schedule.status = "CANCELLED"
    schedule.cancelled_at = datetime.now(UTC)
    record_audit_log(
        db,
        audit,
        action="RESULT_EMAIL_SCHEDULE_CANCELLED",
        resource_type="ResultEmailSchedule",
        resource_id=schedule.id,
        diff_payload={"status": "CANCELLED"},
    )
    await db.commit()
    return await get_result_email_schedule_overview(db, school_id, schedule.academic_term_id)


async def send_now_result_email_schedule(
    db: AsyncSession,
    school_id: UUID,
    schedule_id: UUID,
    audit: AuditContext,
) -> ResultEmailScheduleOverviewResponse:
    ensure_result_email_dispatch_enabled()
    schedule = (
        await db.execute(
            select(ResultEmailSchedule)
            .where(
                ResultEmailSchedule.id == schedule_id,
                ResultEmailSchedule.school_id == school_id,
                ResultEmailSchedule.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if schedule is None:
        raise ResourceNotFoundException("result email schedule", schedule_id)
    if schedule.status != "SCHEDULED":
        raise ConflictException("This scheduled send is already processing or finished.")

    now = datetime.now(UTC)
    schedule.status = "PROCESSING"
    schedule.send_mode = "immediate"
    schedule.scheduled_for = now
    schedule.processing_started_at = now
    record_audit_log(
        db,
        audit,
        action="RESULT_EMAIL_SCHEDULE_SENT_NOW",
        resource_type="ResultEmailSchedule",
        resource_id=schedule.id,
        diff_payload={"status": "PROCESSING"},
    )
    await db.commit()

    from app.modules.distribution.tasks import execute_result_email_schedule

    execute_result_email_schedule.delay(str(schedule.id), str(school_id))
    return await get_result_email_schedule_overview(db, school_id, schedule.academic_term_id)


async def claim_due_result_email_schedules(
    db: AsyncSession, limit: int = 50
) -> list[tuple[str, str]]:
    """Atomically claims due SCHEDULED rows using FOR UPDATE SKIP LOCKED."""
    now = datetime.now(UTC)
    rows = (
        (
            await db.execute(
                select(ResultEmailSchedule)
                .where(
                    ResultEmailSchedule.status == "SCHEDULED",
                    ResultEmailSchedule.scheduled_for <= now,
                    ResultEmailSchedule.deleted_at.is_(None),
                )
                .order_by(ResultEmailSchedule.scheduled_for.asc())
                .limit(limit)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )

    claimed: list[tuple[str, str]] = []
    for sched in rows:
        sched.status = "PROCESSING"
        sched.processing_started_at = now
        claimed.append((str(sched.id), str(sched.school_id)))

    if claimed:
        await db.commit()
    return claimed


async def _acquire_schedule_exec_lock(schedule_id: UUID) -> bool:
    try:
        client = get_redis()
        return bool(
            await client.set(f"lock:result_email_schedule:{schedule_id}", "1", ex=3600, nx=True)
        )
    except Exception:
        return True


async def _release_schedule_exec_lock(schedule_id: UUID) -> None:
    try:
        client = get_redis()
        await client.delete(f"lock:result_email_schedule:{schedule_id}")
    except Exception:
        pass


async def execute_result_email_schedule_async(
    db: AsyncSession,
    *,
    schedule_id: UUID,
    school_id: UUID,
) -> dict[str, Any]:
    if not await _acquire_schedule_exec_lock(schedule_id):
        return {"status": "skipped", "schedule_id": str(schedule_id)}
    try:
        return await _execute_result_email_schedule_locked(
            db, schedule_id=schedule_id, school_id=school_id
        )
    finally:
        await _release_schedule_exec_lock(schedule_id)


async def _execute_result_email_schedule_locked(
    db: AsyncSession,
    *,
    schedule_id: UUID,
    school_id: UUID,
) -> dict[str, Any]:
    settings = get_settings()
    schedule = (
        await db.execute(
            select(ResultEmailSchedule)
            .where(
                ResultEmailSchedule.id == schedule_id,
                ResultEmailSchedule.school_id == school_id,
                ResultEmailSchedule.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if schedule is None or schedule.status != "PROCESSING":
        return {"status": "skipped", "schedule_id": str(schedule_id)}

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one()
    term = (
        await db.execute(select(AcademicTerm).where(AcademicTerm.id == schedule.academic_term_id))
    ).scalar_one()
    session = (
        await db.execute(
            select(AcademicSession).where(AcademicSession.id == term.academic_session_id)
        )
    ).scalar_one()

    card_rows, delivery_by_enrollment = await _load_term_audience_rows(
        db, school_id, schedule.academic_term_id
    )

    skipped_withheld = 0
    skipped_no_email = 0
    skipped_already_sent = 0
    now = datetime.now(UTC)
    token_expiry = now + timedelta(days=90)
    dispatch_items: list[tuple[ResultEmailDelivery, str, str, str, str]] = []

    for card, enrollment, student in card_rows:
        if card.is_withheld:
            skipped_withheld += 1
            continue
        email = (student.guardian_email or "").strip()
        if not email:
            skipped_no_email += 1
            continue

        delivery = delivery_by_enrollment.get(enrollment.id)
        if schedule.target_mode == "unsent_cleared":
            if delivery and delivery.status in {"SENT", "DELIVERED"}:
                skipped_already_sent += 1
                continue
        elif schedule.target_mode == "retry_failed":
            if not delivery or delivery.status not in {"FAILED", "BOUNCED"}:
                skipped_already_sent += 1
                continue

        plain_token = secrets.token_urlsafe(32)
        db.add(
            ResultAccessToken(
                school_id=school_id,
                term_report_card_id=card.id,
                token_hash=_hash_token(plain_token),
                expires_at=token_expiry,
            )
        )

        guardian_name = (student.guardian_name or "").strip()
        student_name = " ".join(
            part for part in (student.first_name, student.middle_name, student.last_name) if part
        )

        if delivery is None:
            delivery = ResultEmailDelivery(
                school_id=school_id,
                academic_term_id=schedule.academic_term_id,
                student_enrollment_id=enrollment.id,
                term_report_card_id=card.id,
                last_schedule_id=schedule.id,
                recipient_email=email,
                recipient_name=guardian_name or None,
                status="PENDING",
                attempt_count=0,
            )
            db.add(delivery)
        else:
            delivery.last_schedule_id = schedule.id
            delivery.recipient_email = email
            delivery.recipient_name = guardian_name or None
            delivery.status = "PENDING"
            delivery.last_error = None

        dispatch_items.append((delivery, plain_token, email, guardian_name, student_name))

    schedule.total_eligible = len(dispatch_items)
    schedule.skipped_withheld_count = skipped_withheld
    schedule.skipped_no_email_count = skipped_no_email
    schedule.skipped_already_sent_count = skipped_already_sent

    # Commit newly minted ResultAccessTokens and PENDING delivery ledger BEFORE sending mail
    await db.commit()

    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    from app.modules.identity.services.domains import get_school_public_base_url

    school_base_url = await get_school_public_base_url(db, school)
    verify_prefix = (
        f"{school_base_url}/results/verify"
        if school_base_url
        else f"{frontend_url}/s/{school.slug}/results/verify"
    )
    sent_count = 0
    failed_count = 0

    for delivery, plain_token, guardian_email, guardian_name, student_name in dispatch_items:
        magic_link = f"{verify_prefix}?token={plain_token}"
        subject, html = build_term_result_email(
            school_name=school.name,
            term_name=term.name,
            session_name=session.name,
            guardian_name=guardian_name,
            student_name=student_name or "your ward",
            magic_link=magic_link,
            app_url=app_url,
        )
        attempt_ts = datetime.now(UTC)
        delivery.status = "SENDING"
        delivery.attempt_count += 1
        delivery.last_attempted_at = attempt_ts
        await db.commit()
        try:
            message_id = mail_client.send_sync(
                to_email=guardian_email,
                to_name=guardian_name,
                subject=subject,
                html=html,
            )
            delivery.status = "SENT"
            delivery.provider_message_id = message_id or None
            delivery.sent_at = attempt_ts
            delivery.last_error = None
            sent_count += 1
        except Exception as exc:
            delivery.status = "FAILED"
            delivery.last_error = str(exc)[:500]
            failed_count += 1
            logger.exception("Failed sending scheduled result email delivery_id=%s", delivery.id)
        await db.commit()

    schedule.sent_count = sent_count
    schedule.failed_count = failed_count
    schedule.completed_at = datetime.now(UTC)
    if failed_count == 0:
        schedule.status = "COMPLETED"
        schedule.error_summary = None
    elif sent_count > 0:
        schedule.status = "PARTIALLY_FAILED"
        schedule.error_summary = f"{failed_count} email(s) failed to send and can be retried."
    else:
        schedule.status = "FAILED"
        schedule.error_summary = (
            "All email deliveries failed. Please check mail provider settings and retry."
        )

    record_audit_log(
        db,
        AuditContext(
            school_id=school_id,
            actor_id=schedule.created_by_user_id,
            actor_ip="0.0.0.0",
        ),
        action="RESULT_EMAIL_SCHEDULE_EXECUTED",
        resource_type="ResultEmailSchedule",
        resource_id=schedule.id,
        diff_payload={
            "status": schedule.status,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "skipped_withheld_count": skipped_withheld,
            "skipped_no_email_count": skipped_no_email,
            "skipped_already_sent_count": skipped_already_sent,
        },
    )
    await db.commit()
    return {
        "status": schedule.status,
        "sent_count": sent_count,
        "failed_count": failed_count,
    }


def verify_senviok_signature(*, raw_body: bytes, signature_header: str | None, secret: str) -> bool:
    """Verifies Senviok svk-signature (HMAC-SHA256 hex digest of raw body)."""
    if not signature_header or not secret:
        return False
    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.lower(), provided.lower())


async def process_senviok_webhook_event(
    db: AsyncSession,
    *,
    raw_body: bytes,
    signature_header: str | None,
    event_id: str | None,
) -> tuple[bool, str]:
    settings = get_settings()
    if not settings.SENVIOK_WEBHOOK_SECRET:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook secret is not configured.",
        )
    if not verify_senviok_signature(
        raw_body=raw_body,
        signature_header=signature_header,
        secret=settings.SENVIOK_WEBHOOK_SECRET,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature.",
        )

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Malformed JSON webhook payload.",
        ) from exc

    payload: dict[str, Any] = parsed if isinstance(parsed, dict) else {}
    event_name = str(payload.get("event") or "").strip().lower()
    message_id = str(payload.get("messageId") or "").strip()
    if not event_name or not message_id:
        return False, event_name

    # Idempotency check by svk-event-id when provided
    if event_id:
        try:
            client = get_redis()
            claimed = await client.set(
                f"webhook:senviok:{event_id}", "1", ex=60 * 60 * 24 * 7, nx=True
            )
            if not claimed:
                return False, event_name
        except Exception:
            logger.debug("Redis unavailable for webhook deduplication", exc_info=True)

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        delivery = (
            (
                await db.execute(
                    select(ResultEmailDelivery)
                    .where(
                        ResultEmailDelivery.provider_message_id == message_id,
                        ResultEmailDelivery.deleted_at.is_(None),
                    )
                    .order_by(ResultEmailDelivery.created_at.desc())
                    .with_for_update()
                )
            )
            .scalars()
            .first()
        )
        if delivery is None:
            return False, event_name

        now = datetime.now(UTC)
        if event_name == "message.delivered":
            delivery.status = "DELIVERED"
            delivery.delivered_at = now
            delivery.last_error = None
        elif event_name == "message.bounced":
            delivery.status = "BOUNCED"
            delivery.last_error = str(
                payload.get("reason") or "Email bounced by receiving server."
            )[:500]
        elif event_name == "message.failed":
            delivery.status = "FAILED"
            delivery.last_error = str(payload.get("reason") or "Email delivery failed.")[:500]
        elif event_name == "message.sent" and delivery.status == "PENDING":
            delivery.status = "SENT"
            delivery.sent_at = delivery.sent_at or now
        else:
            return False, event_name

        await db.commit()
        return True, event_name
    finally:
        reset_tenant_scope(tokens)


def _safe_csv_cell(value: str | None) -> str:
    text = str(value or "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{text}"
    return text


async def export_result_links_csv(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    audit: AuditContext,
) -> tuple[str, bytes]:
    """
    Mints fresh 90-day ResultAccessTokens for all cleared published students
    in the requested term and streams a formatted CSV file with human-readable
    headings and school-timezone expiry timestamps.
    """
    from app.modules.academic_structure.models import ClassGroup

    settings = get_settings()
    term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if term is None:
        raise ResourceNotFoundException("academic term", academic_term_id)

    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    _, school_tz = _resolve_school_timezone(config.timezone if config else None)

    rows = (
        await db.execute(
            select(
                TermReportCard.id,
                Student.first_name,
                Student.middle_name,
                Student.last_name,
                Student.admission_number,
                ClassGroup.display_name,
                Student.guardian_email,
            )
            .join(
                StudentEnrollment,
                StudentEnrollment.id == TermReportCard.student_enrollment_id,
            )
            .join(Student, Student.id == StudentEnrollment.student_id)
            .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == academic_term_id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.is_withheld.is_(False),
                TermReportCard.deleted_at.is_(None),
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
            .order_by(
                ClassGroup.display_name.asc(), Student.last_name.asc(), Student.first_name.asc()
            )
        )
    ).all()

    if not rows:
        raise ConflictException(
            "No cleared, published report cards were found for this term. Publish the term first before exporting result links."
        )

    now = datetime.now(UTC)
    expires_at = now + timedelta(days=90)
    expires_local = expires_at.astimezone(school_tz)
    formatted_expiry = expires_local.strftime("%b %d, %Y, %I:%M %p %Z").replace(" 0", " ")

    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    from app.modules.identity.services.domains import get_school_public_base_url

    school_row = (
        await db.execute(select(School).where(School.id == school_id))
    ).scalar_one_or_none()
    school_base_url = await get_school_public_base_url(db, school_row) if school_row else None
    verify_prefix = (
        f"{school_base_url}/results/verify"
        if school_base_url
        else f"{frontend_url}/s/{school_row.slug}/results/verify"
        if school_row
        else f"{frontend_url}/results/verify"
    )
    token_rows: list[dict[str, object]] = []
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(
        [
            "Student Name",
            "Admission Number",
            "Class Arm",
            "Guardian Email",
            "Verification Token",
            "Verification Link",
            "Expires At",
        ]
    )

    for card_id, fn, mn, ln, admission_number, class_group_name, guardian_email in rows:
        plain_token = secrets.token_urlsafe(32)
        token_rows.append(
            {
                "school_id": school_id,
                "term_report_card_id": card_id,
                "token_hash": _hash_token(plain_token),
                "expires_at": expires_at,
            }
        )
        full_name = " ".join(part for part in (fn, mn, ln) if part)
        verify_url = f"{verify_prefix}?token={quote(plain_token, safe='')}"
        writer.writerow(
            [
                _safe_csv_cell(full_name),
                _safe_csv_cell(admission_number),
                _safe_csv_cell(class_group_name),
                _safe_csv_cell(guardian_email),
                plain_token,
                verify_url,
                formatted_expiry,
            ]
        )

    await db.execute(insert(ResultAccessToken).values(token_rows))
    record_audit_log(
        db,
        audit,
        action="RESULT_LINKS_CSV_EXPORTED",
        resource_type="AcademicTerm",
        resource_id=academic_term_id,
        diff_payload={"links_exported": len(token_rows)},
    )
    await db.commit()

    safe_term = "".join(c if c.isalnum() or c in "-_" else "-" for c in term.name.lower()).strip(
        "-"
    )
    filename = f"result-links-{safe_term or 'term'}.csv"
    return filename, csv_buf.getvalue().encode("utf-8")
