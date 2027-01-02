"""Public result token & QR verification and report card assembly."""

import hmac
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    ValidationException,
)
from app.core.rate_limit import (
    enforce_ip_and_subnet_limits,
    increment_window_counter,
)
from app.core.redis import get_redis
from app.core.storage import storage_service
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.distribution.models import ResultAccessToken
from app.modules.distribution.schemas import (
    QrVerifyResponse,
    ReportAttendanceSummary,
    ReportSchoolInfo,
    ReportStudentInfo,
    ReportSubjectItem,
    ReportSummaryInfo,
    ReportVerificationInfo,
    VerifiedReportCardResponse,
)
from app.modules.identity.models import School, SchoolConfiguration, StaffProfile
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import ClassSubject, Subject, SubjectOffering

VERIFY_RATE_LIMIT_PER_MINUTE = 20


def _hash_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def _sign_qr_payload(admission_number: str, term_code: str, total_obtained: Decimal) -> str:
    secret = get_settings().SECRET_KEY.encode("utf-8")
    body = f"VERIFY:{admission_number}:{term_code}:{total_obtained:.2f}"
    sig = hmac.new(secret, body.encode("utf-8"), sha256).hexdigest()[:12]
    return f"{body}:SIG_{sig}"


def verify_qr_payload(payload: str) -> QrVerifyResponse:
    parts = payload.strip().split(":")
    if len(parts) != 5 or parts[0] != "VERIFY" or not parts[4].startswith("SIG_"):
        raise ValidationException("This verification QR code is invalid or malformed.")
    _, admission_number, term_code, total_obtained, sig_part = parts
    body = f"VERIFY:{admission_number}:{term_code}:{total_obtained}"
    secret = get_settings().SECRET_KEY.encode("utf-8")
    expected_sig = hmac.new(secret, body.encode("utf-8"), sha256).hexdigest()[:12]
    provided_sig = sig_part.removeprefix("SIG_")
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ValidationException(
            "This report card QR signature could not be verified. It may have been altered."
        )
    return QrVerifyResponse(
        is_authentic=True,
        admission_number=admission_number,
        term_code=term_code,
        total_obtained=total_obtained,
    )


async def _enforce_verify_rate_limit(client_ip: str | None) -> None:
    try:
        redis = get_redis()
    except Exception:
        return
    await enforce_ip_and_subnet_limits(
        redis,
        prefix="results_verify",
        client_ip=client_ip,
        ip_limit=VERIFY_RATE_LIMIT_PER_MINUTE,
        subnet_limit=VERIFY_RATE_LIMIT_PER_MINUTE * 3,
        window_seconds=60,
        detail_ip="Too many verification attempts. Please wait a minute and try again.",
        detail_subnet="Too many verification attempts from this shared network. Please wait a minute and try again.",
        is_testing_env=get_settings().ENVIRONMENT in {"testing", "test"},
    )


