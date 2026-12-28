"""Shared helpers and scoped permission checks for Assessments services."""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import (
    build_scope_filter,
    get_permission_scope,
    require_scoped_permission,
    user_has_permission,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
)
from app.modules.assessments.models import AssessmentDefinition
from app.modules.identity.models import SchoolConfiguration, User
from app.modules.subjects.models import (
    ClassSubject,
    SubjectOffering,
)

ASSESSMENT_TYPE_BY_CODE = {
    "TEST1": "CONTINUOUS_ASSESSMENT",
    "TEST2": "CONTINUOUS_ASSESSMENT",
    "ASSIGN": "CONTINUOUS_ASSESSMENT",
    "EXAM": "EXAMINATION",
}
TEACHER_OWNERSHIP_PERMISSIONS = {"scores:enter", "scores:submit"}



async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "ASSESSMENT_CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


def _build_assessment_definition(
    school_id: UUID,
    term_id: UUID,
    class_subject_id: UUID,
    code: str,
    spec: dict[str, Any],
    order: int,
) -> AssessmentDefinition:
    return AssessmentDefinition(
        school_id=school_id,
        academic_term_id=term_id,
        class_subject_id=class_subject_id,
        name=spec["name"],
        code=code,
        assessment_type=ASSESSMENT_TYPE_BY_CODE.get(code, "CONTINUOUS_ASSESSMENT"),
        max_score=Decimal(str(spec["max_score"])),
        weight_percentage=Decimal(str(spec["weight_percentage"])),
        sequence_order=order,
    )


async def seed_assessment_definitions_for_class_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject: ClassSubject,
) -> list[AssessmentDefinition]:
    """Clones the school's active assessment weight schema into concrete
    AssessmentDefinition rows for every term in the class subject's session.
    Called from subjects.services when a new ClassSubject is created.
    """
    offering_stmt = select(SubjectOffering).where(
        SubjectOffering.id == class_subject.subject_offering_id
    )
    offering = (await db.execute(offering_stmt)).scalar_one()

    terms_stmt = select(AcademicTerm).where(
        AcademicTerm.academic_session_id == offering.academic_session_id,
        AcademicTerm.deleted_at.is_(None),
    )
    terms = (await db.execute(terms_stmt)).scalars().all()

    config_stmt = select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    config = (await db.execute(config_stmt)).scalar_one_or_none()
    if not config or not terms:
        return []

    created: list[AssessmentDefinition] = []
    for term in terms:
        for order, (code, spec) in enumerate(config.assessment_weight_schema.items(), start=1):
            existing_stmt = select(AssessmentDefinition.id).where(
                AssessmentDefinition.academic_term_id == term.id,
                AssessmentDefinition.class_subject_id == class_subject.id,
                AssessmentDefinition.code == code,
            )
            if (await db.execute(existing_stmt)).scalar_one_or_none():
                continue
            definition = _build_assessment_definition(
                school_id, term.id, class_subject.id, code, spec, order
            )
            db.add(definition)
            created.append(definition)

    if created:
        await db.flush()
    return created


