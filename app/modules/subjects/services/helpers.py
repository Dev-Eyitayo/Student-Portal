"""Shared helpers and scoped lookup utilities for Subjects services."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import require_scoped_permission
from app.modules.academic_structure.models import (
    ClassGroup,
)
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment
from app.modules.subjects.models import (
    CanonicalSubject,
    ClassSubject,
    Subject,
    SubjectOffering,
)

ASSIGNABLE_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}
AUTO_REGISTER_TRADE_SUBJECT = "TRADE_ELECTIVE"
AUTO_REGISTER_FREE_ELECTIVE = "FREE_ELECTIVE"

async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "SUBJECT_CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


async def _ensure_subject_code_available(
    db: AsyncSession,
    school_id: UUID,
    code: str,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(Subject.id).where(
        Subject.school_id == school_id,
        Subject.deleted_at.is_(None),
        Subject.code == code,
    )
    if exclude_id is not None:
        stmt = stmt.where(Subject.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "A subject with this code already exists. Please choose a different code or "
                "edit the existing subject."
            ),
            code="SUBJECT_CODE_TAKEN",
        )


async def _get_subject(
    db: AsyncSession,
    school_id: UUID,
    subject_id: UUID,
    *,
    include_retired: bool = False,
) -> Subject:
    stmt = (
        select(Subject)
        .options(selectinload(Subject.canonical_subject))
        .where(Subject.id == subject_id, Subject.school_id == school_id)
    )
    if not include_retired:
        stmt = stmt.where(Subject.deleted_at.is_(None))
    subject = (await db.execute(stmt)).scalar_one_or_none()
    if not subject:
        raise ResourceNotFoundException("subject", subject_id)
    return subject


async def _get_offering(
    db: AsyncSession,
    school_id: UUID,
    offering_id: UUID,
    *,
    include_retired: bool = False,
) -> SubjectOffering:
    stmt = select(SubjectOffering).where(
        SubjectOffering.id == offering_id, SubjectOffering.school_id == school_id
    )
    if not include_retired:
        stmt = stmt.where(SubjectOffering.deleted_at.is_(None))
    offering = (await db.execute(stmt)).scalar_one_or_none()
    if not offering:
        raise ResourceNotFoundException("subject offering", offering_id)
    return offering


async def _get_class_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    *,
    include_retired: bool = False,
) -> ClassSubject:
    stmt = select(ClassSubject).where(
        ClassSubject.id == class_subject_id, ClassSubject.school_id == school_id
    )
    if not include_retired:
        stmt = stmt.where(ClassSubject.deleted_at.is_(None))
    class_subject = (await db.execute(stmt)).scalar_one_or_none()
    if not class_subject:
        raise ResourceNotFoundException("class subject", class_subject_id)
    return class_subject


async def _get_active_class_group(
    db: AsyncSession, school_id: UUID, class_group_id: UUID
) -> ClassGroup:
    stmt = select(ClassGroup).where(
        ClassGroup.id == class_group_id,
        ClassGroup.school_id == school_id,
        ClassGroup.deleted_at.is_(None),
    )
    class_group = (await db.execute(stmt)).scalar_one_or_none()
    if not class_group:
        raise ResourceNotFoundException("class group", class_group_id)
    return class_group


async def _resolve_class_group_scope(db: AsyncSession, class_group_id: UUID) -> ClassGroup:
    stmt = select(ClassGroup).where(ClassGroup.id == class_group_id)
    return (await db.execute(stmt)).scalar_one()


async def _require_class_subject_scope(
    db: AsyncSession,
    current_user: User,
    class_subject: ClassSubject,
    permission_code: str,
) -> None:
    class_group = await _resolve_class_group_scope(db, class_subject.class_group_id)
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )


async def _require_enrollment_scope(
    db: AsyncSession,
    current_user: User,
    enrollment: StudentEnrollment,
    permission_code: str,
) -> None:
    class_group = await _resolve_class_group_scope(db, enrollment.class_group_id)
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )


async def _validate_teacher(db: AsyncSession, school_id: UUID, teacher_id: UUID) -> User:
    stmt = select(User).where(
        User.id == teacher_id,
        User.school_id == school_id,
        User.is_active.is_(True),
    )
    teacher = (await db.execute(stmt)).scalar_one_or_none()
    if not teacher:
        raise ValidationException(
            "We couldn't find an active staff member with this ID in your school. Please choose "
            "a different teacher."
        )
    if teacher.role not in ASSIGNABLE_TEACHER_ROLES:
        raise ValidationException(
            "This staff member cannot be assigned to teach a subject. Please choose a teacher, "
            "academic officer, or school administrator."
        )
    return teacher


# --------------------------------------------------------------------------
# Subjects
# --------------------------------------------------------------------------



async def _ensure_canonical_subject_exists(db: AsyncSession, canonical_subject_id: UUID) -> None:
    exists = (
        await db.execute(
            select(CanonicalSubject.id).where(
                CanonicalSubject.id == canonical_subject_id,
                CanonicalSubject.is_active.is_(True),
                CanonicalSubject.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not exists:
        raise ResourceNotFoundException("canonical subject", canonical_subject_id)


