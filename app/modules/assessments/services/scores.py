"""Score entry, score-sheet submission/approval/unlock, and mark book export."""

import zipfile
from datetime import UTC, datetime
from decimal import Decimal
from io import BytesIO
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    InsufficientPermissionException,
    ResourceNotFoundException,
    ScoresIncompleteException,
    ValidationException,
)
from app.core.permissions import (
    build_scope_filter,
    get_permission_scope,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassGroup,
)
from app.modules.assessments import mark_book
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore, ScoreSheetStatus
from app.modules.assessments.schemas import (
    BulkScoreEntryAssessmentSummary,
    BulkScoreEntryRequest,
    BulkScoreEntryResponse,
    ScoreEntryError,
    ScoreSheetRow,
    ScoreStatus,
)
from app.modules.assessments.services.helpers import (
    _check_class_subject_access,
    _commit_or_conflict,
    _get_class_subject,
    _get_definition,
    _get_term,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.computation import engine
from app.modules.identity.models import School, SchoolConfiguration, User
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
    TeacherAssignment,
)


async def get_score_sheet(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    assessment_definition_id: UUID,
    current_user: User,
) -> tuple[AssessmentDefinition, list[ScoreSheetRow]]:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    definition = await _get_definition(db, school_id, assessment_definition_id)
    if definition.class_subject_id != class_subject.id:
        raise ValidationException(
            "This assessment component does not belong to the selected class subject."
        )
    await _check_class_subject_access(db, school_id, class_subject, current_user, "scores:enter")

    roster_stmt = (
        select(Student, StudentEnrollment.id, AssessmentScore)
        .select_from(StudentSubjectRegistration)
        .join(
            StudentEnrollment,
            StudentEnrollment.id == StudentSubjectRegistration.student_enrollment_id,
        )
        .join(Student, Student.id == StudentEnrollment.student_id)
        .outerjoin(
            AssessmentScore,
            (AssessmentScore.student_enrollment_id == StudentEnrollment.id)
            & (AssessmentScore.assessment_definition_id == definition.id),
        )
        .where(
            StudentSubjectRegistration.class_subject_id == class_subject.id,
            StudentSubjectRegistration.is_active.is_(True),
            StudentEnrollment.deleted_at.is_(None),
            Student.deleted_at.is_(None),
        )
        .order_by(Student.last_name.asc(), Student.first_name.asc())
    )
    rows = (await db.execute(roster_stmt)).all()

    sheet_rows = [
        ScoreSheetRow(
            student_enrollment_id=enrollment_id,
            admission_number=student.admission_number,
            first_name=student.first_name,
            last_name=student.last_name,
            score_status=ScoreStatus(score.score_status) if score else ScoreStatus.PENDING,
            raw_score=score.raw_score if score else None,
        )
        for student, enrollment_id, score in rows
    ]
    return definition, sheet_rows