async def verify_result_token(
    db: AsyncSession,
    raw_token: str,
    *,
    dob: date | None = None,
    admission_number: str | None = None,
    client_ip: str | None = None,
    school_slug: str | None = None,
    request_host: str | None = None,
) -> VerifiedReportCardResponse:
    await _enforce_verify_rate_limit(client_ip)
    if dob is None and (not admission_number or not admission_number.strip()):
        raise ValidationException(
            "Please enter the student's date of birth or admission number to view this report card."
        )

    await db.execute(text("SELECT set_config('app.is_super_admin', 'true', true)"))
    token_hash = _hash_token(raw_token)
    token = (
        await db.execute(
            select(ResultAccessToken).where(ResultAccessToken.token_hash == token_hash)
        )
    ).scalar_one_or_none()
    await db.execute(text("SELECT set_config('app.is_super_admin', 'false', true)"))

    if token is None or token.is_revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This result link is invalid or has been revoked.",
        )

    from app.modules.identity.services.domains import resolve_host_school_id

    school_row = (
        await db.execute(
            select(School).where(
                School.id == token.school_id,
                School.is_active.is_(True),
                School.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if school_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This result link is invalid or the school portal is currently inactive.",
        )
    host_school_id, _ = await resolve_host_school_id(db, request_host)
    if host_school_id is not None and host_school_id != school_row.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This result link belongs to a different school.",
        )
    if school_slug and school_slug.strip():
        clean_slug = school_slug.strip().lower()
        if clean_slug not in {school_row.slug.lower(), school_row.official_code.lower()}:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="This result link belongs to a different school.",
            )

    now = datetime.now(UTC)
    if token.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This result link has expired. Please request a fresh link from your school.",
        )
    if token.access_count >= token.max_access_limit:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="This result link has reached its maximum view limit.",
        )

    await db.execute(
        text(
            "SELECT set_config('app.current_school_id', :school_id, true), "
            "set_config('app.is_super_admin', 'false', true)"
        ),
        {"school_id": str(token.school_id)},
    )

    card = (
        await db.execute(
            select(TermReportCard).where(TermReportCard.id == token.term_report_card_id)
        )
    ).scalar_one_or_none()
    if card is None or card.publication_status != "PUBLISHED":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This report card is not available for viewing.",
        )

    enrollment = (
        await db.execute(
            select(StudentEnrollment).where(StudentEnrollment.id == card.student_enrollment_id)
        )
    ).scalar_one()
    student = (
        await db.execute(select(Student).where(Student.id == enrollment.student_id))
    ).scalar_one()

    fail_key = f"rl:results_verify_fail:{token.id}"
    try:
        fail_count = await get_redis().get(fail_key)
        if fail_count is not None and int(fail_count) >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many incorrect verification attempts for this result link. Please wait 15 minutes or contact your school.",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    dob_ok = dob is not None and student.date_of_birth == dob
    adm_ok = (
        admission_number is not None
        and student.admission_number.strip().lower() == admission_number.strip().lower()
    )
    if not (dob_ok or adm_ok):
        try:
            await increment_window_counter(get_redis(), fail_key, 900)
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The verification details do not match this student's record. Please check and try again.",
        )

    try:
        await get_redis().delete(fail_key)
    except Exception:
        pass

    if card.is_withheld:
        school = (await db.execute(select(School).where(School.id == token.school_id))).scalar_one()
        reason_text = f" ({card.withheld_reason})" if card.withheld_reason else ""
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                f"This report card is currently on hold{reason_text}. Please contact "
                f"{school.name}'s bursar or administration office for clearance."
            ),
        )

    inc_stmt = (
        update(ResultAccessToken)
        .where(
            ResultAccessToken.id == token.id,
            ResultAccessToken.access_count < ResultAccessToken.max_access_limit,
        )
        .values(
            access_count=ResultAccessToken.access_count + 1,
            last_accessed_at=now,
            last_accessed_ip=client_ip if client_ip else ResultAccessToken.last_accessed_ip,
        )
        .returning(ResultAccessToken.access_count)
    )
    updated_count = (await db.execute(inc_stmt)).scalar_one_or_none()
    if updated_count is None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="This result link has reached its maximum view limit.",
        )

    if card.publication_status == "PUBLISHED":
        cache_key = f"report_card:verified:{card.id}"
        try:
            cached = await get_redis().get(cache_key)
            if cached:
                await db.commit()
                return VerifiedReportCardResponse.model_validate_json(cached)
        except Exception:
            pass

    school = (await db.execute(select(School).where(School.id == token.school_id))).scalar_one()
    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == token.school_id)
        )
    ).scalar_one_or_none()

    response, _, _, _, _, _ = await _build_verified_report_card_response(
        db,
        token.school_id,
        card,
        student,
        enrollment,
        school=school,
        config=config,
        now=now,
    )
    if card.publication_status == "PUBLISHED":
        try:
            await get_redis().set(
                f"report_card:verified:{card.id}",
                response.model_dump_json(),
                ex=3600,
            )
        except Exception:
            pass
    await db.commit()
    return response


