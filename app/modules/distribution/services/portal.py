"""Public Student & Parent Portal services (session-cookie verified academic & fee overview)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import reset_tenant_scope, set_tenant_scope
from app.core.storage import storage_service
from app.modules.academic_structure.models import AcademicSession, AcademicTerm, ClassGroup
from app.modules.computation.models import TermReportCard
from app.modules.distribution.schemas import (
    PortalResultSummary,
    PortalStudentProfile,
    StudentPortalOverviewResponse,
    VerifiedReportCardResponse,
)
from app.modules.distribution.services.verification import _build_verified_report_card_response
from app.modules.finances.models import PaymentCheckoutToken
from app.modules.finances.services.payments import get_student_finance_ledger, quantize_money
from app.modules.identity.models import School, SchoolConfiguration
from app.modules.identity.services.domains import resolve_host_school_id
from app.modules.students.models import Student, StudentEnrollment


async def _resolve_portal_context(
    db: AsyncSession,
    raw_token: str | None,
    *,
    school_slug: str | None = None,
    request_host: str | None = None,
) -> tuple[School, Student, object]:
    """Validates the parent/student portal token and switches DB session to tenant scope."""
    if not raw_token or not raw_token.strip():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in with your ward's admission number and date of birth to continue.",
        )

    thash = hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()
    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        tok = (
            await db.execute(
                select(PaymentCheckoutToken).where(
                    PaymentCheckoutToken.token_hash == thash,
                    PaymentCheckoutToken.is_revoked.is_(False),
                    PaymentCheckoutToken.expires_at > datetime.now(UTC),
                    PaymentCheckoutToken.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if tok is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your portal session has expired. Please sign in again.",
            )

        school = (
            await db.execute(
                select(School).where(
                    School.id == tok.school_id,
                    School.is_active.is_(True),
                    School.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if school is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This school portal is currently inactive.",
            )

        host_school_id, _ = await resolve_host_school_id(db, request_host)
        if host_school_id is not None and host_school_id != school.id:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This session belongs to a different school.",
            )
        if school_slug and school_slug.strip():
            clean_slug = school_slug.strip().lower()
            if clean_slug not in {school.slug.lower(), school.official_code.lower()}:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="This session belongs to a different school.",
                )

        student = (
            await db.execute(
                select(Student).where(
                    Student.id == tok.student_id,
                    Student.school_id == school.id,
                    Student.deleted_at.is_(None),
                    Student.status == "ACTIVE",
                )
            )
        ).scalar_one_or_none()
        if student is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="We couldn't find an active student record for this session.",
            )

        reset_tenant_scope(tokens)
        tokens = set_tenant_scope(school.id, is_super_admin=False)
        await db.execute(
            text(
                "SELECT set_config('app.current_school_id', :sid, true), "
                "set_config('app.is_super_admin', 'false', true)"
            ),
            {"sid": str(school.id)},
        )
        return school, student, tokens
    except Exception:
        reset_tenant_scope(tokens)
        raise


async def get_student_portal_overview(
    db: AsyncSession,
    raw_token: str | None,
    *,
    school_slug: str | None = None,
    request_host: str | None = None,
) -> StudentPortalOverviewResponse:
    school, student, tokens = await _resolve_portal_context(
        db,
        raw_token,
        school_slug=school_slug,
        request_host=request_host,
    )
    try:
        ledger = await get_student_finance_ledger(db, school.id, student.id)
        open_invs = [i for i in ledger.invoices if i.balance_due > Decimal("0.00")]
        prior_bal = quantize_money(sum((i.balance_due for i in open_invs[1:]), Decimal("0.00")))
        latest_inv = ledger.invoices[0] if ledger.invoices else None

        stmt = (
            select(TermReportCard, AcademicTerm, AcademicSession, ClassGroup)
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .join(AcademicTerm, TermReportCard.academic_term_id == AcademicTerm.id)
            .join(AcademicSession, AcademicTerm.academic_session_id == AcademicSession.id)
            .join(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
            .where(
                TermReportCard.school_id == school.id,
                StudentEnrollment.student_id == student.id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
            )
            .order_by(AcademicSession.start_date.desc(), AcademicTerm.term_order.desc())
        )
        rows = (await db.execute(stmt)).all()
        published_results = [
            PortalResultSummary(
                report_card_id=card.id,
                academic_term_id=term.id,
                term_name=term.name,
                session_name=session.name,
                class_group_name=class_group.display_name,
                average_percentage=None if card.is_withheld else card.overall_percentage,
                position_in_class=None if card.is_withheld else card.class_position,
                class_size=None if card.is_withheld else card.total_students_in_arm,
                promotion_decision=None if card.is_withheld else card.promotion_decision,
                is_withheld=card.is_withheld,
                withheld_reason=card.withheld_reason if card.is_withheld else None,
                published_at=card.published_at,
            )
            for card, term, session, class_group in rows
        ]

        full_name = " ".join(
            part for part in (student.first_name, student.middle_name, student.last_name) if part
        )
        return StudentPortalOverviewResponse(
            student=PortalStudentProfile(
                student_id=student.id,
                student_name=full_name,
                admission_number=student.admission_number,
                gender=student.gender,
                date_of_birth=student.date_of_birth,
                class_group_name=ledger.class_group_name,
                guardian_name=student.guardian_name,
                guardian_email=student.guardian_email,
                guardian_phone=student.guardian_phone,
                school_slug=school.slug,
                school_code=school.official_code,
                school_name=school.name,
                school_logo_url=storage_service.public_url(school.logo_storage_path),
            ),
            total_outstanding=ledger.total_outstanding,
            prior_arrears_balance=prior_bal,
            current_term_invoice_id=latest_inv.id if latest_inv else None,
            current_term_invoice_number=latest_inv.invoice_number if latest_inv else None,
            published_results=published_results,
        )
    finally:
        reset_tenant_scope(tokens)


async def get_student_portal_report_card(
    db: AsyncSession,
    raw_token: str | None,
    report_card_id: UUID,
    *,
    school_slug: str | None = None,
    request_host: str | None = None,
) -> VerifiedReportCardResponse:
    school, student, tokens = await _resolve_portal_context(
        db,
        raw_token,
        school_slug=school_slug,
        request_host=request_host,
    )
    try:
        stmt = (
            select(TermReportCard, StudentEnrollment)
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .where(
                TermReportCard.id == report_card_id,
                TermReportCard.school_id == school.id,
                StudentEnrollment.student_id == student.id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
            )
        )
        row = (await db.execute(stmt)).first()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="We couldn't find that published report card for this student.",
            )
        card, enrollment = row

        if card.is_withheld:
            reason_text = f" ({card.withheld_reason})" if card.withheld_reason else ""
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"This report card is currently on hold{reason_text}. "
                    "Please clear any outstanding school fees or contact the school bursar for clearance."
                ),
            )

        config = (
            await db.execute(
                select(SchoolConfiguration).where(SchoolConfiguration.school_id == school.id)
            )
        ).scalar_one_or_none()

        report, _, _, _, _, _ = await _build_verified_report_card_response(
            db,
            school.id,
            card,
            student,
            enrollment,
            school=school,
            config=config,
            now=datetime.now(UTC),
        )
        return report
    finally:
        reset_tenant_scope(tokens)