async def bulk_score_entry(
    db: AsyncSession,
    school_id: UUID,
    req: BulkScoreEntryRequest,
    current_user: User,
    audit: AuditContext,
) -> BulkScoreEntryResponse:
    class_subject = await _get_class_subject(db, school_id, req.class_subject_id)
    definition = await _get_definition(db, school_id, req.assessment_definition_id)
    term = await _get_term(db, school_id, definition.academic_term_id)
    if term.is_locked_for_scoring:
        raise ValidationException("This term is locked for scoring, so scores cannot be edited.")
    if definition.class_subject_id != class_subject.id:
        raise ValidationException(
            "This assessment component does not belong to the selected class subject."
        )
    await _check_class_subject_access(db, school_id, class_subject, current_user, "scores:enter")

    sheet_status = await _get_or_create_score_sheet_status(
        db, school_id, definition.academic_term_id, class_subject.id
    )
    if sheet_status.status != "DRAFT":
        raise ValidationException(
            "These scores are locked for review and can't be edited. Ask your academic "
            "officer to unlock them if a correction is needed."
        )

    deduped_scores: dict[UUID, Any] = {}
    for item in req.scores:
        deduped_scores[item.student_enrollment_id] = item
    unique_scores = list(deduped_scores.values())

    registered_stmt = select(StudentSubjectRegistration.student_enrollment_id).where(
        StudentSubjectRegistration.class_subject_id == class_subject.id,
        StudentSubjectRegistration.is_active.is_(True),
    )
    registered_ids = set((await db.execute(registered_stmt)).scalars().all())

    target_enrollment_ids = [
        item.student_enrollment_id
        for item in unique_scores
        if item.student_enrollment_id in registered_ids
        and not (item.raw_score is not None and item.raw_score > definition.max_score)
    ]
    existing_scores_by_enrollment: dict[UUID, AssessmentScore] = {}
    if target_enrollment_ids:
        existing_stmt = select(AssessmentScore).where(
            AssessmentScore.assessment_definition_id == definition.id,
            AssessmentScore.student_enrollment_id.in_(target_enrollment_ids),
        )
        existing_scores_by_enrollment = {
            sc.student_enrollment_id: sc for sc in (await db.execute(existing_stmt)).scalars().all()
        }

    errors: list[ScoreEntryError] = []
    updated_count = 0
    for item in unique_scores:
        if item.student_enrollment_id not in registered_ids:
            errors.append(
                ScoreEntryError(
                    student_enrollment_id=item.student_enrollment_id,
                    message="This student is not registered for this class subject.",
                )
            )
            continue
        if item.raw_score is not None and item.raw_score > definition.max_score:
            errors.append(
                ScoreEntryError(
                    student_enrollment_id=item.student_enrollment_id,
                    message=(
                        f"Score {item.raw_score} exceeds the configured maximum permitted "
                        f"score of {definition.max_score} for {definition.name}."
                    ),
                )
            )
            continue

        existing = existing_scores_by_enrollment.get(item.student_enrollment_id)
        if existing:
            existing.score_status = item.score_status.value
            existing.raw_score = item.raw_score
            existing.last_modified_by_id = current_user.id
        else:
            db.add(
                AssessmentScore(
                    school_id=school_id,
                    assessment_definition_id=definition.id,
                    student_enrollment_id=item.student_enrollment_id,
                    score_status=item.score_status.value,
                    raw_score=item.raw_score,
                    recorded_by_id=current_user.id,
                    last_modified_by_id=current_user.id,
                )
            )
        updated_count += 1

    await db.flush()
    label_stmt = (
        select(Subject.name, ClassGroup.display_name)
        .join(SubjectOffering, SubjectOffering.subject_id == Subject.id)
        .join(ClassGroup, ClassGroup.id == class_subject.class_group_id)
        .where(SubjectOffering.id == class_subject.subject_offering_id)
    )
    subject_name, class_group_name = (await db.execute(label_stmt)).one()
    record_audit_log(
        db,
        audit,
        action="SCORE_ENTRY_BULK",
        resource_type="AssessmentDefinition",
        resource_id=definition.id,
        diff_payload={"records_updated": updated_count, "errors": [e.message for e in errors]},
    )
    await _commit_or_conflict(
        db,
        message="These scores could not be saved. Please try again.",
        code="SCORE_ENTRY_CONFLICT",
    )

    return BulkScoreEntryResponse(
        records_processed=len(req.scores),
        records_updated=updated_count,
        errors=errors,
        assessment_summary=BulkScoreEntryAssessmentSummary(
            assessment_name=definition.name,
            max_score=definition.max_score,
            class_subject=f"{subject_name} - {class_group_name}",
        ),
    )


# --------------------------------------------------------------------------
# Score Sheet Lifecycle (DRAFT -> SUBMITTED -> APPROVED)
# --------------------------------------------------------------------------


async def _get_or_create_score_sheet_status(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    class_subject_id: UUID,
) -> ScoreSheetStatus:
    stmt = select(ScoreSheetStatus).where(
        ScoreSheetStatus.academic_term_id == academic_term_id,
        ScoreSheetStatus.class_subject_id == class_subject_id,
    )
    status_row = (await db.execute(stmt)).scalar_one_or_none()
    if status_row:
        return status_row

    status_row = ScoreSheetStatus(
        school_id=school_id,
        academic_term_id=academic_term_id,
        class_subject_id=class_subject_id,
    )
    db.add(status_row)
    await db.flush()
    return status_row


