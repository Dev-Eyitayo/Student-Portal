"""Shared helpers and status rules for Students services."""

from datetime import date
from uuid import UUID

from sqlalchemy import Select, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import build_scope_filter, get_permission_scope, require_scoped_permission
from app.modules.academic_structure.models import (
    AcademicSession,
    ClassGroup,
)
from app.modules.identity.models import Permission, User, UserPermissionGrant
from app.modules.students.models import (
    Guardian,
    Student,
    StudentEnrollment,
    StudentGuardian,
)

ALLOWED_STUDENT_STATUSES = {
    "ADMITTED",
    "ACTIVE",
    "SUSPENDED",
    "WITHDRAWN",
    "TRANSFERRED",
    "GRADUATED",
}
ARCHIVED_STUDENT_STATUSES = {"WITHDRAWN", "TRANSFERRED"}
STUDENT_STATUS_TRANSITIONS = {
    "ADMITTED": {"ACTIVE", "WITHDRAWN"},
    "ACTIVE": {"SUSPENDED", "WITHDRAWN", "TRANSFERRED", "GRADUATED"},
    "SUSPENDED": {"ACTIVE", "WITHDRAWN", "TRANSFERRED"},
    "WITHDRAWN": set(),
    "TRANSFERRED": set(),
    "GRADUATED": set(),
}
ALLOWED_ENROLLMENT_STATUSES = {
    "ENROLLED",
    "PROMOTED",
    "REPEATING",
    "TRANSFERRED",
    "WITHDRAWN",
}
ENROLLMENT_STATUS_TRANSITIONS = {
    "ENROLLED": {"PROMOTED", "REPEATING", "TRANSFERRED", "WITHDRAWN"},
    "PROMOTED": set(),
    "REPEATING": set(),
    "TRANSFERRED": set(),
    "WITHDRAWN": set(),
}



async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "STUDENT_CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


def _normalize_gender(value: str) -> str:
    normalized = value.strip().upper()
    if normalized in {"M", "MALE"}:
        return "M"
    if normalized in {"F", "FEMALE"}:
        return "F"
    raise ValidationException("Please enter a valid gender: M for male or F for female.")


def _normalize_admission_number(value: str) -> str:
    normalized = value.strip().upper()
    if not normalized:
        raise ValidationException("Please enter the student's admission number.")
    return normalized


def _validate_student_dates(
    date_of_birth: date,
    enrollment_date: date,
) -> None:
    if date_of_birth >= enrollment_date:
        raise ValidationException(
            "The student's date of birth must be before their enrollment date."
        )
    if date_of_birth > date.today():
        raise ValidationException(
            "The student's date of birth cannot be in the future. Please check the date and try again."
        )


async def _ensure_admission_available(
    db: AsyncSession,
    school_id: UUID,
    admission_number: str,
    *,
    exclude_id: UUID | None = None,
) -> None:
    stmt = select(Student.id).where(
        Student.school_id == school_id,
        Student.admission_number == admission_number,
    )
    if exclude_id is not None:
        stmt = stmt.where(Student.id != exclude_id)
    if (await db.execute(stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                f"The admission number '{admission_number}' is already in use in your school. "
                "Please check the number or open the existing student record."
            ),
            code="ADMISSION_NUMBER_TAKEN",
        )


