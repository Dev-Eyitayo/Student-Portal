"""Shared computation input loaders and snapshot helpers."""

from decimal import Decimal
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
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
    AcademicTerm,
    ClassGroup,
)
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore, ScoreSheetStatus
from app.modules.computation import engine
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.identity.models import SchoolConfiguration, User
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
)

TERM_KEYS = {1: "first_term", 2: "second_term", 3: "third_term"}



async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "COMPUTATION_CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


async def get_term(db: AsyncSession, school_id: UUID, term_id: UUID) -> AcademicTerm:
    stmt = select(AcademicTerm).where(
        AcademicTerm.id == term_id,
        AcademicTerm.school_id == school_id,
        AcademicTerm.deleted_at.is_(None),
    )
    term = (await db.execute(stmt)).scalar_one_or_none()
    if not term:
        raise ResourceNotFoundException("academic term", term_id)
    return term


async def _get_config(db: AsyncSession, school_id: UUID) -> SchoolConfiguration:
    stmt = select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    config = (await db.execute(stmt)).scalar_one_or_none()
    if not config:
        raise ResourceNotFoundException("school configuration", school_id)
    return config


def build_snapshot(config: SchoolConfiguration) -> dict[str, object]:
    return {
        "engine_version": "m5_v2",
        "grading_scale_schema": config.grading_scale_schema,
        "assessment_weight_schema": config.assessment_weight_schema,
        "academic_term_definitions": config.academic_term_definitions,
        "annual_results_schema": config.annual_results_schema,
        "report_card_template_id": config.report_card_template_id,
        "show_department_position_on_report_card": config.show_department_position_on_report_card,
        "show_level_position_on_report_card": config.show_level_position_on_report_card,
        "show_subject_position_on_report_card": config.show_subject_position_on_report_card,
    }


async def _get_class_subject_context(
    db: AsyncSession,
    school_id: UUID,
    term: AcademicTerm,
    class_group_id: UUID | None,
    *,
    class_group_ids: list[UUID] | None = None,
) -> list[tuple[ClassSubject, ClassGroup, Subject]]:
    stmt: Select[tuple[ClassSubject, ClassGroup, Subject]] = (
        select(ClassSubject, ClassGroup, Subject)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .where(
            ClassSubject.school_id == school_id,
            ClassSubject.deleted_at.is_(None),
            SubjectOffering.academic_session_id == term.academic_session_id,
        )
    )
    if class_group_id is not None:
        stmt = stmt.where(ClassSubject.class_group_id == class_group_id)
    elif class_group_ids is not None:
        if not class_group_ids:
            return []
        stmt = stmt.where(ClassSubject.class_group_id.in_(class_group_ids))
    stmt = stmt.where(
        ClassGroup.deleted_at.is_(None),
        SubjectOffering.deleted_at.is_(None),
    )
    return list((await db.execute(stmt)).all())


async def _require_computation_access(
    db: AsyncSession,
    current_user: User,
    class_groups: list[ClassGroup],
    *,
    allow_form_master: bool = False,
) -> None:
    if await user_has_permission(db, current_user, "scores:approve"):
        return
    for class_group in class_groups:
        if allow_form_master and current_user.id == class_group.class_teacher_id:
            continue
        allowed = await user_has_permission(
            db,
            current_user,
            "scores:approve",
            department_id=class_group.department_id,
            academic_level_id=class_group.academic_level_id,
            class_group_id=class_group.id,
        )
        if not allowed:
            raise InsufficientPermissionException(permission_code="scores:approve")