async def submit_score_sheet(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    class_subject_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> ScoreSheetStatus:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _get_term(db, school_id, academic_term_id)
    await _check_class_subject_access(db, school_id, class_subject, current_user, "scores:submit")

    definitions_stmt = select(AssessmentDefinition.id).where(
        AssessmentDefinition.academic_term_id == academic_term_id,
        AssessmentDefinition.class_subject_id == class_subject_id,
    )
    definition_ids = list((await db.execute(definitions_stmt)).scalars().all())

    registered_stmt = select(StudentSubjectRegistration.student_enrollment_id).where(
        StudentSubjectRegistration.class_subject_id == class_subject_id,
        StudentSubjectRegistration.is_active.is_(True),
    )
    enrollment_ids = list((await db.execute(registered_stmt)).scalars().all())

    expected = len(definition_ids) * len(enrollment_ids)
    if expected > 0:
        recorded_stmt = select(func.count()).where(
            AssessmentScore.assessment_definition_id.in_(definition_ids),
            AssessmentScore.student_enrollment_id.in_(enrollment_ids),
            AssessmentScore.score_status != "PENDING",
        )
        recorded = (await db.execute(recorded_stmt)).scalar_one()
        missing = expected - recorded
        if missing > 0:
            subject_name_stmt = (
                select(Subject.name)
                .join(SubjectOffering, SubjectOffering.subject_id == Subject.id)
                .where(SubjectOffering.id == class_subject.subject_offering_id)
            )
            subject_name = (await db.execute(subject_name_stmt)).scalar_one()
            raise ScoresIncompleteException(subject_name=subject_name, missing_count=missing)

    sheet_status = await _get_or_create_score_sheet_status(
        db, school_id, academic_term_id, class_subject_id
    )
    if sheet_status.status != "DRAFT":
        raise ValidationException("This score sheet has already been submitted.")

    sheet_status.status = "SUBMITTED"
    sheet_status.submitted_by_id = current_user.id
    sheet_status.submitted_at = datetime.now(UTC)

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCORES_SUBMITTED",
        resource_type="ScoreSheetStatus",
        resource_id=sheet_status.id,
        diff_payload={"after": {"status": "SUBMITTED"}},
    )
    await _commit_or_conflict(
        db,
        message="This score sheet could not be submitted. Please try again.",
        code="SCORE_SHEET_CONFLICT",
    )
    await db.refresh(sheet_status)
    return sheet_status


async def approve_score_sheet(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    class_subject_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> ScoreSheetStatus:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _get_term(db, school_id, academic_term_id)
    await _check_class_subject_access(db, school_id, class_subject, current_user, "scores:approve")

    sheet_status = await _get_or_create_score_sheet_status(
        db, school_id, academic_term_id, class_subject_id
    )
    if sheet_status.status != "SUBMITTED":
        raise ValidationException("This score sheet must be submitted before it can be approved.")

    sheet_status.status = "APPROVED"
    sheet_status.approved_by_id = current_user.id
    sheet_status.approved_at = datetime.now(UTC)

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCORES_APPROVED",
        resource_type="ScoreSheetStatus",
        resource_id=sheet_status.id,
        diff_payload={"after": {"status": "APPROVED"}},
    )
    await _commit_or_conflict(
        db,
        message="This score sheet could not be approved. Please try again.",
        code="SCORE_SHEET_CONFLICT",
    )
    await db.refresh(sheet_status)
    return sheet_status