def _student_query(
    school_id: UUID,
    *,
    include_archived: bool,
    status: str | None,
    q: str | None,
    gender: str | None = None,
    academic_level_id: UUID | None = None,
    class_group_id: UUID | None = None,
    allowed_class_group_ids: set[UUID] | None = None,
) -> Select[tuple[Student]]:
    stmt = select(Student).where(Student.school_id == school_id)
    if not include_archived:
        stmt = stmt.where(Student.deleted_at.is_(None))
    if status:
        stmt = stmt.where(Student.status == status)
    if gender:
        stmt = stmt.where(Student.gender == _normalize_gender(gender))
    if allowed_class_group_ids is not None:
        if not allowed_class_group_ids:
            return stmt.where(false())
        if class_group_id is not None and class_group_id not in allowed_class_group_ids:
            return stmt.where(false())
    if (
        academic_level_id is not None
        or class_group_id is not None
        or allowed_class_group_ids is not None
    ):
        enroll_sub = (
            select(StudentEnrollment.student_id)
            .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.deleted_at.is_(None),
                StudentEnrollment.enrollment_status == "ENROLLED",
            )
        )
        if allowed_class_group_ids is not None:
            enroll_sub = enroll_sub.where(
                StudentEnrollment.class_group_id.in_(allowed_class_group_ids)
            )
        if class_group_id is not None:
            enroll_sub = enroll_sub.where(StudentEnrollment.class_group_id == class_group_id)
        if academic_level_id is not None:
            enroll_sub = enroll_sub.where(ClassGroup.academic_level_id == academic_level_id)
        stmt = stmt.where(Student.id.in_(enroll_sub))
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Student.admission_number.ilike(pattern),
                Student.first_name.ilike(pattern),
                Student.middle_name.ilike(pattern),
                Student.last_name.ilike(pattern),
            )
        )
    return stmt.order_by(Student.last_name.asc(), Student.first_name.asc())


async def _get_student(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
) -> Student:
    stmt = select(Student).where(
        Student.id == student_id,
        Student.school_id == school_id,
    )
    student = (await db.execute(stmt)).scalar_one_or_none()
    if not student:
        raise ResourceNotFoundException("student", student_id)
    return student


def _enrollment_query(school_id: UUID) -> Select[tuple[StudentEnrollment]]:
    return (
        select(StudentEnrollment)
        .options(
            selectinload(StudentEnrollment.class_group).selectinload(ClassGroup.academic_level),
            selectinload(StudentEnrollment.class_group).selectinload(ClassGroup.department),
            selectinload(StudentEnrollment.academic_session),
            selectinload(StudentEnrollment.student),
        )
        .where(StudentEnrollment.school_id == school_id)
    )


async def _get_enrollment(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
) -> StudentEnrollment:
    stmt = _enrollment_query(school_id).where(StudentEnrollment.id == enrollment_id)
    enrollment = (await db.execute(stmt)).scalar_one_or_none()
    if not enrollment:
        raise ResourceNotFoundException("student enrollment", enrollment_id)
    return enrollment


async def _get_active_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
) -> ClassGroup:
    stmt = (
        select(ClassGroup)
        .options(
            selectinload(ClassGroup.academic_session),
            selectinload(ClassGroup.academic_level),
            selectinload(ClassGroup.department),
        )
        .where(
            ClassGroup.id == class_group_id,
            ClassGroup.school_id == school_id,
            ClassGroup.deleted_at.is_(None),
        )
    )
    class_group = (await db.execute(stmt)).scalar_one_or_none()
    if not class_group:
        raise ResourceNotFoundException("class group", class_group_id)
    if class_group.academic_session.deleted_at is not None:
        raise ValidationException(
            "This class group belongs to a retired academic session, so students cannot be "
            "enrolled into it."
        )
    return class_group


async def _enrollment_exists(
    db: AsyncSession,
    student_id: UUID,
    academic_session_id: UUID,
) -> bool:
    stmt = select(StudentEnrollment.id).where(
        StudentEnrollment.student_id == student_id,
        StudentEnrollment.academic_session_id == academic_session_id,
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def _attach_current_class(db: AsyncSession, school_id: UUID, items: list[Student]) -> None:
    if not items:
        return
    student_ids = [s.id for s in items]
    enroll_rows = (
        await db.execute(
            select(
                StudentEnrollment.student_id,
                ClassGroup.id,
                ClassGroup.display_name,
                AcademicSession.is_current,
            )
            .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
            .join(AcademicSession, AcademicSession.id == StudentEnrollment.academic_session_id)
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.student_id.in_(student_ids),
                StudentEnrollment.enrollment_status == "ENROLLED",
                StudentEnrollment.deleted_at.is_(None),
            )
            .order_by(
                AcademicSession.is_current.desc(),
                StudentEnrollment.created_at.desc(),
            )
        )
    ).all()
    class_map: dict[UUID, tuple[UUID, str]] = {}
    for sid, cg_id, cg_name, _ in enroll_rows:
        if sid not in class_map:
            class_map[sid] = (cg_id, cg_name)
    for s in items:
        match = class_map.get(s.id)
        s.current_class_group_id = match[0] if match else None
        s.current_class_name = match[1] if match else None


