"""Broadsheet queries, KPIs, and Excel export."""

from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.common.schemas import PageMeta
from app.modules.computation import broadsheet_export, engine
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.computation.schemas import (
    BroadsheetResponse,
    ComponentScoreResponse,
    PromotionDecision,
    StudentBroadsheetRow,
    SubjectComputationResponse,
)
from app.modules.computation.services.helpers import (
    _get_class_subject_context,
    _get_config,
    _get_existing_report_cards,
    _get_existing_subject_results,
    _load_computation_inputs,
    _load_student_categories,
    _require_computation_access,
    get_term,
)
from app.modules.identity.models import School, SchoolConfiguration, User
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import ClassSubject, Subject


async def _try_published_broadsheet(
    db: AsyncSession,
    school_id: UUID,
    term: AcademicTerm,
    config: SchoolConfiguration,
    *,
    class_groups: list[ClassGroup],
    class_group_id: UUID | None,
    class_group_name: str,
    academic_level_id: UUID | None,
    academic_level_name: str | None,
    department_name: str | None,
    page: int,
    page_size: int,
) -> BroadsheetResponse | None:
    """Fast-path for PUBLISHED terms: reads frozen TermReportCard + SubjectResult with SQL pagination."""
    cg_ids = [cg.id for cg in class_groups]
    if not cg_ids:
        return None

    published_count = (
        await db.scalar(
            select(func.count(TermReportCard.id))
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == term.id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.deleted_at.is_(None),
            )
        )
    ) or 0
    if published_count == 0:
        return None

    # Only use fast-path when all enrolled students in scope have published report cards
    enrolled_count = (
        await db.scalar(
            select(func.count(StudentEnrollment.id)).where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.deleted_at.is_(None),
            )
        )
    ) or 0
    if published_count < enrolled_count:
        return None

    pass_mark = Decimal(str((config.grading_scale_schema or {}).get("pass_mark", 50)))
    kpi_row = (
        await db.execute(
            select(
                func.avg(TermReportCard.overall_percentage),
                func.sum(
                    case((TermReportCard.overall_percentage >= pass_mark, 1), else_=0)
                ),
            )
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == term.id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.deleted_at.is_(None),
            )
        )
    ).one()

    avg_val = kpi_row[0]
    pass_cnt = int(kpi_row[1] or 0)
    class_average = (
        Decimal(str(avg_val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if avg_val is not None
        else None
    )
    pass_rate = (
        (Decimal(pass_cnt) * Decimal("100") / Decimal(published_count)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if published_count > 0
        else None
    )

    cg_name_by_id = {cg.id: cg.display_name for cg in class_groups}
    offset = (page - 1) * page_size
    card_rows = (
        await db.execute(
            select(
                TermReportCard.student_enrollment_id,
                TermReportCard.total_marks_obtained,
                TermReportCard.total_obtainable_marks,
                TermReportCard.overall_percentage,
                TermReportCard.class_position,
                TermReportCard.total_students_in_arm,
                TermReportCard.level_position,
                TermReportCard.total_students_in_level,
                TermReportCard.is_cumulative_annual,
                TermReportCard.cumulative_average_percentage,
                TermReportCard.promotion_decision,
                StudentEnrollment.class_group_id,
                Student.admission_number,
                Student.first_name,
                Student.last_name,
            )
            .join(StudentEnrollment, TermReportCard.student_enrollment_id == StudentEnrollment.id)
            .join(Student, StudentEnrollment.student_id == Student.id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == term.id,
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
            .order_by(
                TermReportCard.class_position.asc().nullslast(),
                Student.last_name.asc(),
                Student.first_name.asc(),
            )
            .offset(offset)
            .limit(page_size)
        )
    ).all()

    page_enrollment_ids = [r.student_enrollment_id for r in card_rows]
    subjects_by_enrollment: dict[UUID, list[SubjectComputationResponse]] = {}
    if page_enrollment_ids:
        sr_rows = (
            await db.execute(
                select(
                    SubjectResult.student_enrollment_id,
                    SubjectResult.class_subject_id,
                    Subject.code,
                    Subject.name,
                    SubjectResult.total_score,
                    SubjectResult.grade,
                    SubjectResult.grade_point,
                    SubjectResult.remark,
                    SubjectResult.subject_position,
                    SubjectResult.class_highest_score,
                    SubjectResult.class_lowest_score,
                    SubjectResult.class_average_score,
                )
                .join(ClassSubject, SubjectResult.class_subject_id == ClassSubject.id)
                .join(Subject, ClassSubject.subject_id == Subject.id)
                .where(
                    SubjectResult.school_id == school_id,
                    SubjectResult.academic_term_id == term.id,
                    SubjectResult.student_enrollment_id.in_(page_enrollment_ids),
                    SubjectResult.deleted_at.is_(None),
                )
                .order_by(Subject.code.asc())
            )
        ).all()
        for sr in sr_rows:
            subjects_by_enrollment.setdefault(sr.student_enrollment_id, []).append(
                SubjectComputationResponse(
                    class_subject_id=sr.class_subject_id,
                    subject_code=sr.code,
                    subject_name=sr.name,
                    total_score=sr.total_score,
                    obtainable_marks=Decimal("100.00"),
                    grade=sr.grade,
                    grade_point=sr.grade_point or Decimal("0.00"),
                    remark=sr.remark,
                    subject_position=sr.subject_position,
                    class_highest_score=sr.class_highest_score,
                    class_lowest_score=sr.class_lowest_score,
                    class_average_score=sr.class_average_score,
                    components=[],
                )
            )

    students_out: list[StudentBroadsheetRow] = []
    for r in card_rows:
        students_out.append(
            StudentBroadsheetRow(
                student_enrollment_id=r.student_enrollment_id,
                admission_number=r.admission_number,
                first_name=r.first_name,
                last_name=r.last_name,
                class_group_name=cg_name_by_id.get(r.class_group_id),
                subjects=subjects_by_enrollment.get(r.student_enrollment_id, []),
                total_obtained=r.total_marks_obtained,
                total_obtainable=r.total_obtainable_marks,
                percentage=r.overall_percentage,
                class_position=r.class_position or 1,
                total_students_in_arm=r.total_students_in_arm,
                level_position=r.level_position,
                total_students_in_level=r.total_students_in_level,
                annual_score=r.cumulative_average_percentage if r.is_cumulative_annual else None,
                promotion_decision=r.promotion_decision if r.is_cumulative_annual else None,
            )
        )

    total_pages = max(1, (published_count + page_size - 1) // page_size) if published_count > 0 else 0
    return BroadsheetResponse(
        academic_term_id=term.id,
        class_group_id=class_group_id,
        class_group_name=class_group_name,
        academic_level_id=academic_level_id,
        academic_level_name=academic_level_name,
        department_name=department_name,
        academic_term_name=term.name,
        total_students=published_count,
        class_average=class_average,
        pass_rate=pass_rate,
        students=students_out,
        meta=PageMeta(
            page=page,
            page_size=page_size,
            total=published_count,
            total_pages=total_pages,
        ),
    )


async def get_broadsheet(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    academic_term_id: UUID | None,
    current_user: User,
    *,
    page: int = 1,
    page_size: int = 50,
) -> BroadsheetResponse:
    class_group_stmt = select(ClassGroup).where(
        ClassGroup.id == class_group_id,
        ClassGroup.school_id == school_id,
        ClassGroup.deleted_at.is_(None),
    )
    class_group = (await db.execute(class_group_stmt)).scalar_one_or_none()
    if not class_group:
        raise ResourceNotFoundException("class group", class_group_id)

    if academic_term_id is None:
        term_stmt = select(AcademicTerm).where(
            AcademicTerm.school_id == school_id,
            AcademicTerm.academic_session_id == class_group.academic_session_id,
            AcademicTerm.is_current.is_(True),
            AcademicTerm.deleted_at.is_(None),
        )
    else:
        term_stmt = select(AcademicTerm).where(
            AcademicTerm.id == academic_term_id,
            AcademicTerm.school_id == school_id,
            AcademicTerm.deleted_at.is_(None),
        )
    term = (await db.execute(term_stmt)).scalar_one_or_none()
    if not term:
        raise ResourceNotFoundException("academic term", academic_term_id or class_group_id)

    await _require_computation_access(db, current_user, [class_group], allow_form_master=True)
    config = await _get_config(db, school_id)
    academic_level = (
        await db.execute(
            select(AcademicLevel).where(
                AcademicLevel.id == class_group.academic_level_id,
                AcademicLevel.school_id == school_id,
                AcademicLevel.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    department = (
        (
            await db.execute(
                select(Department).where(
                    Department.id == class_group.department_id,
                    Department.school_id == school_id,
                    Department.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if class_group.department_id
        else None
    )
    context = await _get_class_subject_context(db, school_id, term, class_group_id)
    if not context:
        raise ValidationException("There are no class subjects available for this broadsheet yet.")

    fast = await _try_published_broadsheet(
        db,
        school_id,
        term,
        config,
        class_groups=[class_group],
        class_group_id=class_group.id,
        class_group_name=class_group.display_name,
        academic_level_id=class_group.academic_level_id,
        academic_level_name=academic_level.name if academic_level else None,
        department_name=department.name if department else None,
        page=page,
        page_size=page_size,
    )
    if fast is not None:
        return fast
    (
        students_inputs,
        student_metadata,
        _,
        student_dept_cohorts,
        student_level_cohorts,
    ) = await _load_computation_inputs(db, school_id, term, context, require_approved=False)
    if not students_inputs:
        return BroadsheetResponse(
            academic_term_id=term.id,
            class_group_id=class_group.id,
            class_group_name=class_group.display_name,
            academic_level_id=class_group.academic_level_id,
            academic_level_name=academic_level.name if academic_level else None,
            department_name=department.name if department else None,
            academic_term_name=term.name,
            total_students=0,
            students=[],
            meta=PageMeta(page=page, page_size=page_size, total=0, total_pages=0),
        )

    student_categories = await _load_student_categories(db, school_id, context, student_metadata)
    calculation = engine.compute_term_results(
        students_inputs,
        config.grading_scale_schema,
        student_dept_cohorts=student_dept_cohorts,
        student_level_cohorts=student_level_cohorts,
        student_categories=student_categories,
        allow_pending=True,
    )
    scoped_enrollment_ids = [UUID(sid) for sid in calculation.students]
    subject_results = await _get_existing_subject_results(
        db, school_id, term.id, enrollment_ids=scoped_enrollment_ids
    )
    report_cards = await _get_existing_report_cards(
        db, school_id, term.id, enrollment_ids=scoped_enrollment_ids
    )
    rows: list[StudentBroadsheetRow] = []
    for student_id, result in calculation.students.items():
        student, enrollment = student_metadata[student_id]
        enrollment_uuid = UUID(student_id)
        card = report_cards.get(enrollment_uuid)
        annual_score = (
            card.cumulative_average_percentage if card and card.is_cumulative_annual else None
        )
        promotion = card.promotion_decision if card and card.is_cumulative_annual else None
        subjects = []
        for subject in result.subjects.values():
            persisted_sr = subject_results.get((enrollment_uuid, UUID(subject.class_subject_id)))
            is_sr_published = bool(persisted_sr and persisted_sr.status == "PUBLISHED")
            subjects.append(
                SubjectComputationResponse(
                    class_subject_id=UUID(subject.class_subject_id),
                    subject_code=subject.subject_code,
                    subject_name=subject.subject_name,
                    total_score=persisted_sr.total_score if is_sr_published else subject.total,
                    obtainable_marks=subject.obtainable,
                    grade=persisted_sr.grade if is_sr_published else subject.grade,
                    grade_point=(
                        (persisted_sr.grade_point or Decimal("0.00"))
                        if is_sr_published
                        else subject.grade_point
                    ),
                    remark=persisted_sr.remark if is_sr_published else subject.remark,
                    subject_position=(
                        persisted_sr.subject_position
                        if persisted_sr and persisted_sr.subject_position is not None
                        else subject.position
                    ),
                    class_highest_score=(
                        persisted_sr.class_highest_score
                        if persisted_sr
                        else subject.class_highest_score
                    ),
                    class_lowest_score=(
                        persisted_sr.class_lowest_score
                        if persisted_sr
                        else subject.class_lowest_score
                    ),
                    class_average_score=(
                        persisted_sr.class_average_score
                        if persisted_sr
                        else subject.class_average_score
                    ),
                    components=[
                        ComponentScoreResponse(
                            code=component.code,
                            score_status=component.score_status,
                            raw_score=component.raw_score,
                            scaled_score=component.scaled_score,
                        )
                        for component in subject.components
                    ],
                )
            )
        rows.append(
            StudentBroadsheetRow(
                student_enrollment_id=enrollment_uuid,
                admission_number=student.admission_number,
                first_name=student.first_name,
                last_name=student.last_name,
                class_group_name=class_group.display_name,
                subjects=subjects,
                total_obtained=(
                    card.total_marks_obtained
                    if card and card.publication_status == "PUBLISHED"
                    else result.total_obtained
                ),
                total_obtainable=(
                    card.total_obtainable_marks
                    if card and card.publication_status == "PUBLISHED"
                    else result.total_obtainable
                ),
                percentage=(
                    card.overall_percentage
                    if card and card.publication_status == "PUBLISHED"
                    else result.percentage
                ),
                class_position=(
                    card.class_position
                    if card and card.class_position is not None
                    else result.class_position
                ),
                total_students_in_arm=(
                    card.total_students_in_arm if card else result.total_students_in_class
                ),
                level_position=(
                    card.level_position
                    if card and card.level_position is not None
                    else result.level_position
                ),
                total_students_in_level=(
                    card.total_students_in_level
                    if card and card.total_students_in_level is not None
                    else result.total_students_in_level
                ),
                annual_score=annual_score,
                promotion_decision=promotion,
            )
        )
    rows.sort(key=lambda row: (row.class_position, row.last_name, row.first_name))
    total = len(rows)
    start = (page - 1) * page_size
    end = start + page_size
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 0
    class_average, pass_rate = _compute_broadsheet_kpis(rows, config)
    return BroadsheetResponse(
        academic_term_id=term.id,
        class_group_id=class_group.id,
        class_group_name=class_group.display_name,
        academic_level_id=class_group.academic_level_id,
        academic_level_name=academic_level.name if academic_level else None,
        department_name=department.name if department else None,
        academic_term_name=term.name,
        total_students=total,
        class_average=class_average,
        pass_rate=pass_rate,
        students=rows[start:end],
        meta=PageMeta(page=page, page_size=page_size, total=total, total_pages=total_pages),
    )


async def get_filtered_broadsheet(
    db: AsyncSession,
    school_id: UUID,
    *,
    academic_term_id: UUID,
    class_group_id: UUID | None,
    academic_level_id: UUID | None,
    department_id: UUID | None,
    current_user: User,
    page: int = 1,
    page_size: int = 50,
) -> BroadsheetResponse:
    if class_group_id is not None:
        return await get_broadsheet(
            db,
            school_id,
            class_group_id,
            academic_term_id,
            current_user,
            page=page,
            page_size=page_size,
        )

    term = await get_term(db, school_id, academic_term_id)
    cg_stmt = select(ClassGroup).where(
        ClassGroup.school_id == school_id,
        ClassGroup.academic_session_id == term.academic_session_id,
        ClassGroup.deleted_at.is_(None),
    )
    if academic_level_id is not None:
        cg_stmt = cg_stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if department_id is not None:
        cg_stmt = cg_stmt.where(ClassGroup.department_id == department_id)
    class_groups = list((await db.execute(cg_stmt)).scalars().all())
    if not class_groups:
        raise ResourceNotFoundException("class group", academic_level_id or department_id)

    await _require_computation_access(db, current_user, class_groups, allow_form_master=True)
    config = await _get_config(db, school_id)
    academic_level = (
        (
            await db.execute(select(AcademicLevel).where(AcademicLevel.id == academic_level_id))
        ).scalar_one_or_none()
        if academic_level_id
        else None
    )
    department = (
        (
            await db.execute(select(Department).where(Department.id == department_id))
        ).scalar_one_or_none()
        if department_id
        else None
    )
    scope_label = " ".join(
        part
        for part in [
            academic_level.name if academic_level else None,
            department.name if department else None,
            "(All arms)",
        ]
        if part
    )

    cg_by_id = {cg.id: cg for cg in class_groups}
    context = await _get_class_subject_context(
        db, school_id, term, None, class_group_ids=list(cg_by_id.keys())
    )
    if not context:
        raise ValidationException("There are no class subjects available for this broadsheet yet.")

    fast = await _try_published_broadsheet(
        db,
        school_id,
        term,
        config,
        class_groups=class_groups,
        class_group_id=None,
        class_group_name=scope_label,
        academic_level_id=academic_level_id,
        academic_level_name=academic_level.name if academic_level else None,
        department_name=department.name if department else None,
        page=page,
        page_size=page_size,
    )
    if fast is not None:
        return fast
    (
        students_inputs,
        student_metadata,
        _,
        student_dept_cohorts,
        student_level_cohorts,
    ) = await _load_computation_inputs(db, school_id, term, context, require_approved=False)
    if not students_inputs:
        return BroadsheetResponse(
            academic_term_id=term.id,
            class_group_id=None,
            class_group_name=scope_label,
            academic_level_id=academic_level_id,
            academic_level_name=academic_level.name if academic_level else None,
            department_name=department.name if department else None,
            academic_term_name=term.name,
            total_students=0,
            students=[],
            meta=PageMeta(page=page, page_size=page_size, total=0, total_pages=0),
        )

    student_categories = await _load_student_categories(db, school_id, context, student_metadata)
    calculation = engine.compute_term_results(
        students_inputs,
        config.grading_scale_schema,
        student_dept_cohorts=student_dept_cohorts,
        student_level_cohorts=student_level_cohorts,
        student_categories=student_categories,
        allow_pending=True,
    )
    scoped_enrollment_ids = [UUID(sid) for sid in calculation.students]
    subject_results = await _get_existing_subject_results(
        db, school_id, term.id, enrollment_ids=scoped_enrollment_ids
    )
    report_cards = await _get_existing_report_cards(
        db, school_id, term.id, enrollment_ids=scoped_enrollment_ids
    )
    rows: list[StudentBroadsheetRow] = []
    for student_id, result in calculation.students.items():
        student, enrollment = student_metadata[student_id]
        enrollment_uuid = UUID(student_id)
        card = report_cards.get(enrollment_uuid)
        annual_score = (
            card.cumulative_average_percentage if card and card.is_cumulative_annual else None
        )
        promotion = card.promotion_decision if card and card.is_cumulative_annual else None
        cg = cg_by_id.get(enrollment.class_group_id)
        subjects = []
        for subject in result.subjects.values():
            persisted_sr = subject_results.get((enrollment_uuid, UUID(subject.class_subject_id)))
            is_sr_published = bool(persisted_sr and persisted_sr.status == "PUBLISHED")
            subjects.append(
                SubjectComputationResponse(
                    class_subject_id=UUID(subject.class_subject_id),
                    subject_code=subject.subject_code,
                    subject_name=subject.subject_name,
                    total_score=persisted_sr.total_score if is_sr_published else subject.total,
                    obtainable_marks=subject.obtainable,
                    grade=persisted_sr.grade if is_sr_published else subject.grade,
                    grade_point=(
                        (persisted_sr.grade_point or Decimal("0.00"))
                        if is_sr_published
                        else subject.grade_point
                    ),
                    remark=persisted_sr.remark if is_sr_published else subject.remark,
                    subject_position=(
                        persisted_sr.subject_position
                        if persisted_sr and persisted_sr.subject_position is not None
                        else subject.position
                    ),
                    class_highest_score=(
                        persisted_sr.class_highest_score
                        if persisted_sr
                        else subject.class_highest_score
                    ),
                    class_lowest_score=(
                        persisted_sr.class_lowest_score
                        if persisted_sr
                        else subject.class_lowest_score
                    ),
                    class_average_score=(
                        persisted_sr.class_average_score
                        if persisted_sr
                        else subject.class_average_score
                    ),
                    components=[
                        ComponentScoreResponse(
                            code=component.code,
                            score_status=component.score_status,
                            raw_score=component.raw_score,
                            scaled_score=component.scaled_score,
                        )
                        for component in subject.components
                    ],
                )
            )
        rows.append(
            StudentBroadsheetRow(
                student_enrollment_id=enrollment_uuid,
                admission_number=student.admission_number,
                first_name=student.first_name,
                last_name=student.last_name,
                class_group_name=cg.display_name if cg else None,
                subjects=subjects,
                total_obtained=(
                    card.total_marks_obtained
                    if card and card.publication_status == "PUBLISHED"
                    else result.total_obtained
                ),
                total_obtainable=(
                    card.total_obtainable_marks
                    if card and card.publication_status == "PUBLISHED"
                    else result.total_obtainable
                ),
                percentage=(
                    card.overall_percentage
                    if card and card.publication_status == "PUBLISHED"
                    else result.percentage
                ),
                class_position=(
                    card.class_position
                    if card and card.class_position is not None
                    else result.class_position
                ),
                total_students_in_arm=(
                    card.total_students_in_arm if card else result.total_students_in_class
                ),
                level_position=(
                    card.level_position
                    if card and card.level_position is not None
                    else result.level_position
                ),
                total_students_in_level=(
                    card.total_students_in_level
                    if card and card.total_students_in_level is not None
                    else result.total_students_in_level
                ),
                annual_score=annual_score,
                promotion_decision=promotion,
            )
        )
    rows.sort(key=lambda row: (row.class_position, row.last_name, row.first_name))
    total = len(rows)
    start = (page - 1) * page_size
    end = start + page_size
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 0
    class_average, pass_rate = _compute_broadsheet_kpis(rows, config)
    return BroadsheetResponse(
        academic_term_id=term.id,
        class_group_id=None,
        class_group_name=scope_label,
        academic_level_id=academic_level_id,
        academic_level_name=academic_level.name if academic_level else None,
        department_name=department.name if department else None,
        academic_term_name=term.name,
        total_students=total,
        class_average=class_average,
        pass_rate=pass_rate,
        students=rows[start:end],
        meta=PageMeta(page=page, page_size=page_size, total=total, total_pages=total_pages),
    )


def _compute_broadsheet_kpis(
    rows: list[StudentBroadsheetRow],
    config: SchoolConfiguration,
) -> tuple[str | None, float | None]:
    if not rows:
        return None, None
    thresholds = (config.annual_results_schema or {}).get("promotion_thresholds", {})
    pass_mark = Decimal(str(thresholds.get("promoted_min_percentage", "50.00")))
    avg = (sum((row.percentage for row in rows), Decimal("0.00")) / Decimal(len(rows))).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    passing = sum(1 for row in rows if row.percentage >= pass_mark)
    pass_rate = float(
        ((Decimal(passing) / Decimal(len(rows))) * Decimal("100")).quantize(
            Decimal("0.1"), rounding=ROUND_HALF_UP
        )
    )
    return str(avg), pass_rate


def promotion_decision_values() -> list[str]:
    return [decision.value for decision in PromotionDecision]


async def export_broadsheet(
    db: AsyncSession,
    school_id: UUID,
    *,
    academic_term_id: UUID,
    class_group_id: UUID | None,
    academic_level_id: UUID | None,
    department_id: UUID | None,
    current_user: User,
) -> tuple[bytes, str]:
    broadsheet = await get_filtered_broadsheet(
        db,
        school_id,
        academic_term_id=academic_term_id,
        class_group_id=class_group_id,
        academic_level_id=academic_level_id,
        department_id=department_id,
        current_user=current_user,
        page=1,
        page_size=2000,
    )
    import asyncio

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one_or_none()
    school_name = school.name if school else "School"
    xlsx_bytes = await asyncio.to_thread(
        broadsheet_export.build_broadsheet_xlsx, school_name, broadsheet
    )
    safe_scope = broadsheet.class_group_name.replace(" ", "_").replace("/", "-")
    safe_term = broadsheet.academic_term_name.replace(" ", "_")
    return xlsx_bytes, f"BROADSHEET_{safe_scope}_{safe_term}.xlsx"
