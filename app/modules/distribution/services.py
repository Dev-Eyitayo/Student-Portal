import hmac
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    ConflictException,
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import user_has_permission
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
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.distribution.models import ResultAccessToken, StudentTermBehavioralRating
from app.modules.distribution.schemas import (
    BulkReportCardHoldRequest,
    BulkReportCardHoldResponse,
    BulkReportCardRemarksRequest,
    BulkReportCardRemarksResponse,
    NotifyTermResultsRequest,
    NotifyTermResultsResponse,
    QrVerifyResponse,
    ReportAttendanceSummary,
    ReportCardListItem,
    ReportCardListResponse,
    ReportCardListSummary,
    ReportCardRemarksResponse,
    ReportCardRemarksUpdateRequest,
    ReportSchoolInfo,
    ReportStudentInfo,
    ReportSubjectItem,
    ReportSummaryInfo,
    ReportVerificationInfo,
    StudentTranscriptResponse,
    TranscriptStudentInfo,
    TranscriptTermItem,
    VerifiedReportCardResponse,
)
from app.modules.distribution.tasks import send_term_result_notifications
from app.modules.identity.models import School, SchoolConfiguration, StaffProfile, User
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
    if not client_ip:
        return
    try:
        redis = get_redis()
    except Exception:
        return
    key = f"rl:results_verify:{client_ip}"
    try:
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60)
        if count > VERIFY_RATE_LIMIT_PER_MINUTE:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many verification attempts. Please wait a minute and try again.",
            )
    except HTTPException:
        raise
    except Exception:
        return


async def verify_result_token(
    db: AsyncSession,
    raw_token: str,
    *,
    dob: date | None = None,
    admission_number: str | None = None,
    client_ip: str | None = None,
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

    dob_ok = dob is not None and student.date_of_birth == dob
    adm_ok = (
        admission_number is not None
        and student.admission_number.strip().lower() == admission_number.strip().lower()
    )
    if not (dob_ok or adm_ok):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="The verification details do not match this student's record. Please check and try again.",
        )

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