async def unlock_score_sheet(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    class_subject_id: UUID,
    reason: str,
    current_user: User,
    audit: AuditContext,
) -> ScoreSheetStatus:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    term = await _get_term(db, school_id, academic_term_id)
    if term.is_locked_for_scoring:
        raise ValidationException(
            "This academic term is locked for scoring. Please unlock the term first before unlocking individual score sheets."
        )
    await _check_class_subject_access(db, school_id, class_subject, current_user, "scores:unlock")

    sheet_status = await _get_or_create_score_sheet_status(
        db, school_id, academic_term_id, class_subject_id
    )
    if sheet_status.status == "DRAFT":
        raise ValidationException("This score sheet is already open for editing.")

    previous_status = sheet_status.status
    sheet_status.status = "DRAFT"
    sheet_status.unlocked_by_id = current_user.id
    sheet_status.unlocked_at = datetime.now(UTC)
    sheet_status.unlock_reason = reason.strip()

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCORES_UNLOCKED",
        resource_type="ScoreSheetStatus",
        resource_id=sheet_status.id,
        diff_payload={
            "before": {"status": previous_status},
            "after": {"status": "DRAFT", "reason": sheet_status.unlock_reason},
        },
    )
    await _commit_or_conflict(
        db,
        message="This score sheet could not be unlocked. Please try again.",
        code="SCORE_SHEET_CONFLICT",
    )
    await db.refresh(sheet_status)
    return sheet_status