async def _load_computation_inputs(
    db: AsyncSession,
    school_id: UUID,
    term: AcademicTerm,
    context: list[tuple[ClassSubject, ClassGroup, Subject]],
    *,
    require_approved: bool = True,
) -> tuple[
    dict[str, list[engine.SubjectInput]],
    dict[str, tuple[Student, StudentEnrollment]],
    dict[str, tuple[str, str, str]],
    dict[str, str],
    dict[str, str],
]:
    class_subject_ids = [class_subject.id for class_subject, _, _ in context]
    if not class_subject_ids:
        return {}, {}, {}, {}, {}

    if require_approved:
        status_stmt = select(ScoreSheetStatus).where(
            ScoreSheetStatus.school_id == school_id,
            ScoreSheetStatus.academic_term_id == term.id,
            ScoreSheetStatus.class_subject_id.in_(class_subject_ids),
        )
        statuses = {
            status.class_subject_id: status.status
            for status in (await db.execute(status_stmt)).scalars().all()
        }
        not_approved = [
            class_subject_id
            for class_subject_id in class_subject_ids
            if statuses.get(class_subject_id) != "APPROVED"
        ]
        if not_approved:
            raise ValidationException(
                f"Results cannot be calculated yet because {len(not_approved)} score sheet(s) "
                "are not approved. Please approve the outstanding score sheets first."
            )

    definitions_stmt = select(AssessmentDefinition).where(
        AssessmentDefinition.school_id == school_id,
        AssessmentDefinition.academic_term_id == term.id,
        AssessmentDefinition.class_subject_id.in_(class_subject_ids),
    )
    definitions = (await db.execute(definitions_stmt)).scalars().all()
    definitions_by_class_subject: dict[UUID, list[AssessmentDefinition]] = {}
    for definition in definitions:
        definitions_by_class_subject.setdefault(definition.class_subject_id, []).append(definition)

    registrations_stmt = select(
        StudentSubjectRegistration.class_subject_id,
        StudentSubjectRegistration.student_enrollment_id,
    ).where(
        StudentSubjectRegistration.school_id == school_id,
        StudentSubjectRegistration.class_subject_id.in_(class_subject_ids),
        StudentSubjectRegistration.is_active.is_(True),
    )
    registrations = (await db.execute(registrations_stmt)).all()
    enrollment_ids = {registration.student_enrollment_id for registration in registrations}
    if not enrollment_ids:
        return {}, {}, {}, {}, {}

    enrollment_stmt = select(StudentEnrollment).where(
        StudentEnrollment.school_id == school_id,
        StudentEnrollment.id.in_(enrollment_ids),
        StudentEnrollment.deleted_at.is_(None),
    )
    enrollments = {
        enrollment.id: enrollment
        for enrollment in (await db.execute(enrollment_stmt)).scalars().all()
    }
    student_stmt = select(Student).where(
        Student.school_id == school_id,
        Student.id.in_({enrollment.student_id for enrollment in enrollments.values()}),
        Student.deleted_at.is_(None),
    )
    students = {student.id: student for student in (await db.execute(student_stmt)).scalars().all()}

    scores_stmt = select(
        AssessmentScore.assessment_definition_id,
        AssessmentScore.student_enrollment_id,
        AssessmentScore.score_status,
        AssessmentScore.raw_score,
    ).where(
        AssessmentScore.school_id == school_id,
        AssessmentScore.student_enrollment_id.in_(list(enrollments)),
        AssessmentScore.assessment_definition_id.in_([definition.id for definition in definitions]),
    )
    scores = {
        (score.assessment_definition_id, score.student_enrollment_id): score
        for score in (await db.execute(scores_stmt)).all()
    }

    subject_metadata = {
        str(class_subject.id): (class_group.display_name, subject.code, subject.name)
        for class_subject, class_group, subject in context
    }
    student_metadata = {
        str(enrollment.id): (students[enrollment.student_id], enrollment)
        for enrollment in enrollments.values()
        if enrollment.student_id in students
    }

    subject_by_class_subject_id = {
        class_subject.id: subject for class_subject, _, subject in context
    }
    class_group_by_cs_id = {
        class_subject.id: class_group for class_subject, class_group, _ in context
    }
    students_inputs: dict[str, list[engine.SubjectInput]] = {}
    student_dept_cohorts: dict[str, str] = {}
    student_level_cohorts: dict[str, str] = {}
    for registration in registrations:
        class_subject_id = registration.class_subject_id
        enrollment_id = registration.student_enrollment_id
        if (
            class_subject_id not in definitions_by_class_subject
            or str(enrollment_id) not in student_metadata
        ):
            continue
        subject = subject_by_class_subject_id[class_subject_id]
        cg = class_group_by_cs_id[class_subject_id]
        student_dept_cohorts[str(enrollment_id)] = (
            f"{cg.academic_level_id}:{cg.department_id or 'GENERAL'}"
        )
        student_level_cohorts[str(enrollment_id)] = str(cg.academic_level_id)
        components: list[engine.AssessmentInput] = []
        for definition in sorted(
            definitions_by_class_subject[class_subject_id], key=lambda item: item.sequence_order
        ):
            score = scores.get((definition.id, enrollment_id))
            components.append(
                engine.AssessmentInput(
                    code=definition.code,
                    max_score=definition.max_score,
                    weight_percentage=definition.weight_percentage,
                    score_status=score.score_status if score else "PENDING",
                    raw_score=score.raw_score if score else None,
                )
            )
        students_inputs.setdefault(str(enrollment_id), []).append(
            engine.SubjectInput(
                class_subject_id=str(class_subject_id),
                subject_code=subject.code,
                subject_name=subject.name,
                assessments=tuple(components),
                subject_rank_key=f"{cg.academic_level_id}:{subject.id}",
            )
        )

    return (
        students_inputs,
        student_metadata,
        subject_metadata,
        student_dept_cohorts,
        student_level_cohorts,
    )