async def update_report_card_remarks(
    db: AsyncSession,
    school_id: UUID,
    report_card_id: UUID,
    req: ReportCardRemarksUpdateRequest,
    current_user: User,
    audit: AuditContext,
) -> ReportCardRemarksResponse:
    card = (
        await db.execute(
            select(TermReportCard).where(
                TermReportCard.id == report_card_id,
                TermReportCard.school_id == school_id,
                TermReportCard.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if card is None:
        raise ResourceNotFoundException("report card", report_card_id)
    if card.publication_status == "PUBLISHED":
        raise ConflictException(
            "Remarks cannot be edited because this report card has already been published."
        )

    enrollment = (
        await db.execute(
            select(StudentEnrollment).where(StudentEnrollment.id == card.student_enrollment_id)
        )
    ).scalar_one()
    class_group = (
        await db.execute(select(ClassGroup).where(ClassGroup.id == enrollment.class_group_id))
    ).scalar_one()

    is_class_teacher = class_group.class_teacher_id == current_user.id
    can_publish = await user_has_permission(
        db,
        current_user,
        "reports:publish",
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )
    if not (is_class_teacher or can_publish):
        raise InsufficientPermissionException("reports:publish")

    if req.principal_comment is not None and not can_publish:
        raise InsufficientPermissionException("reports:publish")

    if req.teacher_comment is not None:
        card.teacher_comment = req.teacher_comment.strip() or None
    if req.principal_comment is not None:
        card.principal_comment = req.principal_comment.strip() or None

    # Mirror remarks back to StudentTermBehavioralRating if present or needed
    beh = (
        await db.execute(
            select(StudentTermBehavioralRating).where(
                StudentTermBehavioralRating.school_id == school_id,
                StudentTermBehavioralRating.academic_term_id == card.academic_term_id,
                StudentTermBehavioralRating.student_enrollment_id == card.student_enrollment_id,
                StudentTermBehavioralRating.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if beh is None and (card.teacher_comment or card.principal_comment):
        beh = StudentTermBehavioralRating(
            school_id=school_id,
            academic_term_id=card.academic_term_id,
            student_enrollment_id=card.student_enrollment_id,
        )
        db.add(beh)
    if beh is not None:
        if req.teacher_comment is not None:
            beh.teacher_comment = card.teacher_comment
        if req.principal_comment is not None:
            beh.principal_comment = card.principal_comment
        beh.updated_by_id = current_user.id

    record_audit_log(
        db,
        audit,
        action="REPORT_CARD_REMARKS_UPDATED",
        resource_type="TermReportCard",
        resource_id=card.id,
        diff_payload={
            "teacher_comment": card.teacher_comment,
            "principal_comment": card.principal_comment,
        },
    )
    await db.commit()
    return ReportCardRemarksResponse(
        id=card.id,
        student_enrollment_id=card.student_enrollment_id,
        academic_term_id=card.academic_term_id,
        teacher_comment=card.teacher_comment,
        principal_comment=card.principal_comment,
    )


async def bulk_update_report_card_remarks(
    db: AsyncSession,
    school_id: UUID,
    req: BulkReportCardRemarksRequest,
    current_user: User,
    audit: AuditContext,
) -> BulkReportCardRemarksResponse:
    if req.teacher_comment is None and req.principal_comment is None:
        raise ValidationException("Please provide a teacher remark or principal remark to apply.")

    unique_ids = set(req.report_card_ids)
    cards = list(
        (
            await db.execute(
                select(TermReportCard).where(
                    TermReportCard.id.in_(unique_ids),
                    TermReportCard.school_id == school_id,
                    TermReportCard.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    found_ids = {card.id for card in cards}
    missing_ids = [rid for rid in req.report_card_ids if rid not in found_ids]
    if missing_ids:
        raise ResourceNotFoundException("report card", missing_ids[0])

    if any(card.publication_status == "PUBLISHED" for card in cards):
        raise ConflictException(
            "Remarks cannot be edited because one or more selected report cards are already published."
        )

    enrollment_ids = [card.student_enrollment_id for card in cards]
    enrollments = {
        e.id: e
        for e in (
            await db.execute(
                select(StudentEnrollment).where(StudentEnrollment.id.in_(enrollment_ids))
            )
        )
        .scalars()
        .all()
    }
    class_group_ids = {e.class_group_id for e in enrollments.values()}
    class_groups = {
        cg.id: cg
        for cg in (await db.execute(select(ClassGroup).where(ClassGroup.id.in_(class_group_ids))))
        .scalars()
        .all()
    }

    for cg in class_groups.values():
        is_class_teacher = cg.class_teacher_id == current_user.id
        can_publish = await user_has_permission(
            db,
            current_user,
            "reports:publish",
            department_id=cg.department_id,
            academic_level_id=cg.academic_level_id,
            class_group_id=cg.id,
        )
        if not (is_class_teacher or can_publish):
            raise InsufficientPermissionException("reports:publish")
        if req.principal_comment is not None and not can_publish:
            raise InsufficientPermissionException("reports:publish")

    for card in cards:
        if req.teacher_comment is not None:
            card.teacher_comment = req.teacher_comment.strip() or None
        if req.principal_comment is not None:
            card.principal_comment = req.principal_comment.strip() or None

    # Mirror bulk remarks back to StudentTermBehavioralRating
    term_ids = {c.academic_term_id for c in cards}
    existing_behs = {
        (b.academic_term_id, b.student_enrollment_id): b
        for b in (
            await db.execute(
                select(StudentTermBehavioralRating).where(
                    StudentTermBehavioralRating.school_id == school_id,
                    StudentTermBehavioralRating.academic_term_id.in_(term_ids),
                    StudentTermBehavioralRating.student_enrollment_id.in_(enrollment_ids),
                    StudentTermBehavioralRating.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    }
    for card in cards:
        beh = existing_behs.get((card.academic_term_id, card.student_enrollment_id))
        if beh is None and (card.teacher_comment or card.principal_comment):
            beh = StudentTermBehavioralRating(
                school_id=school_id,
                academic_term_id=card.academic_term_id,
                student_enrollment_id=card.student_enrollment_id,
            )
            db.add(beh)
            existing_behs[(card.academic_term_id, card.student_enrollment_id)] = beh
        if beh is not None:
            if req.teacher_comment is not None:
                beh.teacher_comment = card.teacher_comment
            if req.principal_comment is not None:
                beh.principal_comment = card.principal_comment
            beh.updated_by_id = current_user.id

    record_audit_log(
        db,
        audit,
        action="REPORT_CARD_BULK_REMARKS_UPDATED",
        resource_type="TermReportCard",
        resource_id=cards[0].academic_term_id,
        diff_payload={"updated_count": len(cards)},
    )
    await db.commit()
    return BulkReportCardRemarksResponse(
        updated_count=len(cards),
        message=f"Updated remarks for {len(cards)} student(s).",
    )


async def queue_term_result_notifications(
    db: AsyncSession,
    school_id: UUID,
    req: NotifyTermResultsRequest,
    audit: AuditContext,
) -> NotifyTermResultsResponse:
    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one()
    term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == req.academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if term is None:
        raise ResourceNotFoundException("academic term", req.academic_term_id)
    session = (
        await db.execute(
            select(AcademicSession).where(AcademicSession.id == term.academic_session_id)
        )
    ).scalar_one()

    enrollment_ids = [item.student_enrollment_id for item in req.result_links]
    token_hashes = [_hash_token(item.token) for item in req.result_links]

    rows = (
        await db.execute(
            select(
                StudentEnrollment.id,
                Student,
                ResultAccessToken.token_hash,
                TermReportCard.is_withheld,
            )
            .join(Student, Student.id == StudentEnrollment.student_id)
            .join(
                TermReportCard,
                TermReportCard.student_enrollment_id == StudentEnrollment.id,
            )
            .join(
                ResultAccessToken,
                ResultAccessToken.term_report_card_id == TermReportCard.id,
            )
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.id.in_(enrollment_ids),
                TermReportCard.academic_term_id == term.id,
                TermReportCard.publication_status == "PUBLISHED",
                ResultAccessToken.token_hash.in_(token_hashes),
                ResultAccessToken.is_revoked.is_(False),
            )
        )
    ).all()
    verified_pairs = {(eid, th): (stu, is_withheld) for eid, stu, th, is_withheld in rows}

    recipients: list[dict[str, str]] = []
    skipped_withheld = 0
    for item in req.result_links:
        match = verified_pairs.get((item.student_enrollment_id, _hash_token(item.token)))
        if match is None:
            continue
        student, is_withheld = match
        if is_withheld:
            skipped_withheld += 1
            continue
        if not student.guardian_email:
            continue
        recipients.append(
            {
                "token": item.token,
                "guardian_email": student.guardian_email,
                "guardian_name": student.guardian_name,
                "student_name": f"{student.first_name} {student.last_name}",
            }
        )

    if recipients:
        send_term_result_notifications.delay(
            school_name=school.name,
            term_name=term.name,
            session_name=session.name,
            recipients=recipients,
        )

    record_audit_log(
        db,
        audit,
        action="TERM_RESULT_NOTIFICATIONS_QUEUED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={
            "notifications_queued": len(recipients),
            "skipped_withheld": skipped_withheld,
        },
    )
    await db.commit()
    message = f"Queued {len(recipients)} parent result notification(s)."
    if skipped_withheld:
        message += f" {skipped_withheld} withheld result(s) were skipped."
    return NotifyTermResultsResponse(
        academic_term_id=term.id,
        notifications_queued=len(recipients),
        skipped_withheld=skipped_withheld,
        message=message,
    )


def _escape_ilike(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _apply_report_card_filters(
    stmt,
    *,
    promotion_decision: str | None = None,
    hold_status: str | None = None,
    remark_status: str | None = None,
    score_band: str | None = None,
    withheld_reason: str | None = None,
    search: str | None = None,
):
    from sqlalchemy import or_

    dec = promotion_decision.strip().upper() if promotion_decision else None
    if dec:
        stmt = stmt.where(
            func.upper(func.coalesce(TermReportCard.promotion_decision, "")) == dec
        )
    if hold_status == "withheld":
        stmt = stmt.where(TermReportCard.is_withheld.is_(True))
    elif hold_status == "cleared":
        stmt = stmt.where(TermReportCard.is_withheld.is_(False))

    if remark_status == "missing_teacher":
        stmt = stmt.where(func.coalesce(func.btrim(TermReportCard.teacher_comment), "") == "")
    elif remark_status == "missing_principal":
        stmt = stmt.where(func.coalesce(func.btrim(TermReportCard.principal_comment), "") == "")
    elif remark_status == "complete":
        stmt = stmt.where(
            func.coalesce(func.btrim(TermReportCard.teacher_comment), "") != "",
            func.coalesce(func.btrim(TermReportCard.principal_comment), "") != "",
        )

    average_expr = func.coalesce(
        TermReportCard.cumulative_average_percentage, TermReportCard.overall_percentage
    )
    if score_band == "distinction":
        stmt = stmt.where(average_expr >= Decimal("70"))
    elif score_band == "credit":
        stmt = stmt.where(average_expr >= Decimal("50"), average_expr < Decimal("70"))
    elif score_band == "pass":
        stmt = stmt.where(average_expr >= Decimal("40"), average_expr < Decimal("50"))
    elif score_band == "fail":
        stmt = stmt.where(average_expr < Decimal("40"))

    if withheld_reason and withheld_reason.strip():
        stmt = stmt.where(TermReportCard.withheld_reason == withheld_reason.strip())

    if search and search.strip():
        pattern = f"%{_escape_ilike(search.strip())}%"
        stmt = stmt.where(
            or_(
                Student.first_name.ilike(pattern, escape="\\"),
                Student.last_name.ilike(pattern, escape="\\"),
                func.concat(Student.first_name, " ", Student.last_name).ilike(
                    pattern, escape="\\"
                ),
                Student.admission_number.ilike(pattern, escape="\\"),
                ClassGroup.display_name.ilike(pattern, escape="\\"),
                func.coalesce(TermReportCard.withheld_reason, "").ilike(
                    pattern, escape="\\"
                ),
            )
        )
    return stmt


async def list_report_cards(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    class_group_id: UUID | None,
    current_user: User,
    *,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    promotion_decision: str | None = None,
    hold_status: str | None = None,
    remark_status: str | None = None,
    score_band: str | None = None,
    withheld_reason: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> ReportCardListResponse:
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

    cg_stmt = select(ClassGroup).where(
        ClassGroup.school_id == school_id,
        ClassGroup.academic_session_id == term.academic_session_id,
        ClassGroup.deleted_at.is_(None),
    )
    if class_group_id is not None:
        cg_stmt = cg_stmt.where(ClassGroup.id == class_group_id)
    else:
        if academic_level_id is not None:
            cg_stmt = cg_stmt.where(ClassGroup.academic_level_id == academic_level_id)
        if department_id is not None:
            cg_stmt = cg_stmt.where(ClassGroup.department_id == department_id)

    groups = list((await db.execute(cg_stmt)).scalars().all())
    if not groups:
        raise ResourceNotFoundException(
            "class group", class_group_id or academic_level_id or department_id
        )

    has_school_wide_access = await user_has_permission(
        db, current_user, "reports:publish"
    ) or await user_has_permission(db, current_user, "scores:approve")
    if not has_school_wide_access:
        accessible_groups: list[ClassGroup] = []
        for group in groups:
            can_publish = await user_has_permission(
                db,
                current_user,
                "reports:publish",
                department_id=group.department_id,
                academic_level_id=group.academic_level_id,
                class_group_id=group.id,
            )
            can_approve = await user_has_permission(
                db,
                current_user,
                "scores:approve",
                department_id=group.department_id,
                academic_level_id=group.academic_level_id,
                class_group_id=group.id,
            )
            if can_publish or can_approve or group.class_teacher_id == current_user.id:
                accessible_groups.append(group)
        if not accessible_groups:
            raise InsufficientPermissionException(permission_code="scores:approve")
        groups = accessible_groups

    group_ids = [g.id for g in groups]

    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    thresholds = (
        config.annual_results_schema.get("promotion_thresholds", {})
        if config and config.annual_results_schema
        else {}
    )
    pass_mark = Decimal(str(thresholds.get("promoted_min_percentage", "50.00")))

    base_filters = (
        TermReportCard.school_id == school_id,
        TermReportCard.academic_term_id == term.id,
        StudentEnrollment.class_group_id.in_(group_ids),
        StudentEnrollment.deleted_at.is_(None),
        Student.deleted_at.is_(None),
        TermReportCard.deleted_at.is_(None),
    )
    average_expr = func.coalesce(
        TermReportCard.cumulative_average_percentage, TermReportCard.overall_percentage
    )

    (
        students_computed,
        avg_score,
        passing_count,
        any_published,
        withheld_count,
        teacher_remarks_missing,
        principal_remarks_missing,
    ) = (
        await db.execute(
            select(
                func.count(),
                func.avg(average_expr),
                func.sum(case((average_expr >= pass_mark, 1), else_=0)),
                func.bool_or(TermReportCard.publication_status == "PUBLISHED"),
                func.sum(case((TermReportCard.is_withheld.is_(True), 1), else_=0)),
                func.sum(
                    case(
                        (func.coalesce(func.btrim(TermReportCard.teacher_comment), "") == "", 1),
                        else_=0,
                    )
                ),
                func.sum(
                    case(
                        (func.coalesce(func.btrim(TermReportCard.principal_comment), "") == "", 1),
                        else_=0,
                    )
                ),
            )
            .select_from(TermReportCard)
            .join(StudentEnrollment, StudentEnrollment.id == TermReportCard.student_enrollment_id)
            .join(Student, Student.id == StudentEnrollment.student_id)
            .where(*base_filters)
        )
    ).one()

    class_average = (
        str(Decimal(str(avg_score)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if avg_score is not None
        else None
    )
    pass_rate = (
        float(
            ((Decimal(passing_count) / Decimal(students_computed)) * Decimal("100")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        )
        if students_computed
        else None
    )
    term_status = (
        "PUBLISHED" if any_published else ("LOCKED" if term.is_locked_for_scoring else "DRAFT")
    )

    count_stmt = (
        select(func.count())
        .select_from(TermReportCard)
        .join(StudentEnrollment, StudentEnrollment.id == TermReportCard.student_enrollment_id)
        .join(Student, Student.id == StudentEnrollment.student_id)
        .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
        .where(*base_filters)
    )
    count_stmt = _apply_report_card_filters(
        count_stmt,
        promotion_decision=promotion_decision,
        hold_status=hold_status,
        remark_status=remark_status,
        score_band=score_band,
        withheld_reason=withheld_reason,
        search=search,
    )
    total = (await db.execute(count_stmt)).scalar_one()

    hold_reasons_rows = (
        (
            await db.execute(
                select(func.distinct(TermReportCard.withheld_reason))
                .join(
                    StudentEnrollment,
                    StudentEnrollment.id == TermReportCard.student_enrollment_id,
                )
                .join(Student, Student.id == StudentEnrollment.student_id)
                .where(
                    *base_filters,
                    TermReportCard.is_withheld.is_(True),
                    TermReportCard.withheld_reason.is_not(None),
                )
                .order_by(TermReportCard.withheld_reason.asc())
            )
        )
        .scalars()
        .all()
    )
    hold_reasons = [r for r in hold_reasons_rows if r]

    start = (page - 1) * page_size
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 0

    paged_stmt = (
        select(TermReportCard, Student, ClassGroup.display_name)
        .join(StudentEnrollment, StudentEnrollment.id == TermReportCard.student_enrollment_id)
        .join(Student, Student.id == StudentEnrollment.student_id)
        .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
        .where(*base_filters)
    )
    paged_stmt = _apply_report_card_filters(
        paged_stmt,
        promotion_decision=promotion_decision,
        hold_status=hold_status,
        remark_status=remark_status,
        score_band=score_band,
        withheld_reason=withheld_reason,
        search=search,
    )
    paged_stmt = (
        paged_stmt.order_by(
            TermReportCard.class_position.asc().nulls_last(),
            Student.last_name.asc(),
            Student.first_name.asc(),
        )
        .limit(page_size)
        .offset(start)
    )
    paged_rows = (await db.execute(paged_stmt)).all()
    paged_enr_ids = [card.student_enrollment_id for card, _, _ in paged_rows]
    beh_by_enr: dict[UUID, StudentTermBehavioralRating] = {}
    if paged_enr_ids:
        beh_by_enr = {
            b.student_enrollment_id: b
            for b in (
                await db.execute(
                    select(StudentTermBehavioralRating).where(
                        StudentTermBehavioralRating.school_id == school_id,
                        StudentTermBehavioralRating.academic_term_id == term.id,
                        StudentTermBehavioralRating.student_enrollment_id.in_(paged_enr_ids),
                        StudentTermBehavioralRating.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        }

    items = []
    for card, student, cg_name in paged_rows:
        beh = beh_by_enr.get(card.student_enrollment_id)
        tc = card.teacher_comment
        pc = card.principal_comment
        if card.publication_status != "PUBLISHED" and beh is not None:
            if not tc and beh.teacher_comment:
                tc = beh.teacher_comment
            if not pc and beh.principal_comment:
                pc = beh.principal_comment
        items.append(
            ReportCardListItem(
                id=card.id,
                student_enrollment_id=card.student_enrollment_id,
                student_id=student.id,
                admission_number=student.admission_number,
                student_name=f"{student.first_name} {student.last_name}".strip(),
                class_group_name=cg_name,
                overall_percentage=str(card.overall_percentage),
                cumulative_average_percentage=(
                    str(card.cumulative_average_percentage)
                    if card.cumulative_average_percentage is not None
                    else None
                ),
                class_position=card.class_position,
                total_students_in_arm=card.total_students_in_arm,
                level_position=card.level_position,
                total_students_in_level=card.total_students_in_level,
                promotion_decision=card.promotion_decision,
                teacher_comment=tc,
                principal_comment=pc,
                publication_status=card.publication_status,
                is_withheld=card.is_withheld,
                withheld_reason=card.withheld_reason,
                withheld_at=card.withheld_at,
            )
        )

    return ReportCardListResponse(
        items=items,
        summary=ReportCardListSummary(
            students_computed=students_computed,
            class_average=class_average,
            pass_rate=pass_rate,
            term_status=term_status,
            withheld_count=int(withheld_count or 0),
            teacher_remarks_missing=int(teacher_remarks_missing or 0),
            principal_remarks_missing=int(principal_remarks_missing or 0),
            hold_reasons=hold_reasons,
        ),
        meta=PageMeta(page=page, page_size=page_size, total=total, total_pages=total_pages),
    )


async def bulk_update_report_card_holds(
    db: AsyncSession,
    school_id: UUID,
    req: BulkReportCardHoldRequest,
    current_user: User,
    audit: AuditContext,
) -> BulkReportCardHoldResponse:
    if req.apply_to_filter:
        if req.academic_term_id is None:
            raise ValidationException(
                "Academic term is required when applying holds to filtered students."
            )
        term = (
            await db.execute(
                select(AcademicTerm).where(
                    AcademicTerm.id == req.academic_term_id,
                    AcademicTerm.school_id == school_id,
                    AcademicTerm.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if term is None:
            raise ResourceNotFoundException("academic term", req.academic_term_id)

        cg_stmt = select(ClassGroup).where(
            ClassGroup.school_id == school_id,
            ClassGroup.academic_session_id == term.academic_session_id,
            ClassGroup.deleted_at.is_(None),
        )
        if req.class_group_id is not None:
            cg_stmt = cg_stmt.where(ClassGroup.id == req.class_group_id)
        else:
            if req.academic_level_id is not None:
                lvl = (
                    await db.execute(
                        select(AcademicLevel.id).where(
                            AcademicLevel.id == req.academic_level_id,
                            AcademicLevel.school_id == school_id,
                            AcademicLevel.deleted_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if lvl is None:
                    raise ResourceNotFoundException("academic level", req.academic_level_id)
                cg_stmt = cg_stmt.where(ClassGroup.academic_level_id == req.academic_level_id)
            if req.department_id is not None:
                dept = (
                    await db.execute(
                        select(Department.id).where(
                            Department.id == req.department_id,
                            Department.school_id == school_id,
                            Department.deleted_at.is_(None),
                        )
                    )
                ).scalar_one_or_none()
                if dept is None:
                    raise ResourceNotFoundException("department", req.department_id)
                cg_stmt = cg_stmt.where(ClassGroup.department_id == req.department_id)

        groups = list((await db.execute(cg_stmt)).scalars().all())
        if not groups:
            raise ResourceNotFoundException(
                "class group", req.class_group_id or req.academic_level_id or req.department_id
            )
        has_school_wide_publish = await user_has_permission(db, current_user, "reports:publish")
        if not has_school_wide_publish:
            accessible_groups: list[ClassGroup] = []
            for cg in groups:
                if (
                    cg.class_teacher_id == current_user.id
                    or await user_has_permission(
                        db,
                        current_user,
                        "reports:publish",
                        department_id=cg.department_id,
                        academic_level_id=cg.academic_level_id,
                        class_group_id=cg.id,
                    )
                ):
                    accessible_groups.append(cg)
            if not accessible_groups:
                raise InsufficientPermissionException("reports:publish")
            groups = accessible_groups

        stmt = (
            select(TermReportCard)
            .join(StudentEnrollment, StudentEnrollment.id == TermReportCard.student_enrollment_id)
            .join(Student, Student.id == StudentEnrollment.student_id)
            .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == req.academic_term_id,
                StudentEnrollment.class_group_id.in_([cg.id for cg in groups]),
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
                TermReportCard.deleted_at.is_(None),
            )
            .with_for_update(of=TermReportCard)
        )
        stmt = _apply_report_card_filters(
            stmt,
            promotion_decision=req.promotion_decision,
            hold_status=req.hold_status,
            remark_status=req.remark_status,
            score_band=req.score_band,
            withheld_reason=req.filter_withheld_reason,
            search=req.search,
        )
        cards = list((await db.execute(stmt)).scalars().all())
        if not cards:
            raise ValidationException("No matching report cards found for the selected filter.")
    else:
        if not req.report_card_ids:
            raise ValidationException("Please select at least one report card.")
        report_card_ids = list(dict.fromkeys(req.report_card_ids))
        cards = list(
            (
                await db.execute(
                    select(TermReportCard)
                    .where(
                        TermReportCard.school_id == school_id,
                        TermReportCard.id.in_(report_card_ids),
                        TermReportCard.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        found_ids = {c.id for c in cards}
        missing_ids = [rid for rid in report_card_ids if rid not in found_ids]
        if missing_ids:
            raise ResourceNotFoundException("report card", missing_ids[0])

        enr_ids = [c.student_enrollment_id for c in cards]
        cg_ids = set(
            (
                await db.execute(
                    select(StudentEnrollment.class_group_id).where(
                        StudentEnrollment.id.in_(enr_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        for cg in (
            await db.execute(select(ClassGroup).where(ClassGroup.id.in_(cg_ids)))
        ).scalars().all():
            if cg.class_teacher_id != current_user.id and not await user_has_permission(
                db,
                current_user,
                "reports:publish",
                department_id=cg.department_id,
                academic_level_id=cg.academic_level_id,
                class_group_id=cg.id,
            ):
                raise InsufficientPermissionException("reports:publish")

    now = datetime.now(UTC)
    reason = (req.withheld_reason or "").strip() or "Outstanding school fee clearance"
    for card in cards:
        if req.is_withheld:
            card.is_withheld = True
            card.withheld_reason = reason
            card.withheld_at = now
            card.withheld_by_id = current_user.id
        else:
            card.is_withheld = False
            card.withheld_reason = None
            card.withheld_at = None
            card.withheld_by_id = None

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="REPORT_CARD_HOLD_UPDATED",
        resource_type="TermReportCard",
        resource_id=cards[0].id,
        diff_payload={
            "updated_count": len(cards),
            "sample_report_card_ids": [str(c.id) for c in cards[:20]],
            "apply_to_filter": req.apply_to_filter,
            "is_withheld": req.is_withheld,
            "withheld_reason": reason if req.is_withheld else None,
        },
    )
    await db.commit()

    count = len(cards)
    action_label = "put on hold" if req.is_withheld else "released for parent access"
    return BulkReportCardHoldResponse(
        updated_count=count,
        is_withheld=req.is_withheld,
        message=f"{count} report card(s) {action_label}.",
    )


async def get_student_transcript(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    current_user: User,
) -> StudentTranscriptResponse:
    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id,
                Student.school_id == school_id,
                Student.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if student is None:
        raise ResourceNotFoundException("student", student_id)

    enrollments = list(
        (
            await db.execute(
                select(StudentEnrollment)
                .join(AcademicSession, AcademicSession.id == StudentEnrollment.academic_session_id)
                .where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.student_id == student_id,
                    StudentEnrollment.deleted_at.is_(None),
                )
                .order_by(AcademicSession.start_date.asc())
            )
        )
        .scalars()
        .all()
    )

    has_access = False
    for perm in ("students:register", "students:enroll", "reports:publish", "scores:approve"):
        if await user_has_permission(db, current_user, perm):
            has_access = True
            break
    if not has_access and enrollments:
        cg_ids = [e.class_group_id for e in enrollments]
        ct_match = (
            await db.execute(
                select(ClassGroup.id).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.id.in_(cg_ids),
                    ClassGroup.class_teacher_id == current_user.id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).first()
        has_access = ct_match is not None
    if not has_access:
        raise InsufficientPermissionException(permission_code="reports:publish")

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one()
    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()

    current_class_name: str | None = None
    if enrollments:
        latest_cg = (
            await db.execute(
                select(ClassGroup.display_name).where(
                    ClassGroup.id == enrollments[-1].class_group_id
                )
            )
        ).scalar_one_or_none()
        current_class_name = latest_cg

    enrollment_by_id = {e.id: e for e in enrollments}
    terms: list[TranscriptTermItem] = []
    if enrollment_by_id:
        card_rows = (
            (
                await db.execute(
                    select(TermReportCard)
                    .join(AcademicTerm, AcademicTerm.id == TermReportCard.academic_term_id)
                    .join(AcademicSession, AcademicSession.id == AcademicTerm.academic_session_id)
                    .where(
                        TermReportCard.school_id == school_id,
                        TermReportCard.student_enrollment_id.in_(list(enrollment_by_id.keys())),
                        TermReportCard.deleted_at.is_(None),
                    )
                    .order_by(AcademicSession.start_date.asc(), AcademicTerm.term_order.asc())
                )
            )
            .scalars()
            .all()
        )

        now = datetime.now(UTC)
        if card_rows:
            term_ids = list({c.academic_term_id for c in card_rows})
            enr_ids = list({c.student_enrollment_id for c in card_rows})
            cg_ids = list({enrollment_by_id[eid].class_group_id for eid in enr_ids})

            terms_by_id = {
                t.id: t
                for t in (
                    await db.execute(select(AcademicTerm).where(AcademicTerm.id.in_(term_ids)))
                )
                .scalars()
                .all()
            }
            session_ids = list({t.academic_session_id for t in terms_by_id.values()})
            sessions_by_id = {
                s.id: s
                for s in (
                    await db.execute(
                        select(AcademicSession).where(AcademicSession.id.in_(session_ids))
                    )
                )
                .scalars()
                .all()
            }
            cgs_by_id = {
                cg.id: cg
                for cg in (await db.execute(select(ClassGroup).where(ClassGroup.id.in_(cg_ids))))
                .scalars()
                .all()
            }
            level_ids = list({cg.academic_level_id for cg in cgs_by_id.values()})
            levels_by_id = {
                lvl.id: lvl
                for lvl in (
                    await db.execute(select(AcademicLevel).where(AcademicLevel.id.in_(level_ids)))
                )
                .scalars()
                .all()
            }
            dept_ids = list({cg.department_id for cg in cgs_by_id.values() if cg.department_id})
            depts_by_id: dict[UUID, Department] = {}
            if dept_ids:
                depts_by_id = {
                    d.id: d
                    for d in (
                        await db.execute(select(Department).where(Department.id.in_(dept_ids)))
                    )
                    .scalars()
                    .all()
                }

            all_subject_rows = (
                await db.execute(
                    select(SubjectResult, Subject)
                    .join(ClassSubject, ClassSubject.id == SubjectResult.class_subject_id)
                    .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                    .join(Subject, Subject.id == SubjectOffering.subject_id)
                    .where(
                        SubjectResult.school_id == school_id,
                        SubjectResult.academic_term_id.in_(term_ids),
                        SubjectResult.student_enrollment_id.in_(enr_ids),
                        SubjectResult.deleted_at.is_(None),
                    )
                    .order_by(Subject.name.asc())
                )
            ).all()
            subjects_by_key: dict[tuple[UUID, UUID], list[tuple[SubjectResult, Subject]]] = {}
            for res, subj in all_subject_rows:
                subjects_by_key.setdefault(
                    (res.academic_term_id, res.student_enrollment_id), []
                ).append((res, subj))

            all_score_rows = (
                await db.execute(
                    select(
                        AssessmentDefinition.academic_term_id,
                        AssessmentScore.student_enrollment_id,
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
                        AssessmentScore.student_enrollment_id.in_(enr_ids),
                        AssessmentDefinition.academic_term_id.in_(term_ids),
                    )
                )
            ).all()
            scores_by_key: dict[
                tuple[UUID, UUID], list[tuple[UUID, str, Decimal, Decimal, str, Decimal | None]]
            ] = {}
            for tid, eid, cs_id, atype, max_s, weight_p, s_status, raw_s in all_score_rows:
                scores_by_key.setdefault((tid, eid), []).append(
                    (cs_id, atype, max_s, weight_p, s_status, raw_s)
                )

            teacher_ids = list(
                {cg.class_teacher_id for cg in cgs_by_id.values() if cg.class_teacher_id}
            )
            sig_by_teacher_id: dict[UUID, str | None] = {}
            if teacher_ids:
                sig_rows = (
                    await db.execute(
                        select(StaffProfile.user_id, StaffProfile.signature_image_url).where(
                            StaffProfile.school_id == school_id,
                            StaffProfile.user_id.in_(teacher_ids),
                        )
                    )
                ).all()
                sig_by_teacher_id = {
                    uid: storage_service.public_url(path) for uid, path in sig_rows
                }

            for card in card_rows:
                enrollment = enrollment_by_id[card.student_enrollment_id]
                term = terms_by_id[card.academic_term_id]
                session = sessions_by_id[term.academic_session_id]
                class_group = cgs_by_id[enrollment.class_group_id]
                level = levels_by_id[class_group.academic_level_id]
                dept_name = (
                    depts_by_id[class_group.department_id].name
                    if class_group.department_id and class_group.department_id in depts_by_id
                    else None
                )
                report_card = _assemble_verified_report_card_response(
                    card=card,
                    student=student,
                    school=school,
                    config=config,
                    term=term,
                    session=session,
                    class_group=class_group,
                    level=level,
                    department_name=dept_name,
                    subject_rows=subjects_by_key.get(
                        (card.academic_term_id, card.student_enrollment_id), []
                    ),
                    score_rows=scores_by_key.get(
                        (card.academic_term_id, card.student_enrollment_id), []
                    ),
                    class_teacher_signature_url=sig_by_teacher_id.get(class_group.class_teacher_id)
                    if class_group.class_teacher_id
                    else None,
                    now=now,
                )
                terms.append(
                    TranscriptTermItem(
                        report_card_id=card.id,
                        academic_session_id=session.id,
                        session_name=session.name,
                        academic_term_id=term.id,
                        term_name=term.name,
                        term_order=term.term_order,
                        class_group_name=class_group.display_name,
                        academic_level_name=level.name,
                        department_name=dept_name,
                        publication_status=card.publication_status,
                        report_card=report_card,
                    )
                )

    cumulative_average: Decimal | None = None
    if terms:
        total_pct = sum((t.report_card.summary.percentage for t in terms), Decimal("0.00"))
        cumulative_average = (total_pct / Decimal(len(terms))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    full_name = " ".join(
        part for part in (student.first_name, student.middle_name, student.last_name) if part
    )
    return StudentTranscriptResponse(
        school=ReportSchoolInfo(
            name=school.name,
            school_type=school.school_type,
            address=school.address,
            city=school.city,
            state=school.state,
            logo_url=storage_service.public_url(school.logo_storage_path),
            stamp_url=storage_service.public_url(school.stamp_image_url),
            principal_signature_url=storage_service.public_url(school.principal_signature_url),
            report_card_template_id=config.report_card_template_id if config else "default_v1",
        ),
        student=TranscriptStudentInfo(
            id=student.id,
            admission_number=student.admission_number,
            full_name=full_name,
            gender=student.gender,
            status=student.status,
            current_class_name=current_class_name,
        ),
        terms=terms,
        cumulative_average=cumulative_average,
    )