async def list_score_sheets_overview(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    current_user: User,
    *,
    class_group_id: UUID | None = None,
    subject_id: UUID | None = None,
    status_filter: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    from app.modules.subjects.models import (
        ClassSubject,
        Subject,
        SubjectOffering,
        TeacherAssignment,
    )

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

    approve_scope = await get_permission_scope(db, current_user, "scores:approve")
    enter_scope = await get_permission_scope(db, current_user, "scores:enter")

    stmt = (
        select(
            ClassSubject.id,
            ClassGroup.id,
            ClassGroup.display_name,
            Subject.id,
            Subject.name,
            Subject.code,
        )
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .where(
            ClassSubject.school_id == school_id,
            ClassSubject.deleted_at.is_(None),
            ClassGroup.academic_session_id == term.academic_session_id,
            ClassGroup.deleted_at.is_(None),
        )
    )

    if not approve_scope.has_any_access and not enter_scope.has_any_access:
        raise InsufficientPermissionException(permission_code="scores:enter")

    from sqlalchemy import or_

    access_clauses = []
    if approve_scope.has_any_access:
        if approve_scope.unscoped:
            access_clauses = []
        else:
            access_clauses.append(
                build_scope_filter(
                    approve_scope,
                    department_column=ClassGroup.department_id,
                    academic_level_column=ClassGroup.academic_level_id,
                    class_group_column=ClassGroup.id,
                )
            )
    if enter_scope.has_any_access and not (approve_scope.has_any_access and approve_scope.unscoped):
        if enter_scope.unscoped and current_user.role != "TEACHER":
            access_clauses = []
        else:
            assigned_sub = select(TeacherAssignment.class_subject_id).where(
                TeacherAssignment.school_id == school_id,
                TeacherAssignment.teacher_id == current_user.id,
                TeacherAssignment.is_active.is_(True),
                TeacherAssignment.deleted_at.is_(None),
            )
            access_clauses.append(ClassSubject.id.in_(assigned_sub))

    if access_clauses:
        stmt = stmt.where(or_(*access_clauses))

    if class_group_id is not None:
        stmt = stmt.where(ClassGroup.id == class_group_id)
    if subject_id is not None:
        stmt = stmt.where(Subject.id == subject_id)

    all_cs = (
        await db.execute(stmt.order_by(ClassGroup.display_name.asc(), Subject.name.asc()))
    ).all()
    cs_ids = [row[0] for row in all_cs]

    status_map: dict[UUID, ScoreSheetStatus] = {}
    teacher_map: dict[UUID, list[str]] = {}
    if cs_ids:
        status_rows = (
            (
                await db.execute(
                    select(ScoreSheetStatus).where(
                        ScoreSheetStatus.school_id == school_id,
                        ScoreSheetStatus.academic_term_id == term.id,
                        ScoreSheetStatus.class_subject_id.in_(cs_ids),
                        ScoreSheetStatus.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        status_map = {s.class_subject_id: s for s in status_rows}

        ta_rows = (
            await db.execute(
                select(TeacherAssignment.class_subject_id, User.first_name, User.last_name)
                .join(User, User.id == TeacherAssignment.teacher_id)
                .where(
                    TeacherAssignment.school_id == school_id,
                    TeacherAssignment.class_subject_id.in_(cs_ids),
                    TeacherAssignment.is_active.is_(True),
                    TeacherAssignment.deleted_at.is_(None),
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
        ).all()
        for cs_id, fname, lname in ta_rows:
            teacher_map.setdefault(cs_id, []).append(f"{fname} {lname}".strip())

    assembled: list[dict[str, Any]] = []
    for cs_id, cg_id, cg_name, s_id, s_name, s_code in all_cs:
        st_row = status_map.get(cs_id)
        st_val = st_row.status if st_row else "DRAFT"
        assembled.append(
            {
                "class_subject_id": cs_id,
                "academic_term_id": term.id,
                "class_group_id": cg_id,
                "class_group_name": cg_name,
                "subject_id": s_id,
                "subject_name": s_name,
                "subject_code": s_code,
                "teacher_names": teacher_map.get(cs_id, []),
                "status": st_val,
                "submitted_at": st_row.submitted_at if st_row else None,
                "approved_at": st_row.approved_at if st_row else None,
                "unlocked_at": st_row.unlocked_at if st_row else None,
                "unlock_reason": st_row.unlock_reason if st_row else None,
            }
        )

    summary = {
        "total": len(assembled),
        "draft": sum(1 for item in assembled if item["status"] == "DRAFT"),
        "submitted": sum(1 for item in assembled if item["status"] == "SUBMITTED"),
        "approved": sum(1 for item in assembled if item["status"] == "APPROVED"),
    }

    if status_filter:
        normalized = status_filter.strip().upper()
        assembled = [item for item in assembled if item["status"] == normalized]

    total = len(assembled)
    offset = (page - 1) * page_size
    paged = assembled[offset : offset + page_size]
    meta = PageMeta.build(page=page, page_size=page_size, total=total)
    return paged, meta, summary


async def export_mark_book(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    class_subject_id: UUID | None = None,
    all_arms: bool = False,
    class_group_id: UUID | None = None,
    academic_session_id: UUID | None = None,
    subject_id: UUID | None = None,
    academic_level_id: UUID | None = None,
) -> tuple[bytes, str, str]:
    XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ZIP_MIME = "application/zip"

    if (
        class_subject_id is None
        and class_group_id is None
        and (academic_session_id is None or (subject_id is None and academic_level_id is None))
    ):
        raise ValidationException(
            "Provide a class subject, a class group, or an academic session with a subject or level to export the mark book."
        )

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one_or_none()
    if not school:
        raise ResourceNotFoundException("school", school_id)

    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()
    grading_schema = config.grading_scale_schema if config else {"grades": []}

    # Expand class_subject_id + all_arms=true into (academic_session_id, academic_level_id, subject_id)
    if class_subject_id is not None and all_arms:
        anchor = (
            await db.execute(
                select(
                    ClassGroup.academic_session_id,
                    ClassGroup.academic_level_id,
                    SubjectOffering.subject_id,
                )
                .select_from(ClassSubject)
                .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .where(
                    ClassSubject.id == class_subject_id,
                    ClassSubject.school_id == school_id,
                    ClassSubject.deleted_at.is_(None),
                )
            )
        ).first()
        if not anchor:
            raise ResourceNotFoundException("class subject", class_subject_id)
        academic_session_id, academic_level_id, subject_id = anchor
        class_subject_id = None

    cs_stmt = (
        select(ClassSubject, ClassGroup, AcademicLevel, Subject, SubjectOffering)
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .where(
            ClassSubject.school_id == school_id,
            ClassSubject.deleted_at.is_(None),
            ClassGroup.deleted_at.is_(None),
        )
        .order_by(AcademicLevel.level_order, Subject.name, ClassGroup.display_name)
    )
    if class_subject_id is not None:
        cs_stmt = cs_stmt.where(ClassSubject.id == class_subject_id)
    elif class_group_id is not None:
        cs_stmt = cs_stmt.where(ClassGroup.id == class_group_id)
    else:
        cs_stmt = cs_stmt.where(ClassGroup.academic_session_id == academic_session_id)
        if subject_id is not None:
            cs_stmt = cs_stmt.where(SubjectOffering.subject_id == subject_id)
        if academic_level_id is not None:
            cs_stmt = cs_stmt.where(ClassGroup.academic_level_id == academic_level_id)

    cs_rows = (await db.execute(cs_stmt)).all()
    if not cs_rows:
        raise ResourceNotFoundException(
            "class subject",
            class_subject_id or class_group_id or subject_id or academic_level_id or school_id,
        )

    # Filter or authorize access per class subject (allowing assigned Form Master on class_group_id)
    authorized_rows = []
    for row in cs_rows:
        cs, cg, _, _, _ = row
        if current_user.role == "TEACHER" and cg.class_teacher_id == current_user.id:
            authorized_rows.append(row)
            continue
        try:
            await _check_class_subject_access(db, school_id, cs, current_user, "scores:enter")
            authorized_rows.append(row)
        except InsufficientPermissionException:
            # For multi-arm exports by a teacher, include only the arms they teach
            if (
                current_user.role == "TEACHER"
                and class_subject_id is None
                and class_group_id is None
            ):
                continue
            raise

    if not authorized_rows:
        raise InsufficientPermissionException(permission_code="scores:enter")
    cs_rows = authorized_rows

    session_id = cs_rows[0][1].academic_session_id
    session = (
        await db.execute(
            select(AcademicSession).where(
                AcademicSession.id == session_id, AcademicSession.school_id == school_id
            )
        )
    ).scalar_one()

    terms = (
        (
            await db.execute(
                select(AcademicTerm)
                .where(
                    AcademicTerm.school_id == school_id,
                    AcademicTerm.academic_session_id == session_id,
                    AcademicTerm.deleted_at.is_(None),
                )
                .order_by(AcademicTerm.term_order)
            )
        )
        .scalars()
        .all()
    )
    term_order_by_id = {term.id: term.term_order for term in terms}

    cs_ids = [cs.id for cs, _, _, _, _ in cs_rows]

    teacher_rows = (
        await db.execute(
            select(TeacherAssignment.class_subject_id, User.first_name, User.last_name)
            .join(User, User.id == TeacherAssignment.teacher_id)
            .where(
                TeacherAssignment.school_id == school_id,
                TeacherAssignment.class_subject_id.in_(cs_ids),
                TeacherAssignment.is_active.is_(True),
                TeacherAssignment.deleted_at.is_(None),
            )
        )
    ).all()
    teachers_by_cs: dict[UUID, list[str]] = {}
    for cs_id_val, fname, lname in teacher_rows:
        teachers_by_cs.setdefault(cs_id_val, []).append(f"{fname} {lname}".strip())

    defs_rows = (
        (
            await db.execute(
                select(AssessmentDefinition).where(
                    AssessmentDefinition.school_id == school_id,
                    AssessmentDefinition.class_subject_id.in_(cs_ids),
                    AssessmentDefinition.academic_term_id.in_(list(term_order_by_id.keys())),
                )
            )
        )
        .scalars()
        .all()
    )
    defs_by_id = {d.id: d for d in defs_rows}

    reg_rows = (
        await db.execute(
            select(
                StudentSubjectRegistration.class_subject_id,
                StudentEnrollment.id,
                Student.first_name,
                Student.last_name,
            )
            .join(
                StudentEnrollment,
                StudentEnrollment.id == StudentSubjectRegistration.student_enrollment_id,
            )
            .join(Student, Student.id == StudentEnrollment.student_id)
            .where(
                StudentSubjectRegistration.school_id == school_id,
                StudentSubjectRegistration.class_subject_id.in_(cs_ids),
                StudentSubjectRegistration.is_active.is_(True),
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
            .order_by(Student.last_name, Student.first_name)
        )
    ).all()

    enrollment_ids = list({row[1] for row in reg_rows})
    scores_by_key: dict[tuple[UUID, UUID], Decimal | None] = {}
    if enrollment_ids and defs_by_id:
        score_rows = (
            (
                await db.execute(
                    select(AssessmentScore).where(
                        AssessmentScore.school_id == school_id,
                        AssessmentScore.student_enrollment_id.in_(enrollment_ids),
                        AssessmentScore.assessment_definition_id.in_(list(defs_by_id.keys())),
                    )
                )
            )
            .scalars()
            .all()
        )
        for sc in score_rows:
            if sc.score_status == "SCORED" and sc.raw_score is not None:
                scores_by_key[(sc.assessment_definition_id, sc.student_enrollment_id)] = (
                    sc.raw_score
                )

    students_by_cs: dict[UUID, list[tuple[UUID, str]]] = {}
    for cs_id_val, enr_id, fname, lname in reg_rows:
        students_by_cs.setdefault(cs_id_val, []).append((enr_id, f"{lname} {fname}".strip()))

    defs_by_cs: dict[UUID, list[AssessmentDefinition]] = {}
    for defn in defs_rows:
        defs_by_cs.setdefault(defn.class_subject_id, []).append(defn)

    safe_session = session.name.replace("/", "-")

    def _build_sheet(row_tuple: tuple[Any, ...], sheet_title: str) -> mark_book.MarkBookSheetData:
        cs, cg, level, subject, _ = row_tuple
        resolved_scale = engine.resolve_grading_scale(grading_schema, level.category)
        grades_list = (
            list(resolved_scale.get("grades", [])) if isinstance(resolved_scale, dict) else []
        )
        teacher_name = ", ".join(teachers_by_cs.get(cs.id, [])) or "UNASSIGNED"
        cs_defs = defs_by_cs.get(cs.id, [])

        student_rows: list[mark_book.MarkBookStudentRow] = []
        for enr_id, full_name in students_by_cs.get(cs.id, []):
            score_map: dict[tuple[int, str], Decimal | None] = {}
            for defn in cs_defs:
                t_order = term_order_by_id.get(defn.academic_term_id)
                if t_order in (1, 2, 3):
                    raw = scores_by_key.get((defn.id, enr_id))
                    if raw is not None:
                        score_map[(t_order, defn.code.upper())] = raw
            student_rows.append(mark_book.MarkBookStudentRow(full_name=full_name, scores=score_map))

        return mark_book.MarkBookSheetData(
            sheet_title=sheet_title,
            school_name=school.name,
            session_name=session.name,
            subject_name=subject.name,
            class_name=cg.display_name,
            teacher_name=teacher_name,
            grading_grades=grades_list,
            students=student_rows,
        )

    # Case 1: Level-wide export without subject_id -> ZIP of multi-arm .xlsx per subject
    if class_subject_id is None and class_group_id is None and subject_id is None:
        by_subject: dict[UUID, list[tuple[Any, ...]]] = {}
        for row in cs_rows:
            by_subject.setdefault(row[3].id, []).append(row)

        zip_buf = BytesIO()
        with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for subj_rows in by_subject.values():
                subj_code = subj_rows[0][3].code.replace(" ", "_")
                subj_sheets = [_build_sheet(r, r[1].display_name) for r in subj_rows]
                zf.writestr(
                    f"MARK_BOOK_{subj_code}_{safe_session}.xlsx",
                    mark_book.build_mark_book_xlsx(subj_sheets),
                )
        level_code = cs_rows[0][2].code.replace(" ", "_")
        return zip_buf.getvalue(), f"MARK_BOOKS_{level_code}_{safe_session}.zip", ZIP_MIME

    # Case 2: Class arm export (class_group_id) -> 1 workbook with 1 tab per subject
    if class_group_id is not None:
        sheets = [_build_sheet(r, f"{r[3].code} - {r[3].name}") for r in cs_rows]
        safe_cg = cs_rows[0][1].display_name.replace(" ", "_")
        return (
            mark_book.build_mark_book_xlsx(sheets),
            f"MARK_BOOK_{safe_cg}_{safe_session}.xlsx",
            XLSX_MIME,
        )

    # Case 3: Single class_subject_id or multi-arm subject workbook
    sheets = [_build_sheet(r, r[1].display_name) for r in cs_rows]
    safe_subject = cs_rows[0][3].code.replace(" ", "_")
    return (
        mark_book.build_mark_book_xlsx(sheets),
        f"MARK_BOOK_{safe_subject}_{safe_session}.xlsx",
        XLSX_MIME,
    )