def _assemble_verified_report_card_response(
    *,
    card: TermReportCard,
    student: Student,
    school: School,
    config: SchoolConfiguration | None,
    term: AcademicTerm,
    session: AcademicSession,
    class_group: ClassGroup,
    level: AcademicLevel,
    department_name: str | None,
    subject_rows: list[tuple[SubjectResult, Subject]],
    score_rows: list[tuple[UUID, str, Decimal, Decimal, str, Decimal | None]],
    class_teacher_signature_url: str | None = None,
    now: datetime,
) -> VerifiedReportCardResponse:
    ca_totals: dict[UUID, Decimal] = {}
    exam_totals: dict[UUID, Decimal] = {}
    for cs_id, assessment_type, max_score, weight_percentage, score_status, raw_score in score_rows:
        if score_status != "SCORED" or raw_score is None or not max_score or max_score <= 0:
            val = Decimal("0.00")
        else:
            val = ((raw_score / max_score) * weight_percentage).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        if assessment_type == "EXAMINATION":
            exam_totals[cs_id] = exam_totals.get(cs_id, Decimal("0.00")) + val
        else:
            ca_totals[cs_id] = ca_totals.get(cs_id, Decimal("0.00")) + val

    full_name = " ".join(
        part for part in (student.first_name, student.middle_name, student.last_name) if part
    )
    term_code = f"{session.name}-T{term.term_order}"
    qr_payload = _sign_qr_payload(student.admission_number, term_code, card.total_marks_obtained)

    snapshot = card.frozen_config_snapshot or {}
    frozen_template = snapshot.get("report_card_template_id")
    template_id = frozen_template or (config.report_card_template_id if config else "default_v1")
    show_dept_pos = bool(
        snapshot.get(
            "show_department_position_on_report_card",
            config.show_department_position_on_report_card if config else False,
        )
    )
    show_level_pos = bool(
        snapshot.get(
            "show_level_position_on_report_card",
            config.show_level_position_on_report_card if config else False,
        )
    )
    show_subject_pos = bool(
        snapshot.get(
            "show_subject_position_on_report_card",
            config.show_subject_position_on_report_card if config else False,
        )
    )

    return VerifiedReportCardResponse(
        school=ReportSchoolInfo(
            name=school.name,
            school_type=school.school_type,
            address=school.address,
            city=school.city,
            state=school.state,
            logo_url=storage_service.public_url(school.logo_storage_path),
            stamp_url=storage_service.public_url(school.stamp_image_url),
            principal_signature_url=storage_service.public_url(school.principal_signature_url),
            report_card_template_id=template_id,
        ),
        student=ReportStudentInfo(
            admission_number=student.admission_number,
            full_name=full_name,
            academic_level=level.name,
            department=department_name,
            class_group=class_group.display_name,
            academic_session=session.name,
            term=term.name,
        ),
        attendance=ReportAttendanceSummary(
            times_school_opened=card.times_school_opened,
            times_present=card.times_present,
            times_absent=card.times_absent,
        ),
        summary=ReportSummaryInfo(
            total_subjects=len(subject_rows),
            total_obtainable=card.total_obtainable_marks,
            total_obtained=card.total_marks_obtained,
            percentage=card.overall_percentage,
            class_position=card.class_position if show_dept_pos else None,
            total_students_in_arm=card.total_students_in_arm,
            level_position=card.level_position if show_level_pos else None,
            total_students_in_level=card.total_students_in_level if show_level_pos else None,
            class_teacher_comment=card.teacher_comment,
            class_teacher_signature_url=class_teacher_signature_url,
            principal_comment=card.principal_comment,
            annual_cumulative_score=card.cumulative_average_percentage,
            promotion_decision=card.promotion_decision,
        ),
        subject_breakdown=[
            ReportSubjectItem(
                subject_code=subject.code,
                subject_name=subject.name,
                test_score=ca_totals.get(res.class_subject_id, Decimal("0.00")),
                exam_score=exam_totals.get(res.class_subject_id, Decimal("0.00")),
                total_score=res.total_score,
                grade=res.grade,
                remark=res.remark,
                subject_position=res.subject_position if show_subject_pos else None,
                class_average=res.class_average_score,
                first_term_score=res.first_term_score,
                second_term_score=res.second_term_score,
                third_term_score=res.third_term_score,
                cumulative_annual_score=res.cumulative_annual_score,
                cumulative_annual_grade=res.cumulative_annual_grade,
            )
            for res, subject in subject_rows
        ],
        verification=ReportVerificationInfo(
            qr_payload=qr_payload,
            issued_at=card.published_at or now,
            is_authentic=card.publication_status == "PUBLISHED",
        ),
    )


