"""Term result calculation orchestration."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    ValidationException,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.computation import engine
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.computation.schemas import (
    CalculateTermRequest,
    CalculateTermResponse,
)
from app.modules.computation.services.helpers import (
    _apply_annual_data,
    _commit_or_conflict,
    _get_class_subject_context,
    _get_config,
    _get_existing_report_cards,
    _get_existing_subject_results,
    _load_computation_inputs,
    _load_student_categories,
    _require_computation_access,
    build_snapshot,
    get_term,
)
from app.modules.distribution.models import StudentTermBehavioralRating
from app.modules.identity.models import User


async def calculate_term(
    db: AsyncSession,
    school_id: UUID,
    req: CalculateTermRequest,
    current_user: User,
    audit: AuditContext,
) -> CalculateTermResponse:
    term = await get_term(db, school_id, req.academic_term_id)
    if term.is_locked_for_scoring:
        raise ConflictException(
            "This term is already locked for scoring. Ask your school administrator to unlock it "
            "before recalculating results."
        )
    config = await _get_config(db, school_id)
    context = await _get_class_subject_context(db, school_id, term, req.class_group_id)
    if not context:
        raise ValidationException(
            "There are no class subjects available to calculate for this term."
        )
    class_groups = {class_group.id: class_group for _, class_group, _ in context}
    await _require_computation_access(
        db,
        current_user,
        list(class_groups.values()),
        allow_form_master=req.class_group_id is not None,
    )
    (
        students_inputs,
        student_metadata,
        _,
        student_dept_cohorts,
        student_level_cohorts,
    ) = await _load_computation_inputs(db, school_id, term, context)
    if not students_inputs:
        raise ValidationException(
            "There are no registered students available to calculate for this term."
        )
    pending_subjects = sorted(
        {
            subj.subject_name
            for subjs in students_inputs.values()
            for subj in subjs
            if any(a.score_status == "PENDING" for a in subj.assessments)
        }
    )
    if pending_subjects:
        preview = ", ".join(pending_subjects[:3])
        extra = f" and {len(pending_subjects) - 3} more" if len(pending_subjects) > 3 else ""
        raise ValidationException(
            "Results cannot be computed yet because some students still have pending scores in "
            f"{preview}{extra}. Please enter their scores (or mark them as absent or exempt) "
            "before computing."
        )
    student_categories = await _load_student_categories(db, school_id, context, student_metadata)
    calculation = engine.compute_term_results(
        students_inputs,
        config.grading_scale_schema,
        student_dept_cohorts=student_dept_cohorts,
        student_level_cohorts=student_level_cohorts,
        student_categories=student_categories,
    )
    snapshot = build_snapshot(config)
    subject_results = await _get_existing_subject_results(db, school_id, term.id)
    report_cards = await _get_existing_report_cards(db, school_id, term.id)
    behavioral_ratings = {
        b.student_enrollment_id: b
        for b in (
            await db.execute(
                select(StudentTermBehavioralRating).where(
                    StudentTermBehavioralRating.school_id == school_id,
                    StudentTermBehavioralRating.academic_term_id == term.id,
                    StudentTermBehavioralRating.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    }
    subject_results_upserted = 0

    for student_id, student_result in calculation.students.items():
        enrollment_id = UUID(student_id)
        for class_subject_id, subject in student_result.subjects.items():
            key = (enrollment_id, UUID(class_subject_id))
            result = subject_results.get(key)
            if result and result.status == "PUBLISHED":
                raise ConflictException(
                    "This term's results are already published and cannot be recalculated."
                )
            if not result:
                result = SubjectResult(
                    school_id=school_id,
                    academic_term_id=term.id,
                    class_subject_id=UUID(class_subject_id),
                    student_enrollment_id=enrollment_id,
                )
                db.add(result)
                subject_results[key] = result
            result.total_score = subject.total
            result.grade = subject.grade
            result.grade_point = subject.grade_point
            result.remark = subject.remark
            result.subject_position = subject.position or None
            result.class_highest_score = subject.class_highest_score
            result.class_lowest_score = subject.class_lowest_score
            result.class_average_score = subject.class_average_score
            result.status = "DRAFT"
            result.frozen_config_snapshot = snapshot
            subject_results_upserted += 1

        card = report_cards.get(enrollment_id)
        if card and card.publication_status == "PUBLISHED":
            raise ConflictException(
                "This term's report cards are already published and cannot be recalculated."
            )
        if not card:
            card = TermReportCard(
                school_id=school_id,
                academic_term_id=term.id,
                student_enrollment_id=enrollment_id,
            )
            db.add(card)
            report_cards[enrollment_id] = card
        card.total_obtainable_marks = student_result.total_obtainable
        card.total_marks_obtained = student_result.total_obtained
        card.overall_percentage = student_result.percentage
        card.class_position = student_result.class_position
        card.total_students_in_arm = student_result.total_students_in_class
        card.level_position = student_result.level_position
        card.total_students_in_level = student_result.total_students_in_level
        card.publication_status = "DRAFT"
        card.frozen_config_snapshot = snapshot
        beh = behavioral_ratings.get(enrollment_id)
        if beh is not None:
            if not card.teacher_comment and beh.teacher_comment:
                card.teacher_comment = beh.teacher_comment
            if not card.principal_comment and beh.principal_comment:
                card.principal_comment = beh.principal_comment

    await _apply_annual_data(
        db,
        school_id,
        term,
        calculation,
        subject_results,
        report_cards,
        config,
        student_dept_cohorts=student_dept_cohorts,
        student_level_cohorts=student_level_cohorts,
        student_categories=student_categories,
    )
    record_audit_log(
        db,
        audit,
        action="TERM_CALCULATED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={
            "after": {
                "students_calculated": len(calculation.students),
                "subject_results_upserted": subject_results_upserted,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This term's results could not be calculated. Please try again.",
        code="TERM_CALCULATION_CONFLICT",
    )
    return CalculateTermResponse(
        academic_term_id=term.id,
        class_group_id=req.class_group_id,
        students_calculated=len(calculation.students),
        subject_results_upserted=subject_results_upserted,
    )