async def _get_existing_subject_results(
    db: AsyncSession,
    school_id: UUID,
    term_id: UUID,
    *,
    enrollment_ids: list[UUID] | None = None,
) -> dict[tuple[UUID, UUID], SubjectResult]:
    stmt = select(SubjectResult).where(
        SubjectResult.school_id == school_id, SubjectResult.academic_term_id == term_id
    )
    if enrollment_ids is not None:
        if not enrollment_ids:
            return {}
        stmt = stmt.where(SubjectResult.student_enrollment_id.in_(enrollment_ids))
    return {
        (result.student_enrollment_id, result.class_subject_id): result
        for result in (await db.execute(stmt)).scalars().all()
    }


async def _get_existing_report_cards(
    db: AsyncSession,
    school_id: UUID,
    term_id: UUID,
    *,
    enrollment_ids: list[UUID] | None = None,
) -> dict[UUID, TermReportCard]:
    stmt = select(TermReportCard).where(
        TermReportCard.school_id == school_id, TermReportCard.academic_term_id == term_id
    )
    if enrollment_ids is not None:
        if not enrollment_ids:
            return {}
        stmt = stmt.where(TermReportCard.student_enrollment_id.in_(enrollment_ids))
    return {card.student_enrollment_id: card for card in (await db.execute(stmt)).scalars().all()}


async def _load_student_categories(
    db: AsyncSession,
    school_id: UUID,
    context: list[tuple[ClassSubject, ClassGroup, Subject]],
    student_metadata: dict[str, tuple[Student, StudentEnrollment]],
) -> dict[str, str]:
    level_by_cg_id = {
        class_group.id: class_group.academic_level_id for _, class_group, _ in context
    }
    level_ids = set(level_by_cg_id.values())
    if not level_ids:
        return {}
    levels_stmt = select(AcademicLevel.id, AcademicLevel.category).where(
        AcademicLevel.school_id == school_id,
        AcademicLevel.id.in_(level_ids),
    )
    category_by_level_id = {row.id: row.category for row in (await db.execute(levels_stmt)).all()}
    return {
        student_id: category_by_level_id[level_by_cg_id[enrollment.class_group_id]]
        for student_id, (_, enrollment) in student_metadata.items()
        if enrollment.class_group_id in level_by_cg_id
        and level_by_cg_id[enrollment.class_group_id] in category_by_level_id
    }


