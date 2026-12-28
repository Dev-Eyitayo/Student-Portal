"""Shared helpers and validation for Academic Structure services."""

from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassArm,
    ClassGroup,
    Department,
)
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment

CLASS_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}

async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


async def _unset_current_sessions(
    db: AsyncSession,
    school_id: UUID,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = (
        update(AcademicSession)
        .where(
            AcademicSession.school_id == school_id,
            AcademicSession.deleted_at.is_(None),
            AcademicSession.is_current.is_(True),
        )
        .values(is_current=False, updated_at=datetime.now(UTC))
    )
    if exclude_id is not None:
        stmt = stmt.where(AcademicSession.id != exclude_id)
    await db.execute(stmt)


async def _unset_current_terms(
    db: AsyncSession,
    school_id: UUID,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = (
        update(AcademicTerm)
        .where(
            AcademicTerm.school_id == school_id,
            AcademicTerm.deleted_at.is_(None),
            AcademicTerm.is_current.is_(True),
        )
        .values(is_current=False, updated_at=datetime.now(UTC))
    )
    if exclude_id is not None:
        stmt = stmt.where(AcademicTerm.id != exclude_id)
    await db.execute(stmt)


async def _ensure_session_name_available(
    db: AsyncSession,
    school_id: UUID,
    name: str,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(AcademicSession.id).where(
        AcademicSession.school_id == school_id,
        AcademicSession.deleted_at.is_(None),
        AcademicSession.name == name,
    )
    if exclude_id is not None:
        stmt = stmt.where(AcademicSession.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "An academic session with this name already exists. Please choose a different "
                "name or edit the existing session."
            ),
            code="SESSION_NAME_TAKEN",
        )


async def _ensure_term_fields_available(
    db: AsyncSession,
    session_id: UUID,
    *,
    name: str | None = None,
    term_order: int | None = None,
    exclude_id: UUID | None = None,
) -> None:
    if name is not None:
        stmt = select(AcademicTerm.id).where(
            AcademicTerm.academic_session_id == session_id,
            AcademicTerm.deleted_at.is_(None),
            AcademicTerm.name == name,
        )
        if exclude_id is not None:
            stmt = stmt.where(AcademicTerm.id != exclude_id)
        if (await db.execute(stmt)).scalar_one_or_none():
            raise ConflictException(
                message=(
                    "A term with this name already exists in this session. Please choose a "
                    "different name or edit the existing term."
                ),
                code="TERM_NAME_TAKEN",
            )

    if term_order is not None:
        stmt = select(AcademicTerm.id).where(
            AcademicTerm.academic_session_id == session_id,
            AcademicTerm.deleted_at.is_(None),
            AcademicTerm.term_order == term_order,
        )
        if exclude_id is not None:
            stmt = stmt.where(AcademicTerm.id != exclude_id)
        if (await db.execute(stmt)).scalar_one_or_none():
            raise ConflictException(
                message=(
                    "Another term already uses this term position in this session. Please "
                    "choose a different position or edit the existing term."
                ),
                code="TERM_ORDER_TAKEN",
            )


async def _ensure_level_fields_available(
    db: AsyncSession,
    school_id: UUID,
    *,
    code: str | None = None,
    level_order: int | None = None,
    exclude_id: UUID | None = None,
) -> None:
    if code is not None:
        stmt = select(AcademicLevel.id).where(
            AcademicLevel.school_id == school_id,
            AcademicLevel.deleted_at.is_(None),
            AcademicLevel.code == code,
        )
        if exclude_id is not None:
            stmt = stmt.where(AcademicLevel.id != exclude_id)
        if (await db.execute(stmt)).scalar_one_or_none():
            raise ConflictException(
                message=(
                    "A class level with this code already exists. Please choose a different "
                    "code or edit the existing level."
                ),
                code="LEVEL_CODE_TAKEN",
            )

    if level_order is not None:
        stmt = select(AcademicLevel.id).where(
            AcademicLevel.school_id == school_id,
            AcademicLevel.deleted_at.is_(None),
            AcademicLevel.level_order == level_order,
        )
        if exclude_id is not None:
            stmt = stmt.where(AcademicLevel.id != exclude_id)
        if (await db.execute(stmt)).scalar_one_or_none():
            raise ConflictException(
                message=(
                    "Another class level already uses this position. Please choose a different "
                    "position or edit the existing level."
                ),
                code="LEVEL_ORDER_TAKEN",
            )


async def _ensure_department_code_available(
    db: AsyncSession,
    school_id: UUID,
    code: str,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(Department.id).where(
        Department.school_id == school_id,
        Department.deleted_at.is_(None),
        Department.code == code,
    )
    if exclude_id is not None:
        stmt = stmt.where(Department.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "A department with this code already exists. Please choose a different code "
                "or edit the existing department."
            ),
            code="DEPARTMENT_CODE_TAKEN",
        )


async def _ensure_arm_name_available(
    db: AsyncSession,
    school_id: UUID,
    name: str,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(ClassArm.id).where(
        ClassArm.school_id == school_id,
        ClassArm.deleted_at.is_(None),
        ClassArm.name == name,
    )
    if exclude_id is not None:
        stmt = stmt.where(ClassArm.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "A class arm with this name already exists. Please choose a different name "
                "or edit the existing arm."
            ),
            code="ARM_NAME_TAKEN",
        )


async def _get_session(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    *,
    include_retired: bool = False,
) -> AcademicSession:
    stmt = select(AcademicSession).where(
        AcademicSession.id == session_id,
        AcademicSession.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(AcademicSession.deleted_at.is_(None))
    session = (await db.execute(stmt)).scalar_one_or_none()
    if not session:
        raise ResourceNotFoundException("academic session", session_id)
    return session


async def _get_term(
    db: AsyncSession,
    school_id: UUID,
    term_id: UUID,
    *,
    include_retired: bool = False,
) -> AcademicTerm:
    stmt = select(AcademicTerm).where(
        AcademicTerm.id == term_id,
        AcademicTerm.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(AcademicTerm.deleted_at.is_(None))
    term = (await db.execute(stmt)).scalar_one_or_none()
    if not term:
        raise ResourceNotFoundException("academic term", term_id)
    return term


async def _get_level(
    db: AsyncSession,
    school_id: UUID,
    level_id: UUID,
    *,
    include_retired: bool = False,
) -> AcademicLevel:
    stmt = select(AcademicLevel).where(
        AcademicLevel.id == level_id,
        AcademicLevel.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(AcademicLevel.deleted_at.is_(None))
    level = (await db.execute(stmt)).scalar_one_or_none()
    if not level:
        raise ResourceNotFoundException("academic level", level_id)
    return level


async def _get_department(
    db: AsyncSession,
    school_id: UUID,
    department_id: UUID,
    *,
    include_retired: bool = False,
) -> Department:
    stmt = select(Department).where(
        Department.id == department_id,
        Department.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(Department.deleted_at.is_(None))
    department = (await db.execute(stmt)).scalar_one_or_none()
    if not department:
        raise ResourceNotFoundException("department", department_id)
    return department


async def _get_arm(
    db: AsyncSession,
    school_id: UUID,
    arm_id: UUID,
    *,
    include_retired: bool = False,
) -> ClassArm:
    stmt = select(ClassArm).where(
        ClassArm.id == arm_id,
        ClassArm.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(ClassArm.deleted_at.is_(None))
    arm = (await db.execute(stmt)).scalar_one_or_none()
    if not arm:
        raise ResourceNotFoundException("class arm", arm_id)
    return arm


async def _get_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    *,
    include_retired: bool = False,
) -> ClassGroup:
    stmt = select(ClassGroup).where(
        ClassGroup.id == class_group_id,
        ClassGroup.school_id == school_id,
    )
    if not include_retired:
        stmt = stmt.where(ClassGroup.deleted_at.is_(None))
    class_group = (await db.execute(stmt)).scalar_one_or_none()
    if not class_group:
        raise ResourceNotFoundException("class group", class_group_id)
    return class_group


async def _validate_class_teacher(
    db: AsyncSession,
    school_id: UUID,
    teacher_id: UUID,
    *,
    session_id: UUID | None = None,
    exclude_class_group_id: UUID | None = None,
) -> User:
    stmt = select(User).where(
        User.id == teacher_id,
        User.school_id == school_id,
        User.is_active.is_(True),
    )
    teacher = (await db.execute(stmt)).scalar_one_or_none()
    if not teacher:
        raise ValidationException(
            "We couldn't find an active staff member with this ID in your school. Please choose "
            "a different class teacher."
        )
    if teacher.role not in CLASS_TEACHER_ROLES:
        raise ValidationException(
            "This staff member cannot be assigned as a class teacher. Please choose a teacher, "
            "academic officer, or school administrator."
        )
    if session_id is not None:
        conflict_stmt = select(ClassGroup.display_name).where(
            ClassGroup.school_id == school_id,
            ClassGroup.academic_session_id == session_id,
            ClassGroup.class_teacher_id == teacher_id,
            ClassGroup.deleted_at.is_(None),
        )
        if exclude_class_group_id is not None:
            conflict_stmt = conflict_stmt.where(ClassGroup.id != exclude_class_group_id)
        existing_arm_name = (await db.execute(conflict_stmt.limit(1))).scalar_one_or_none()
        if existing_arm_name is not None:
            teacher_name = f"{teacher.first_name} {teacher.last_name}".strip()
            raise ConflictException(
                message=(
                    f"{teacher_name} is already assigned as the class teacher for "
                    f"{existing_arm_name} in this academic session. A teacher can only be "
                    "assigned to one class arm per session."
                ),
                code="CLASS_TEACHER_SESSION_CONFLICT",
            )
    return teacher


def _validate_term_dates(
    session: AcademicSession,
    start_date: date,
    end_date: date,
) -> None:
    if end_date <= start_date:
        raise ValidationException("The term end date must be after its start date.")
    if start_date < session.start_date or end_date > session.end_date:
        raise ValidationException(
            "The term dates must fall within the academic session dates. Please adjust the "
            "term dates and try again."
        )


async def _validate_session_term_coverage(
    db: AsyncSession,
    session: AcademicSession,
    start_date: date,
    end_date: date,
) -> None:
    if end_date <= start_date:
        raise ValidationException("The session end date must be after its start date.")
    stmt = select(AcademicTerm).where(
        AcademicTerm.academic_session_id == session.id,
        AcademicTerm.deleted_at.is_(None),
    )
    terms = list((await db.execute(stmt)).scalars().all())
    for term in terms:
        if term.start_date < start_date or term.end_date > end_date:
            raise ValidationException(
                "The new session dates must still cover all of its term dates. Please adjust "
                "the term dates first, then update the session."
            )


def _build_class_group_name(
    level: AcademicLevel,
    department: Department | None,
    arm: ClassArm,
) -> str:
    if department is not None:
        return f"{level.code} {department.name} {arm.name}"
    return f"{level.code} {arm.name}"


async def _ensure_class_group_available(
    db: AsyncSession,
    school_id: UUID,
    *,
    session_id: UUID,
    level_id: UUID,
    department_id: UUID | None,
    arm_id: UUID,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(ClassGroup.id).where(
        ClassGroup.school_id == school_id,
        ClassGroup.deleted_at.is_(None),
        ClassGroup.academic_session_id == session_id,
        ClassGroup.academic_level_id == level_id,
        ClassGroup.class_arm_id == arm_id,
    )
    if department_id is None:
        stmt = stmt.where(ClassGroup.department_id.is_(None))
    else:
        stmt = stmt.where(ClassGroup.department_id == department_id)
    if exclude_id is not None:
        stmt = stmt.where(ClassGroup.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "This class group already exists for the selected session, level, department, "
                "and arm. Please edit the existing class group instead."
            ),
            code="CLASS_GROUP_TAKEN",
        )


async def _class_group_enrollment_count(
    db: AsyncSession,
    class_group_id: UUID,
) -> int:
    stmt = select(func.count()).where(
        StudentEnrollment.class_group_id == class_group_id,
        StudentEnrollment.deleted_at.is_(None),
        StudentEnrollment.enrollment_status == "ENROLLED",
    )
    return (await db.execute(stmt)).scalar_one()


