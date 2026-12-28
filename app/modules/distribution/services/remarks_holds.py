"""Report card remarks, fee-hold toggles, listing, and result notifications."""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import user_has_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.computation.models import TermReportCard
from app.modules.distribution.models import ResultAccessToken, StudentTermBehavioralRating
from app.modules.distribution.schemas import (
    BulkReportCardHoldRequest,
    BulkReportCardHoldResponse,
    BulkReportCardRemarksRequest,
    BulkReportCardRemarksResponse,
    NotifyTermResultsRequest,
    NotifyTermResultsResponse,
    ReportCardListItem,
    ReportCardListResponse,
    ReportCardListSummary,
    ReportCardRemarksResponse,
    ReportCardRemarksUpdateRequest,
)
from app.modules.distribution.services.verification import _hash_token
from app.modules.distribution.tasks import send_term_result_notifications
from app.modules.identity.models import School, SchoolConfiguration, User
from app.modules.students.models import Student, StudentEnrollment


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
        stmt = stmt.where(func.upper(func.coalesce(TermReportCard.promotion_decision, "")) == dec)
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
                func.concat(Student.first_name, " ", Student.last_name).ilike(pattern, escape="\\"),
                Student.admission_number.ilike(pattern, escape="\\"),
                ClassGroup.display_name.ilike(pattern, escape="\\"),
                func.coalesce(TermReportCard.withheld_reason, "").ilike(pattern, escape="\\"),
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
                if cg.class_teacher_id == current_user.id or await user_has_permission(
                    db,
                    current_user,
                    "reports:publish",
                    department_id=cg.department_id,
                    academic_level_id=cg.academic_level_id,
                    class_group_id=cg.id,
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
            (await db.execute(select(ClassGroup).where(ClassGroup.id.in_(cg_ids)))).scalars().all()
        ):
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