async def seed_assessment_definitions_for_term(
    db: AsyncSession,
    school_id: UUID,
    term: AcademicTerm,
) -> list[AssessmentDefinition]:
    """Seeds default AssessmentDefinition rows for all active ClassSubjects in a
    session when a new term is created (e.g., after applying a structure template).
    """
    config_stmt = select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    config = (await db.execute(config_stmt)).scalar_one_or_none()
    if not config:
        return []

    class_subject_ids = (
        (
            await db.execute(
                select(ClassSubject.id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .where(
                    ClassSubject.school_id == school_id,
                    SubjectOffering.academic_session_id == term.academic_session_id,
                    ClassSubject.deleted_at.is_(None),
                    SubjectOffering.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not class_subject_ids:
        return []

    existing_pairs = set(
        (
            await db.execute(
                select(
                    AssessmentDefinition.class_subject_id,
                    AssessmentDefinition.code,
                ).where(
                    AssessmentDefinition.school_id == school_id,
                    AssessmentDefinition.academic_term_id == term.id,
                    AssessmentDefinition.class_subject_id.in_(class_subject_ids),
                )
            )
        ).all()
    )

    created: list[AssessmentDefinition] = []
    for class_subject_id in class_subject_ids:
        for order, (code, spec) in enumerate(config.assessment_weight_schema.items(), start=1):
            if (class_subject_id, code) in existing_pairs:
                continue
            definition = _build_assessment_definition(
                school_id, term.id, class_subject_id, code, spec, order
            )
            db.add(definition)
            created.append(definition)

    if created:
        await db.flush()
    return created


async def _get_definition(
    db: AsyncSession, school_id: UUID, definition_id: UUID
) -> AssessmentDefinition:
    stmt = select(AssessmentDefinition).where(
        AssessmentDefinition.id == definition_id, AssessmentDefinition.school_id == school_id
    )
    definition = (await db.execute(stmt)).scalar_one_or_none()
    if not definition:
        raise ResourceNotFoundException("assessment definition", definition_id)
    return definition


async def _get_class_subject(
    db: AsyncSession, school_id: UUID, class_subject_id: UUID
) -> ClassSubject:
    stmt = select(ClassSubject).where(
        ClassSubject.id == class_subject_id,
        ClassSubject.school_id == school_id,
        ClassSubject.deleted_at.is_(None),
    )
    class_subject = (await db.execute(stmt)).scalar_one_or_none()
    if not class_subject:
        raise ResourceNotFoundException("class subject", class_subject_id)
    return class_subject


async def _get_term(db: AsyncSession, school_id: UUID, academic_term_id: UUID) -> AcademicTerm:
    stmt = select(AcademicTerm).where(
        AcademicTerm.id == academic_term_id,
        AcademicTerm.school_id == school_id,
        AcademicTerm.deleted_at.is_(None),
    )
    term = (await db.execute(stmt)).scalar_one_or_none()
    if not term:
        raise ResourceNotFoundException("academic term", academic_term_id)
    return term


async def _check_class_subject_access(
    db: AsyncSession,
    school_id: UUID,
    class_subject: ClassSubject,
    current_user: User,
    permission_code: str,
) -> None:
    """
    Deliberately does not delegate straight to require_scoped_permission: a
    TEACHER's role-default scores:enter/scores:submit is ownership-gated (only
    for subjects they are actually assigned to), not an unscoped baseline the
    way ACADEMIC_OFFICER's role defaults are. Calling require_scoped_permission
    directly would treat that role-default as unscoped and let any teacher
    touch any class subject's scores, defeating the ownership check entirely.
    """
    from app.modules.subjects.services import is_teacher_assigned_to_class_subject

    if current_user.role in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        return
    if current_user.role == "ACADEMIC_OFFICER":
        if await user_has_permission(db, current_user, permission_code):
            return
    if permission_code in TEACHER_OWNERSHIP_PERMISSIONS and current_user.role == "TEACHER":
        if await is_teacher_assigned_to_class_subject(
            db, school_id, current_user.id, class_subject.id
        ):
            return

    class_group_stmt = select(ClassGroup).where(ClassGroup.id == class_subject.class_group_id)
    class_group = (await db.execute(class_group_stmt)).scalar_one()
    allowed = await user_has_permission(
        db,
        current_user,
        permission_code,
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )
    if not allowed:
        raise InsufficientPermissionException(permission_code=permission_code)


# --------------------------------------------------------------------------
# Assessment Definitions
# --------------------------------------------------------------------------



async def _require_class_subject_scope(
    db: AsyncSession,
    current_user: User,
    class_subject: ClassSubject,
    permission_code: str = "subjects:manage",
) -> None:
    class_group_stmt = select(ClassGroup).where(ClassGroup.id == class_subject.class_group_id)
    class_group = (await db.execute(class_group_stmt)).scalar_one()
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )



async def _resolve_target_class_subjects(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    session_id: UUID,
    academic_level_ids: list[UUID],
    level_category: str | None,
    apply_to_all_levels: bool,
    subject_id: UUID | None,
) -> list[ClassSubject]:
    if not apply_to_all_levels and not level_category and not academic_level_ids:
        raise ValidationException(
            "Please select a category, one or more class levels, or all levels."
        )

    scope = await get_permission_scope(db, current_user, "subjects:manage")
    if not scope.has_any_access:
        raise InsufficientPermissionException(permission_code="subjects:manage")

    stmt = (
        select(ClassSubject)
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .where(
            ClassSubject.school_id == school_id,
            ClassSubject.deleted_at.is_(None),
            ClassGroup.deleted_at.is_(None),
            ClassGroup.academic_session_id == session_id,
            AcademicLevel.deleted_at.is_(None),
        )
    )
    if level_category:
        stmt = stmt.where(AcademicLevel.category == level_category)
    elif academic_level_ids:
        stmt = stmt.where(ClassGroup.academic_level_id.in_(academic_level_ids))
    if subject_id is not None:
        stmt = stmt.where(SubjectOffering.subject_id == subject_id)
    if not scope.unscoped:
        stmt = stmt.where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )
    return list((await db.execute(stmt)).scalars().all())