async def _apply_annual_data(
    db: AsyncSession,
    school_id: UUID,
    term: AcademicTerm,
    calculation: engine.TermComputation,
    subject_results: dict[tuple[UUID, UUID], SubjectResult],
    report_cards: dict[UUID, TermReportCard],
    config: SchoolConfiguration,
    *,
    student_dept_cohorts: dict[str, str],
    student_level_cohorts: dict[str, str],
    student_categories: dict[str, str] | None = None,
) -> None:
    if TERM_KEYS.get(term.term_order) != "third_term":
        return

    prior_terms_stmt = select(AcademicTerm).where(
        AcademicTerm.school_id == school_id,
        AcademicTerm.academic_session_id == term.academic_session_id,
        AcademicTerm.term_order.in_([1, 2]),
        AcademicTerm.deleted_at.is_(None),
    )
    prior_terms = {
        prior.term_order: prior.id for prior in (await db.execute(prior_terms_stmt)).scalars().all()
    }
    if set(prior_terms) != {1, 2}:
        raise ValidationException(
            "Annual results need the first and second term calculations before the third term "
            "can be calculated. Please calculate the earlier terms first."
        )

    prior_results_stmt = select(SubjectResult).where(
        SubjectResult.school_id == school_id,
        SubjectResult.academic_term_id.in_(list(prior_terms.values())),
    )
    prior_results: dict[tuple[UUID, UUID, int], Decimal] = {}
    for result in (await db.execute(prior_results_stmt)).scalars().all():
        term_order = next(
            order for order, term_id in prior_terms.items() if term_id == result.academic_term_id
        )
        prior_results[(result.student_enrollment_id, result.class_subject_id, term_order)] = (
            result.total_score
        )

    for student_id, student_result in calculation.students.items():
        enrollment_id = UUID(student_id)
        for class_subject_id, subject in student_result.subjects.items():
            scores = {
                "first_term": prior_results.get((enrollment_id, UUID(class_subject_id), 1)),
                "second_term": prior_results.get((enrollment_id, UUID(class_subject_id), 2)),
                "third_term": subject.total,
            }
            if any(value is None for value in scores.values()):
                raise ValidationException(
                    "Annual results cannot be calculated because some earlier term scores are "
                    "missing. Please calculate all three terms first."
                )
            annual_score = engine.weighted_average(
                {key: value for key, value in scores.items() if value is not None},
                config.annual_results_schema,
            )
            result = subject_results.get((enrollment_id, UUID(class_subject_id)))
            if result:
                result.first_term_score = scores["first_term"]
                result.second_term_score = scores["second_term"]
                result.third_term_score = scores["third_term"]
                result.cumulative_annual_score = annual_score
                result.cumulative_annual_grade = engine.grade_for_score(
                    annual_score,
                    engine.resolve_grading_scale(
                        config.grading_scale_schema,
                        student_categories.get(student_id) if student_categories else None,
                    ),
                )[0]

    prior_overall = await _prior_overall_percentages(db, school_id, prior_terms, calculation)
    missing_prior = [
        student_id
        for student_id, values in prior_overall.items()
        if "first_term" not in values or "second_term" not in values
    ]
    if missing_prior:
        raise ValidationException(
            "Annual results cannot be calculated because some students are missing their "
            "first or second term report cards. Please calculate the earlier terms first."
        )
    annual_percentages: dict[str, Decimal] = {}
    for student_id, values in prior_overall.items():
        annual_percentages[student_id] = engine.weighted_average(
            {
                "first_term": values["first_term"],
                "second_term": values["second_term"],
                "third_term": calculation.students[student_id].percentage,
            },
            config.annual_results_schema,
        )
    dept_buckets: dict[str, dict[str, Decimal]] = {}
    level_buckets: dict[str, dict[str, Decimal]] = {}
    for student_id, pct in annual_percentages.items():
        dept_buckets.setdefault(student_dept_cohorts.get(student_id, "ALL"), {})[student_id] = pct
        level_buckets.setdefault(student_level_cohorts.get(student_id, "ALL"), {})[student_id] = pct

    positions: dict[str, int] = {}
    for bucket in dept_buckets.values():
        positions.update(engine.competition_ranks(bucket))

    level_positions: dict[str, int] = {}
    for bucket in level_buckets.values():
        level_positions.update(engine.competition_ranks(bucket))

    for student_id, percentage in annual_percentages.items():
        card = report_cards.get(UUID(student_id))
        if not card:
            continue
        card.is_cumulative_annual = True
        card.cumulative_total_obtainable = calculation.students[student_id].total_obtainable
        card.cumulative_total_obtained = calculation.students[student_id].total_obtained
        card.cumulative_average_percentage = percentage
        card.cumulative_class_position = positions[student_id]
        card.cumulative_level_position = level_positions[student_id]
        card.promotion_decision = engine.promotion_decision(
            percentage,
            engine.resolve_annual_results_schema(
                config.annual_results_schema,
                student_categories.get(student_id) if student_categories else None,
            ),
        )


async def _prior_overall_percentages(
    db: AsyncSession,
    school_id: UUID,
    prior_terms: dict[int, UUID],
    calculation: engine.TermComputation,
) -> dict[str, dict[str, Decimal]]:
    stmt = select(TermReportCard).where(
        TermReportCard.school_id == school_id,
        TermReportCard.academic_term_id.in_(list(prior_terms.values())),
    )
    result: dict[str, dict[str, Decimal]] = {student_id: {} for student_id in calculation.students}
    for card in (await db.execute(stmt)).scalars().all():
        key = str(card.student_enrollment_id)
        if key in result:
            term_order = next(
                order for order, term_id in prior_terms.items() if term_id == card.academic_term_id
            )
            result[key][TERM_KEYS[term_order]] = card.overall_percentage
    return result


