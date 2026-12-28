from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import token_urlsafe
from uuid import UUID

from sqlalchemy import func, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictException, ResourceNotFoundException, ValidationException
from app.modules.assessments.models import ScoreSheetStatus
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.computation import services as computation_services
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.computation.schemas import (
    PublishTermRequest,
    PublishTermResponse,
    ResultLinkResponse,
)
from app.modules.distribution.models import ResultAccessToken
from app.modules.identity.models import SchoolConfiguration
from app.modules.students.models import AttendanceSummary

TOKEN_TTL_DAYS = 90


async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "PUBLICATION_CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


def _hash_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


async def publish_term(
    db: AsyncSession,
    school_id: UUID,
    req: PublishTermRequest,
    audit: AuditContext,
) -> PublishTermResponse:
    term = await computation_services.get_term(db, school_id, req.academic_term_id)
    if term.is_locked_for_scoring:
        raise ConflictException(
            "This term is already locked for scoring. Its results have been published and cannot "
            "be published again."
        )

    config_stmt = select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    config = (await db.execute(config_stmt)).scalar_one_or_none()
    if not config:
        raise ResourceNotFoundException("school configuration", school_id)

    status_stmt = select(ScoreSheetStatus).where(
        ScoreSheetStatus.school_id == school_id,
        ScoreSheetStatus.academic_term_id == term.id,
    )
    statuses = (await db.execute(status_stmt)).scalars().all()
    not_approved = [status for status in statuses if status.status != "APPROVED"]
    if not_approved or not statuses:
        raise ValidationException(
            f"Results cannot be published yet because {len(not_approved) or 1} score sheet(s) "
            "are not approved. Please approve the outstanding score sheets first."
        )

    cards_stmt = select(TermReportCard).where(
        TermReportCard.school_id == school_id,
        TermReportCard.academic_term_id == term.id,
    )
    cards = (await db.execute(cards_stmt)).scalars().all()
    if not cards:
        raise ValidationException(
            "Results cannot be published yet because no report cards have been calculated. "
            "Please calculate this term's results first."
        )
    published_cards = [card for card in cards if card.publication_status == "PUBLISHED"]
    if published_cards:
        raise ConflictException(
            "This term's report cards are already published and cannot be published again."
        )

    subject_results_count = (
        await db.execute(
            select(func.count())
            .select_from(SubjectResult)
            .where(
                SubjectResult.school_id == school_id,
                SubjectResult.academic_term_id == term.id,
            )
        )
    ).scalar_one()

    summaries_stmt = select(AttendanceSummary).where(
        AttendanceSummary.school_id == school_id,
        AttendanceSummary.academic_term_id == term.id,
        AttendanceSummary.deleted_at.is_(None),
    )
    summaries_by_enrollment = {
        s.student_enrollment_id: s for s in (await db.execute(summaries_stmt)).scalars().all()
    }
    for card in cards:
        summary = summaries_by_enrollment.get(card.student_enrollment_id)
        if summary is not None:
            if summary.times_present + summary.times_absent != summary.times_school_opened:
                raise ValidationException(
                    "Attendance totals do not match days opened for one or more learners. "
                    "Please verify attendance summaries before publishing."
                )
            card.times_school_opened = summary.times_school_opened
            card.times_present = summary.times_present
            card.times_absent = summary.times_absent

    snapshot = computation_services.build_snapshot(config)
    published_at = datetime.now(UTC)
    expires_at = published_at + timedelta(days=TOKEN_TTL_DAYS)
    result_links: list[ResultLinkResponse] = []
    card_refs = [(card.id, card.student_enrollment_id) for card in cards]

    # Flush attendance summary updates first, then bulk-update SubjectResult and TermReportCard
    await db.flush()
    await db.execute(
        update(SubjectResult)
        .where(
            SubjectResult.school_id == school_id,
            SubjectResult.academic_term_id == term.id,
        )
        .values(status="PUBLISHED", frozen_config_snapshot=snapshot)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(TermReportCard)
        .where(
            TermReportCard.school_id == school_id,
            TermReportCard.academic_term_id == term.id,
        )
        .values(
            publication_status="PUBLISHED",
            published_at=published_at,
            frozen_config_snapshot=snapshot,
        )
        .execution_options(synchronize_session=False)
    )

    if req.include_result_links:
        from app.modules.academic_structure.models import ClassGroup
        from app.modules.students.models import Student, StudentEnrollment

        enrollment_ids = [enr_id for _, enr_id in card_refs]
        student_meta_map: dict[UUID, tuple[str, str, str, str | None]] = {}
        if enrollment_ids:
            meta_rows = (
                await db.execute(
                    select(
                        StudentEnrollment.id,
                        Student.first_name,
                        Student.last_name,
                        Student.admission_number,
                        ClassGroup.display_name,
                        Student.guardian_email,
                    )
                    .join(Student, Student.id == StudentEnrollment.student_id)
                    .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
                    .where(StudentEnrollment.id.in_(enrollment_ids))
                )
            ).all()
            student_meta_map = {
                eid: (f"{fn} {ln}".strip(), adm, cg_name, g_email)
                for eid, fn, ln, adm, cg_name, g_email in meta_rows
            }

        token_rows: list[dict[str, object]] = []
        for card_id, enr_id in card_refs:
            plain_token = token_urlsafe(32)
            token_rows.append(
                {
                    "school_id": school_id,
                    "term_report_card_id": card_id,
                    "token_hash": _hash_token(plain_token),
                    "expires_at": expires_at,
                }
            )
            s_meta = student_meta_map.get(enr_id)
            result_links.append(
                ResultLinkResponse(
                    student_enrollment_id=enr_id,
                    student_name=s_meta[0] if s_meta else None,
                    admission_number=s_meta[1] if s_meta else None,
                    class_group_name=s_meta[2] if s_meta else None,
                    guardian_email=s_meta[3] if s_meta else None,
                    token=plain_token,
                    expires_at=expires_at,
                )
            )
        if token_rows:
            await db.execute(insert(ResultAccessToken).values(token_rows))

    term.is_locked_for_scoring = True
    record_audit_log(
        db,
        audit,
        action="TERM_PUBLISHED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={
            "after": {
                "report_cards_published": len(cards),
                "subject_results_published": subject_results_count,
                "result_tokens_generated": len(result_links),
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This term's results could not be published. Please try again.",
        code="TERM_PUBLICATION_CONFLICT",
    )
    return PublishTermResponse(
        academic_term_id=term.id,
        published_at=published_at,
        report_cards_published=len(cards),
        result_links=result_links,
    )