async def _build_verified_report_card_response(
    db: AsyncSession,
    school_id: UUID,
    card: TermReportCard,
    student: Student,
    enrollment: StudentEnrollment,
    *,
    school: School,
    config: SchoolConfiguration | None,
    now: datetime,
) -> tuple[
    VerifiedReportCardResponse, AcademicSession, AcademicTerm, ClassGroup, AcademicLevel, str | None
]:
    term = (
        await db.execute(select(AcademicTerm).where(AcademicTerm.id == card.academic_term_id))
    ).scalar_one()
    session = (
        await db.execute(
            select(AcademicSession).where(AcademicSession.id == term.academic_session_id)
        )
    ).scalar_one()
    class_group = (
        await db.execute(select(ClassGroup).where(ClassGroup.id == enrollment.class_group_id))
    ).scalar_one()
    level = (
        await db.execute(
            select(AcademicLevel).where(AcademicLevel.id == class_group.academic_level_id)
        )
    ).scalar_one()
    department_name: str | None = None
    if class_group.department_id is not None:
        dept = (
            await db.execute(select(Department).where(Department.id == class_group.department_id))
        ).scalar_one_or_none()
        department_name = dept.name if dept else None

    subject_rows = list(
        (
            await db.execute(
                select(SubjectResult, Subject)
                .join(ClassSubject, ClassSubject.id == SubjectResult.class_subject_id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .join(Subject, Subject.id == SubjectOffering.subject_id)
                .where(
                    SubjectResult.school_id == school_id,
                    SubjectResult.academic_term_id == card.academic_term_id,
                    SubjectResult.student_enrollment_id == card.student_enrollment_id,
                    SubjectResult.deleted_at.is_(None),
                )
                .order_by(Subject.name.asc())
            )
        ).all()
    )

    score_rows = list(
        (
            await db.execute(
                select(
                    AssessmentDefinition.class_subject_id,
                    AssessmentDefinition.assessment_type,
                    AssessmentDefinition.max_score,
                    AssessmentDefinition.weight_percentage,
                    AssessmentScore.score_status,
                    AssessmentScore.raw_score,
                )
                .join(
                    AssessmentDefinition,
                    AssessmentDefinition.id == AssessmentScore.assessment_definition_id,
                )
                .where(
                    AssessmentScore.school_id == school_id,
                    AssessmentScore.student_enrollment_id == card.student_enrollment_id,
                    AssessmentDefinition.academic_term_id == card.academic_term_id,
                )
            )
        ).all()
    )

    class_teacher_signature_url: str | None = None
    if class_group.class_teacher_id is not None:
        sig_path = (
            await db.execute(
                select(StaffProfile.signature_image_url).where(
                    StaffProfile.school_id == school_id,
                    StaffProfile.user_id == class_group.class_teacher_id,
                )
            )
        ).scalar_one_or_none()
        class_teacher_signature_url = storage_service.public_url(sig_path)

    response = _assemble_verified_report_card_response(
        card=card,
        student=student,
        school=school,
        config=config,
        term=term,
        session=session,
        class_group=class_group,
        level=level,
        department_name=department_name,
        subject_rows=subject_rows,
        score_rows=score_rows,
        class_teacher_signature_url=class_teacher_signature_url,
        now=now,
    )
    return response, session, term, class_group, level, department_name


async def get_staff_report_card_payload(
    db: AsyncSession,
    school_id: UUID,
    report_card_id: UUID,
    current_user,
) -> VerifiedReportCardResponse:
    """Fetches a TermReportCard payload for authorized staff (supports draft/published)."""
    from app.core.permissions import user_has_permission

    row = (
        await db.execute(
            select(TermReportCard, StudentEnrollment, Student)
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .join(Student, StudentEnrollment.student_id == Student.id)
            .where(
                TermReportCard.id == report_card_id,
                TermReportCard.school_id == school_id,
                TermReportCard.deleted_at.is_(None),
            )
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find that report card in your school's records.",
        )
    card, enrollment, student = row

    has_access = False
    for perm in ("students:register", "students:enroll", "reports:publish", "scores:approve"):
        if await user_has_permission(db, current_user, perm):
            has_access = True
            break
    if not has_access:
        ct_match = (
            await db.execute(
                select(ClassGroup.id).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.id == enrollment.class_group_id,
                    ClassGroup.class_teacher_id == current_user.id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).first()
        has_access = ct_match is not None
    if not has_access:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "You don't have permission to download this student's report card. "
                "Please ask your school administrator if you need access."
            ),
        )

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one()
    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    now = datetime.now(UTC)

    payload, *_ = await _build_verified_report_card_response(
        db,
        school_id,
        card,
        student,
        enrollment,
        school=school,
        config=config,
        now=now,
    )
    return payload