async def _resolve_allowed_class_group_ids(
    db: AsyncSession,
    school_id: UUID,
    current_user: User | None,
) -> set[UUID] | None:
    """Return allowed ClassGroup IDs when user is scoped, or None for school-wide access."""
    if current_user is None:
        return None
    scope = await get_permission_scope(db, current_user, "students:register")

    assigned_cg_ids: set[UUID] = set(
        (
            await db.execute(
                select(ClassGroup.id).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.class_teacher_id == current_user.id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    if not scope.unscoped:
        scope_cond = build_scope_filter(
            scope,
            department_column=ClassGroup.department_id,
            academic_level_column=ClassGroup.academic_level_id,
            class_group_column=ClassGroup.id,
        )
        scoped_cg_ids = set(
            (
                await db.execute(
                    select(ClassGroup.id).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.deleted_at.is_(None),
                        scope_cond,
                    )
                )
            )
            .scalars()
            .all()
        )
        return scoped_cg_ids | assigned_cg_ids

    if current_user.role == "TEACHER" and assigned_cg_ids:
        has_explicit_school_wide = (
            await db.execute(
                select(UserPermissionGrant.id)
                .join(Permission, Permission.id == UserPermissionGrant.permission_id)
                .where(
                    UserPermissionGrant.user_id == current_user.id,
                    UserPermissionGrant.school_id == school_id,
                    UserPermissionGrant.deleted_at.is_(None),
                    UserPermissionGrant.scope_type == "SCHOOL_WIDE",
                    Permission.code == "students:register",
                )
            )
        ).scalar_one_or_none()
        if not has_explicit_school_wide:
            return assigned_cg_ids

    return None



async def _resolve_or_create_guardian(
    db: AsyncSession,
    school_id: UUID,
    *,
    guardian_id: UUID | None = None,
    full_name: str | None = None,
    email: str | None = None,
    phone: str | None = None,
    address: str | None = None,
) -> Guardian:
    if guardian_id is not None:
        guardian = (
            await db.execute(
                select(Guardian).where(
                    Guardian.id == guardian_id,
                    Guardian.school_id == school_id,
                    Guardian.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if guardian is None:
            raise ResourceNotFoundException("parent or guardian", guardian_id)
        return guardian

    clean_phone = (phone or "").strip()
    clean_email = (email or "").strip().lower()
    clean_name = (full_name or "").strip()

    existing: Guardian | None = None
    if clean_phone:
        existing = (
            await db.execute(
                select(Guardian).where(
                    Guardian.school_id == school_id,
                    Guardian.phone == clean_phone,
                    Guardian.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    if existing is None and clean_email:
        existing = (
            await db.execute(
                select(Guardian)
                .where(
                    Guardian.school_id == school_id,
                    func.lower(Guardian.email) == clean_email,
                    Guardian.deleted_at.is_(None),
                )
                .order_by(Guardian.created_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()

    if existing is not None:
        return existing

    guardian = Guardian(
        school_id=school_id,
        full_name=clean_name,
        email=clean_email,
        phone=clean_phone,
        address=address.strip() if address else None,
    )
    db.add(guardian)
    await db.flush()
    return guardian


async def _attach_primary_guardian_ids(
    db: AsyncSession,
    school_id: UUID,
    students: list[Student],
) -> None:
    if not students:
        return
    student_ids = [s.id for s in students]
    rows = (
        await db.execute(
            select(StudentGuardian.student_id, StudentGuardian.guardian_id).where(
                StudentGuardian.school_id == school_id,
                StudentGuardian.student_id.in_(student_ids),
                StudentGuardian.is_primary.is_(True),
                StudentGuardian.deleted_at.is_(None),
            )
        )
    ).all()
    by_student = {sid: gid for sid, gid in rows}
    for s in students:
        s.primary_guardian_id = by_student.get(s.id)



async def _require_enrollment_scope(
    db: AsyncSession,
    current_user: User,
    enrollment: StudentEnrollment,
    permission_code: str,
) -> None:
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=enrollment.class_group.department_id,
        academic_level_id=enrollment.class_group.academic_level_id,
        class_group_id=enrollment.class_group_id,
    )


