from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import Select, false, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import build_scope_filter, get_permission_scope, require_scoped_permission
from app.modules.academic_structure.models import (
    AcademicSession,
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.models import generate_uuid7
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import Permission, User, UserPermissionGrant
from app.modules.students.bulk_import import ParsedStudentRow
from app.modules.students.models import (
    Guardian,
    Student,
    StudentEnrollment,
    StudentGuardian,
    StudentMedicalProfile,
)
from app.modules.students.schemas import (
    EnrollmentCreateRequest,
    EnrollmentSubjectItem,
    EnrollmentSubjectsResponse,
    EnrollmentUpdateRequest,
    GuardianResponse,
    GuardianUpdateRequest,
    GuardianWardItem,
    StudentCreateRequest,
    StudentMedicalProfileResponse,
    StudentMedicalProfileUpsertRequest,
    StudentStatusUpdateRequest,
    StudentUpdateRequest,
)
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
)
from app.modules.subjects.services import auto_register_compulsory_subjects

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


async def list_students(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    q: str | None,
    status: str | None,
    include_archived: bool,
    gender: str | None = None,
    academic_level_id: UUID | None = None,
    class_group_id: UUID | None = None,
    current_user: User | None = None,
) -> tuple[list[Student], PageMeta]:
    normalized_status = status.strip().upper() if status else None
    allowed_cg_ids = await _resolve_allowed_class_group_ids(db, school_id, current_user)
    stmt = _student_query(
        school_id,
        include_archived=include_archived,
        status=normalized_status,
        q=q,
        gender=gender,
        academic_level_id=academic_level_id,
        class_group_id=class_group_id,
        allowed_class_group_ids=allowed_cg_ids,
    )
    items, meta = await paginate(db, stmt, page=page, page_size=page_size)
    await _attach_current_class(db, school_id, items)
    return items, meta


async def get_students_summary(
    db: AsyncSession,
    school_id: UUID,
    *,
    current_user: User | None = None,
    class_group_id: UUID | None = None,
) -> dict[str, int]:
    from sqlalchemy import case

    allowed_cg_ids = await _resolve_allowed_class_group_ids(db, school_id, current_user)
    target_cg_ids: set[UUID] | None = allowed_cg_ids
    if class_group_id is not None:
        if allowed_cg_ids is not None and class_group_id not in allowed_cg_ids:
            return {
                "total": 0,
                "enrolled_current_session": 0,
                "unenrolled": 0,
                "withdrawn_or_graduated": 0,
            }
        target_cg_ids = {class_group_id}

    if target_cg_ids is not None:
        if not target_cg_ids:
            return {
                "total": 0,
                "enrolled_current_session": 0,
                "unenrolled": 0,
                "withdrawn_or_graduated": 0,
            }
        enrolled_current = int(
            (
                await db.execute(
                    select(func.count(func.distinct(StudentEnrollment.student_id)))
                    .join(Student, Student.id == StudentEnrollment.student_id)
                    .where(
                        StudentEnrollment.school_id == school_id,
                        StudentEnrollment.class_group_id.in_(target_cg_ids),
                        StudentEnrollment.enrollment_status == "ENROLLED",
                        StudentEnrollment.deleted_at.is_(None),
                        Student.deleted_at.is_(None),
                        Student.status.in_(("ACTIVE", "ADMITTED")),
                    )
                )
            ).scalar_one()
            or 0
        )
        withdrawn_or_graduated = int(
            (
                await db.execute(
                    select(func.count(func.distinct(StudentEnrollment.student_id)))
                    .join(Student, Student.id == StudentEnrollment.student_id)
                    .where(
                        StudentEnrollment.school_id == school_id,
                        StudentEnrollment.class_group_id.in_(target_cg_ids),
                        StudentEnrollment.deleted_at.is_(None),
                        Student.deleted_at.is_(None),
                        Student.status.in_(("WITHDRAWN", "GRADUATED", "TRANSFERRED")),
                    )
                )
            ).scalar_one()
            or 0
        )
        return {
            "total": enrolled_current + withdrawn_or_graduated,
            "enrolled_current_session": enrolled_current,
            "unenrolled": 0,
            "withdrawn_or_graduated": withdrawn_or_graduated,
        }

    summary_row = (
        await db.execute(
            select(
                func.count(Student.id),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                Student.status.in_(("WITHDRAWN", "GRADUATED", "TRANSFERRED")),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (Student.status.in_(("ACTIVE", "ADMITTED")), 1),
                            else_=0,
                        )
                    ),
                    0,
                ),
            ).where(
                Student.school_id == school_id,
                Student.deleted_at.is_(None),
            )
        )
    ).one()

    total = int(summary_row[0] or 0)
    withdrawn_or_graduated = int(summary_row[1] or 0)
    active_or_admitted = int(summary_row[2] or 0)

    current_session_id = (
        await db.execute(
            select(AcademicSession.id).where(
                AcademicSession.school_id == school_id,
                AcademicSession.is_current.is_(True),
                AcademicSession.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    enrolled_current = 0
    if current_session_id is not None:
        enrolled_current = int(
            (
                await db.execute(
                    select(func.count(func.distinct(StudentEnrollment.student_id)))
                    .join(Student, Student.id == StudentEnrollment.student_id)
                    .where(
                        StudentEnrollment.school_id == school_id,
                        StudentEnrollment.academic_session_id == current_session_id,
                        StudentEnrollment.enrollment_status == "ENROLLED",
                        StudentEnrollment.deleted_at.is_(None),
                        Student.deleted_at.is_(None),
                        Student.status.in_(("ACTIVE", "ADMITTED")),
                    )
                )
            ).scalar_one()
            or 0
        )

    unenrolled = max(0, active_or_admitted - enrolled_current)
    return {
        "total": total,
        "enrolled_current_session": enrolled_current,
        "unenrolled": unenrolled,
        "withdrawn_or_graduated": withdrawn_or_graduated,
    }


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


async def create_student(
    db: AsyncSession,
    school_id: UUID,
    req: StudentCreateRequest,
    audit: AuditContext,
) -> Student:
    admission_number = _normalize_admission_number(req.admission_number)
    gender = _normalize_gender(req.gender)
    _validate_student_dates(req.date_of_birth, req.enrollment_date)
    await _ensure_admission_available(db, school_id, admission_number)

    guardian = await _resolve_or_create_guardian(
        db,
        school_id,
        guardian_id=req.guardian_id,
        full_name=req.guardian_name,
        email=str(req.guardian_email) if req.guardian_email else None,
        phone=req.guardian_phone,
        address=req.home_address,
    )

    class_group: ClassGroup | None = None
    if req.class_group_id is not None:
        class_group = await _get_active_class_group(db, school_id, req.class_group_id)

    student = Student(
        school_id=school_id,
        admission_number=admission_number,
        first_name=req.first_name.strip(),
        middle_name=req.middle_name.strip() if req.middle_name else None,
        last_name=req.last_name.strip(),
        date_of_birth=req.date_of_birth,
        gender=gender,
        guardian_name=guardian.full_name,
        guardian_email=guardian.email,
        guardian_phone=guardian.phone,
        home_address=req.home_address.strip() if req.home_address else guardian.address,
        enrollment_date=req.enrollment_date,
        status="ACTIVE" if class_group is not None else "ADMITTED",
    )
    db.add(student)
    await db.flush()
    db.add(
        StudentGuardian(
            school_id=school_id,
            student_id=student.id,
            guardian_id=guardian.id,
            relationship_type=req.guardian_relationship.value,
            is_primary=True,
        )
    )
    if class_group is not None:
        enrollment = StudentEnrollment(
            school_id=school_id,
            student_id=student.id,
            academic_session_id=class_group.academic_session_id,
            class_group_id=class_group.id,
            enrollment_status="ENROLLED",
        )
        db.add(enrollment)
        await db.flush()
        await auto_register_compulsory_subjects(db, school_id, enrollment, class_group, audit)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="STUDENT_CREATED",
        resource_type="Student",
        resource_id=student.id,
        diff_payload={
            "after": {
                "admission_number": admission_number,
                "status": student.status,
                "enrollment_date": req.enrollment_date,
                "guardian_id": str(guardian.id),
                **({"class_group_id": str(class_group.id)} if class_group is not None else {}),
            }
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "This student record could not be saved because the admission number is already in use."
        ),
        code="ADMISSION_NUMBER_TAKEN",
    )
    await db.refresh(student)
    student.primary_guardian_id = guardian.id
    if class_group is not None:
        student.current_class_name = class_group.display_name
    return student


async def get_student(db: AsyncSession, school_id: UUID, student_id: UUID) -> Student:
    student = await _get_student(db, school_id, student_id)
    await _attach_current_class(db, school_id, [student])
    await _attach_primary_guardian_ids(db, school_id, [student])
    return student


async def update_student(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    req: StudentUpdateRequest,
    audit: AuditContext,
) -> Student:
    student = await _get_student(db, school_id, student_id)
    changes = req.model_dump(exclude_unset=True)
    fields_set = req.model_fields_set

    if "first_name" in fields_set and req.first_name is not None:
        student.first_name = req.first_name.strip()
    if "middle_name" in fields_set:
        student.middle_name = req.middle_name.strip() if req.middle_name else None
    if "last_name" in fields_set and req.last_name is not None:
        student.last_name = req.last_name.strip()
    if "date_of_birth" in fields_set and req.date_of_birth is not None:
        student.date_of_birth = req.date_of_birth
    if "gender" in fields_set and req.gender is not None:
        student.gender = _normalize_gender(req.gender)
    if "guardian_name" in fields_set and req.guardian_name is not None:
        student.guardian_name = req.guardian_name.strip()
    if "guardian_email" in fields_set and req.guardian_email is not None:
        student.guardian_email = str(req.guardian_email).lower()
    if "guardian_phone" in fields_set and req.guardian_phone is not None:
        student.guardian_phone = req.guardian_phone.strip()
    if "home_address" in fields_set:
        student.home_address = req.home_address.strip() if req.home_address else None
    if "enrollment_date" in fields_set and req.enrollment_date is not None:
        student.enrollment_date = req.enrollment_date

    if "guardian_id" in fields_set and req.guardian_id is not None:
        guardian = await _resolve_or_create_guardian(db, school_id, guardian_id=req.guardian_id)
        student.guardian_name = guardian.full_name
        student.guardian_email = guardian.email
        student.guardian_phone = guardian.phone
        existing_links = (
            (
                await db.execute(
                    select(StudentGuardian).where(
                        StudentGuardian.school_id == school_id,
                        StudentGuardian.student_id == student.id,
                        StudentGuardian.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        matched_link = None
        for link in existing_links:
            if link.guardian_id == guardian.id:
                link.is_primary = True
                if req.guardian_relationship is not None:
                    link.relationship_type = req.guardian_relationship.value
                matched_link = link
            else:
                link.is_primary = False
        if matched_link is None:
            db.add(
                StudentGuardian(
                    school_id=school_id,
                    student_id=student.id,
                    guardian_id=guardian.id,
                    relationship_type=(
                        req.guardian_relationship.value
                        if req.guardian_relationship is not None
                        else "GUARDIAN"
                    ),
                    is_primary=True,
                )
            )

    _validate_student_dates(student.date_of_birth, student.enrollment_date)

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="STUDENT_UPDATED",
        resource_type="Student",
        resource_id=student.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This student record could not be saved. Please try again.",
        code="STUDENT_CONFLICT",
    )
    await db.refresh(student)
    return student


async def update_student_status(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    req: StudentStatusUpdateRequest,
    audit: AuditContext,
) -> Student:
    student = await _get_student(db, school_id, student_id)
    target_status = req.status.strip().upper()
    if target_status not in ALLOWED_STUDENT_STATUSES:
        raise ValidationException(
            "Please choose a valid student status: ADMITTED, ACTIVE, SUSPENDED, WITHDRAWN, "
            "TRANSFERRED, or GRADUATED."
        )
    if target_status == student.status:
        raise ValidationException("The student is already in this status.")
    if target_status not in STUDENT_STATUS_TRANSITIONS[student.status]:
        raise ValidationException(
            f"A student who is currently {student.status.lower()} cannot be changed to "
            f"{target_status.lower()}. Please choose a valid next status."
        )

    previous_status = student.status
    student.status = target_status
    if target_status in ARCHIVED_STUDENT_STATUSES:
        student.deleted_at = datetime.now(UTC)

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="STUDENT_STATUS_CHANGED",
        resource_type="Student",
        resource_id=student.id,
        diff_payload={
            "before": {"status": previous_status},
            "after": {"status": target_status},
            "reason": req.reason.strip(),
        },
    )
    await _commit_or_conflict(
        db,
        message="This student's status could not be updated. Please try again.",
        code="STUDENT_STATUS_CONFLICT",
    )
    await db.refresh(student)
    return student


async def list_student_enrollments(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    current_user: User,
    *,
    page: int,
    page_size: int,
) -> tuple[list[StudentEnrollment], PageMeta]:
    await _get_student(db, school_id, student_id)
    scope = await get_permission_scope(db, current_user, "students:enroll")
    if not scope.has_any_access:
        raise InsufficientPermissionException(permission_code="students:enroll")

    stmt = (
        _enrollment_query(school_id)
        .join(
            AcademicSession,
            AcademicSession.id == StudentEnrollment.academic_session_id,
        )
        .where(StudentEnrollment.student_id == student_id)
        .order_by(AcademicSession.start_date.desc())
    )
    if not scope.unscoped:
        stmt = stmt.join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id).where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )
    return await paginate(db, stmt, page=page, page_size=page_size)


async def create_enrollment(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    req: EnrollmentCreateRequest,
    current_user: User,
    audit: AuditContext,
) -> StudentEnrollment:
    student = await _get_student(db, school_id, student_id)
    if student.deleted_at is not None or student.status not in {"ADMITTED", "ACTIVE"}:
        raise ValidationException(
            "Only admitted or active students can be enrolled. Please check the student's "
            "status before trying again."
        )

    class_group = await _get_active_class_group(db, school_id, req.class_group_id)
    await require_scoped_permission(
        db,
        current_user,
        "students:enroll",
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )
    if await _enrollment_exists(db, student.id, class_group.academic_session_id):
        raise ConflictException(
            message=(
                "This student is already enrolled for this academic session. Please edit the "
                "existing enrollment instead."
            ),
            code="STUDENT_ALREADY_ENROLLED",
        )

    enrollment = StudentEnrollment(
        school_id=school_id,
        student_id=student.id,
        academic_session_id=class_group.academic_session_id,
        class_group_id=class_group.id,
        enrollment_status="ENROLLED",
    )
    if student.status == "ADMITTED":
        student.status = "ACTIVE"
    db.add(enrollment)
    await db.flush()
    await auto_register_compulsory_subjects(db, school_id, enrollment, class_group, audit)
    record_audit_log(
        db,
        audit,
        action="STUDENT_ENROLLED",
        resource_type="StudentEnrollment",
        resource_id=enrollment.id,
        diff_payload={
            "after": {
                "student_id": student.id,
                "class_group_id": class_group.id,
                "academic_session_id": class_group.academic_session_id,
                "enrollment_status": "ENROLLED",
            }
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "This student could not be enrolled because an enrollment already exists for this "
            "academic session."
        ),
        code="STUDENT_ALREADY_ENROLLED",
    )
    return await _get_enrollment(db, school_id, enrollment.id)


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


async def get_enrollment(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    current_user: User,
) -> StudentEnrollment:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    await _require_enrollment_scope(db, current_user, enrollment, "students:enroll")
    return enrollment


async def update_enrollment(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    req: EnrollmentUpdateRequest,
    current_user: User,
    audit: AuditContext,
) -> StudentEnrollment:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    await _require_enrollment_scope(db, current_user, enrollment, "students:enroll")
    target_status = req.enrollment_status.strip().upper()
    if target_status not in ALLOWED_ENROLLMENT_STATUSES:
        raise ValidationException(
            "Please choose a valid enrollment status: ENROLLED, PROMOTED, REPEATING, "
            "TRANSFERRED, or WITHDRAWN."
        )

    student = enrollment.student
    if student is None or student.deleted_at is not None or student.status != "ACTIVE":
        raise ValidationException(
            "Only active students can have their class placement or promotion updated."
        )

    # Same-session class arm transfer (ENROLLED -> ENROLLED with transfer_to_class_group_id)
    if req.transfer_to_class_group_id is not None:
        if target_status != "ENROLLED" or enrollment.enrollment_status != "ENROLLED":
            raise ValidationException(
                "Class arm transfers can only be performed on an active ENROLLED placement."
            )
        target_class_group = await _get_active_class_group(
            db, school_id, req.transfer_to_class_group_id
        )
        if target_class_group.academic_session_id != enrollment.academic_session_id:
            raise ValidationException(
                "Class arm transfers must be within the same academic session. "
                "Use promotion or repeating for a new academic session."
            )
        if (
            enrollment.class_group is not None
            and target_class_group.academic_level_id != enrollment.class_group.academic_level_id
        ):
            raise ValidationException(
                "Class arm transfers must be within the same academic level. "
                "Use promotion to move a student to a different level."
            )
        if target_class_group.id == enrollment.class_group_id:
            raise ValidationException("The student is already placed in the selected class arm.")
        await require_scoped_permission(
            db,
            current_user,
            "students:enroll",
            department_id=target_class_group.department_id,
            academic_level_id=target_class_group.academic_level_id,
            class_group_id=target_class_group.id,
        )
        previous_cg_id = enrollment.class_group_id
        enrollment.class_group_id = target_class_group.id
        await db.flush()
        await auto_register_compulsory_subjects(
            db, school_id, enrollment, target_class_group, audit
        )
        record_audit_log(
            db,
            audit,
            action="ENROLLMENT_TRANSFERRED",
            resource_type="StudentEnrollment",
            resource_id=enrollment.id,
            diff_payload={
                "before": {"class_group_id": str(previous_cg_id)},
                "after": {"class_group_id": str(target_class_group.id)},
                "reason": req.reason.strip() if req.reason else None,
            },
        )
        await _commit_or_conflict(
            db,
            message="This enrollment transfer could not be saved. Please try again.",
            code="ENROLLMENT_CONFLICT",
        )
        return await _get_enrollment(db, school_id, enrollment.id)

    if target_status == enrollment.enrollment_status:
        raise ValidationException("This enrollment is already in the selected status.")
    if target_status not in ENROLLMENT_STATUS_TRANSITIONS[enrollment.enrollment_status]:
        raise ValidationException(
            f"An enrollment that is currently {enrollment.enrollment_status.lower()} cannot "
            f"be changed to {target_status.lower()}. Please choose a valid next status."
        )

    if target_status in {"WITHDRAWN", "TRANSFERRED"} and (
        not req.reason or len(req.reason.strip()) < 5
    ):
        raise ValidationException(
            "Please provide a brief administrative reason (at least 5 characters) for "
            f"marking this enrollment as {target_status.lower()}."
        )

    previous_status = enrollment.enrollment_status
    promoted_to_class_group_id: UUID | None = None
    next_class_group: ClassGroup | None = None

    if target_status in {"PROMOTED", "REPEATING"}:
        if target_status == "PROMOTED" and req.promoted_to_class_group_id is None:
            raise ValidationException(
                "Please select the class group the student is being promoted into."
            )
        if req.promoted_to_class_group_id is not None:
            next_class_group = await _get_active_class_group(
                db,
                school_id,
                req.promoted_to_class_group_id,
            )
            if (
                next_class_group.academic_session.start_date
                <= enrollment.academic_session.start_date
            ):
                raise ValidationException(
                    "The destination class must belong to a later academic session than the "
                    "student's current enrollment."
                )
            current_level_order = (
                enrollment.class_group.academic_level.level_order
                if enrollment.class_group and enrollment.class_group.academic_level
                else None
            )
            target_level_order = (
                next_class_group.academic_level.level_order
                if next_class_group.academic_level
                else None
            )
            if (
                target_status == "PROMOTED"
                and current_level_order is not None
                and target_level_order is not None
                and target_level_order < current_level_order
            ):
                raise ValidationException(
                    "A promoted student cannot be placed into a lower academic level than their "
                    "current class."
                )
            if (
                target_status == "REPEATING"
                and current_level_order is not None
                and target_level_order is not None
                and target_level_order != current_level_order
            ):
                raise ValidationException(
                    "A repeating student must remain in the same academic level."
                )
            await require_scoped_permission(
                db,
                current_user,
                "students:enroll",
                department_id=next_class_group.department_id,
                academic_level_id=next_class_group.academic_level_id,
                class_group_id=next_class_group.id,
            )
            promoted_to_class_group_id = next_class_group.id

    enrollment.promoted_to_class_group_id = promoted_to_class_group_id
    enrollment.enrollment_status = target_status

    await db.flush()

    if (
        req.create_next_enrollment
        and next_class_group is not None
        and not await _enrollment_exists(db, student.id, next_class_group.academic_session_id)
    ):
        next_enrollment = StudentEnrollment(
            school_id=school_id,
            student_id=student.id,
            academic_session_id=next_class_group.academic_session_id,
            class_group_id=next_class_group.id,
            enrollment_status="ENROLLED",
        )
        db.add(next_enrollment)
        await db.flush()
        await auto_register_compulsory_subjects(
            db, school_id, next_enrollment, next_class_group, audit
        )

    record_audit_log(
        db,
        audit,
        action="ENROLLMENT_STATUS_CHANGED",
        resource_type="StudentEnrollment",
        resource_id=enrollment.id,
        diff_payload={
            "before": {"enrollment_status": previous_status},
            "after": {
                "enrollment_status": target_status,
                "promoted_to_class_group_id": (
                    str(promoted_to_class_group_id) if promoted_to_class_group_id else None
                ),
            },
            "reason": req.reason.strip() if req.reason else None,
        },
    )
    await _commit_or_conflict(
        db,
        message="This enrollment could not be updated. Please try again.",
        code="ENROLLMENT_CONFLICT",
    )
    return await _get_enrollment(db, school_id, enrollment.id)


async def get_enrollment_subjects(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    current_user: User,
) -> EnrollmentSubjectsResponse:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    # Allow enrollment managers, subject managers, or student viewers
    has_access = False
    for perm in ("students:enroll", "students:register", "subjects:manage"):
        scope = await get_permission_scope(db, current_user, perm)
        if scope.has_any_access:
            has_access = True
            break
    if not has_access:
        raise InsufficientPermissionException(permission_code="students:enroll")

    cs_rows = (
        await db.execute(
            select(ClassSubject, SubjectOffering, Subject)
            .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                ClassSubject.school_id == school_id,
                ClassSubject.class_group_id == enrollment.class_group_id,
                ClassSubject.deleted_at.is_(None),
                SubjectOffering.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
            )
            .order_by(Subject.name.asc())
        )
    ).all()

    reg_rows = (
        (
            await db.execute(
                select(StudentSubjectRegistration.class_subject_id).where(
                    StudentSubjectRegistration.school_id == school_id,
                    StudentSubjectRegistration.student_enrollment_id == enrollment.id,
                    StudentSubjectRegistration.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    registered_ids = set(reg_rows)

    core_subjects: list[EnrollmentSubjectItem] = []
    elective_subjects: list[EnrollmentSubjectItem] = []
    for cs, _offering, subject in cs_rows:
        is_compulsory = not (subject.is_elective or subject.is_trade_subject)
        item = EnrollmentSubjectItem(
            class_subject_id=cs.id,
            subject_id=subject.id,
            subject_name=subject.name,
            subject_code=subject.code,
            is_compulsory=is_compulsory,
            is_registered=True if is_compulsory else cs.id in registered_ids,
        )
        if is_compulsory:
            core_subjects.append(item)
        else:
            elective_subjects.append(item)

    cg = enrollment.class_group
    return EnrollmentSubjectsResponse(
        enrollment_id=enrollment.id,
        class_group_id=enrollment.class_group_id,
        class_group_name=cg.display_name if cg else "",
        academic_session_id=enrollment.academic_session_id,
        academic_level_name=cg.academic_level.name if cg and cg.academic_level else "",
        department_name=cg.department.name if cg and cg.department else None,
        core_subjects=core_subjects,
        elective_subjects=elective_subjects,
    )


async def update_enrollment_electives(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    class_subject_ids: list[UUID],
    current_user: User,
    audit: AuditContext,
) -> EnrollmentSubjectsResponse:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    try:
        await _require_enrollment_scope(db, current_user, enrollment, "subjects:manage")
    except InsufficientPermissionException:
        await _require_enrollment_scope(db, current_user, enrollment, "students:enroll")

    elective_rows = (
        (
            await db.execute(
                select(ClassSubject.id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .join(Subject, Subject.id == SubjectOffering.subject_id)
                .where(
                    ClassSubject.school_id == school_id,
                    ClassSubject.class_group_id == enrollment.class_group_id,
                    ClassSubject.deleted_at.is_(None),
                    SubjectOffering.deleted_at.is_(None),
                    Subject.deleted_at.is_(None),
                    or_(Subject.is_elective.is_(True), Subject.is_trade_subject.is_(True)),
                )
            )
        )
        .scalars()
        .all()
    )
    valid_elective_ids = set(elective_rows)

    selected_ids = set(class_subject_ids)
    invalid_ids = selected_ids - valid_elective_ids
    if invalid_ids:
        raise ValidationException(
            "One or more selected subjects are not valid electives for this student's class arm."
        )

    existing_regs = (
        (
            await db.execute(
                select(StudentSubjectRegistration).where(
                    StudentSubjectRegistration.school_id == school_id,
                    StudentSubjectRegistration.student_enrollment_id == enrollment.id,
                    StudentSubjectRegistration.class_subject_id.in_(valid_elective_ids),
                )
            )
        )
        .scalars()
        .all()
        if valid_elective_ids
        else []
    )

    existing_by_cs = {reg.class_subject_id: reg for reg in existing_regs}
    for cs_id in valid_elective_ids:
        reg = existing_by_cs.get(cs_id)
        should_be_active = cs_id in selected_ids
        if reg is not None:
            reg.is_active = should_be_active
        elif should_be_active:
            db.add(
                StudentSubjectRegistration(
                    school_id=school_id,
                    student_enrollment_id=enrollment.id,
                    class_subject_id=cs_id,
                    is_active=True,
                )
            )

    record_audit_log(
        db,
        audit,
        action="STUDENT_ELECTIVES_UPDATED",
        resource_type="StudentEnrollment",
        resource_id=enrollment.id,
        diff_payload={"elective_class_subject_ids": [str(cid) for cid in sorted(selected_ids)]},
    )
    await db.commit()
    return await get_enrollment_subjects(db, school_id, enrollment_id, current_user)


@dataclass
class StudentBulkProvisionResult:
    created: int
    errors: list[dict[str, Any]] = field(default_factory=list)


async def provision_student_batch(
    db: AsyncSession,
    school_id: UUID,
    rows: list[ParsedStudentRow],
    audit: AuditContext,
) -> StudentBulkProvisionResult:
    """Validates and creates an imported student roster atomically."""
    errors: list[dict[str, Any]] = []
    seen_admissions: dict[str, int] = {}

    for parsed in rows:
        admission_number = parsed.data.admission_number
        if admission_number in seen_admissions:
            errors.append(
                {
                    "row": parsed.row_number,
                    "message": (
                        f"The admission number {admission_number} appears more than once in "
                        f"this file. It was first used on row {seen_admissions[admission_number]}."
                    ),
                }
            )
        else:
            seen_admissions[admission_number] = parsed.row_number

        try:
            _validate_student_dates(parsed.data.date_of_birth, parsed.data.enrollment_date)
        except ValidationException as exc:
            errors.append({"row": parsed.row_number, "message": exc.message})

    existing_admissions = set(
        (
            await db.execute(
                select(Student.admission_number).where(
                    Student.school_id == school_id,
                    Student.admission_number.in_(seen_admissions),
                )
            )
        )
        .scalars()
        .all()
    )

    for parsed in rows:
        admission_number = parsed.data.admission_number
        if admission_number in existing_admissions:
            errors.append(
                {
                    "row": parsed.row_number,
                    "message": (
                        f"A student with admission number {admission_number} already exists "
                        "in your school. Please check the number and try again."
                    ),
                }
            )

    if errors:
        return StudentBulkProvisionResult(created=0, errors=errors)

    try:
        students: list[Student] = []
        for parsed in rows:
            row = parsed.data
            students.append(
                Student(
                    school_id=school_id,
                    admission_number=row.admission_number,
                    first_name=row.first_name,
                    middle_name=row.middle_name,
                    last_name=row.last_name,
                    date_of_birth=row.date_of_birth,
                    gender=row.gender,
                    guardian_name=row.guardian_name,
                    guardian_email=str(row.guardian_email).lower(),
                    guardian_phone=row.guardian_phone,
                    home_address=row.home_address,
                    enrollment_date=row.enrollment_date,
                    status="ADMITTED",
                )
            )

        db.add_all(students)
        await db.flush()

        # Link or deduplicate guardians for bulk-imported students
        phones = list({s.guardian_phone for s in students if s.guardian_phone})
        existing_guardians_by_phone: dict[str, Guardian] = {}
        if phones:
            existing_guardians_by_phone = {
                g.phone: g
                for g in (
                    await db.execute(
                        select(Guardian).where(
                            Guardian.school_id == school_id,
                            Guardian.phone.in_(phones),
                            Guardian.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
        for s in students:
            guardian = (
                existing_guardians_by_phone.get(s.guardian_phone) if s.guardian_phone else None
            )
            if guardian is None:
                guardian = Guardian(
                    school_id=school_id,
                    full_name=s.guardian_name,
                    email=s.guardian_email,
                    phone=s.guardian_phone,
                    address=s.home_address,
                )
                db.add(guardian)
                await db.flush()
                if guardian.phone:
                    existing_guardians_by_phone[guardian.phone] = guardian
            db.add(
                StudentGuardian(
                    school_id=school_id,
                    student_id=s.id,
                    guardian_id=guardian.id,
                    relationship_type="GUARDIAN",
                    is_primary=True,
                )
            )

        record_audit_log(
            db,
            audit,
            action="STUDENT_BULK_IMPORTED",
            resource_type="StudentBulkImport",
            resource_id=generate_uuid7(),
            diff_payload={"created": len(students)},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return StudentBulkProvisionResult(
            created=0,
            errors=[
                {
                    "row": 0,
                    "message": (
                        "We couldn't save this student list because one or more details "
                        "conflict with existing records. Please review the file and try again."
                    ),
                }
            ],
        )

    return StudentBulkProvisionResult(created=len(students), errors=[])


async def _attach_wards_to_guardians(
    db: AsyncSession,
    school_id: UUID,
    guardians: list[Guardian],
) -> list[GuardianResponse]:
    if not guardians:
        return []
    guardian_ids = [g.id for g in guardians]
    rows = (
        await db.execute(
            select(StudentGuardian, Student)
            .join(Student, Student.id == StudentGuardian.student_id)
            .where(
                StudentGuardian.school_id == school_id,
                StudentGuardian.guardian_id.in_(guardian_ids),
                StudentGuardian.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
            .order_by(Student.first_name.asc(), Student.last_name.asc())
        )
    ).all()

    linked_students = [stu for _, stu in rows]
    await _attach_current_class(db, school_id, linked_students)

    wards_by_guardian: dict[UUID, list[GuardianWardItem]] = {gid: [] for gid in guardian_ids}
    for link, stu in rows:
        full_name = " ".join(p for p in (stu.first_name, stu.middle_name, stu.last_name) if p)
        wards_by_guardian[link.guardian_id].append(
            GuardianWardItem(
                student_id=stu.id,
                admission_number=stu.admission_number,
                first_name=stu.first_name,
                last_name=stu.last_name,
                full_name=full_name,
                status=stu.status,
                relationship_type=link.relationship_type,
                current_class_name=getattr(stu, "current_class_name", None),
            )
        )

    responses: list[GuardianResponse] = []
    for g in guardians:
        wards = wards_by_guardian.get(g.id, [])
        responses.append(
            GuardianResponse(
                id=g.id,
                school_id=g.school_id,
                full_name=g.full_name,
                email=g.email,
                phone=g.phone,
                alternate_phone=g.alternate_phone,
                occupation=g.occupation,
                address=g.address,
                wards_count=len(wards),
                wards=wards,
                created_at=g.created_at,
                updated_at=g.updated_at,
            )
        )
    return responses


async def list_guardians(
    db: AsyncSession,
    school_id: UUID,
    *,
    q: str | None = None,
    academic_level_id: UUID | None = None,
    class_group_id: UUID | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[GuardianResponse], PageMeta, dict[str, int]]:
    stmt = select(Guardian).where(
        Guardian.school_id == school_id,
        Guardian.deleted_at.is_(None),
    )
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Guardian.full_name.ilike(pattern),
                Guardian.email.ilike(pattern),
                Guardian.phone.ilike(pattern),
            )
        )
    if academic_level_id is not None or class_group_id is not None:
        enr_subq = (
            select(StudentGuardian.guardian_id)
            .join(Student, Student.id == StudentGuardian.student_id)
            .join(StudentEnrollment, StudentEnrollment.student_id == Student.id)
            .join(ClassGroup, ClassGroup.id == StudentEnrollment.class_group_id)
            .where(
                StudentGuardian.school_id == school_id,
                StudentGuardian.deleted_at.is_(None),
                Student.deleted_at.is_(None),
                StudentEnrollment.deleted_at.is_(None),
                StudentEnrollment.enrollment_status == "ENROLLED",
            )
        )
        if class_group_id is not None:
            enr_subq = enr_subq.where(StudentEnrollment.class_group_id == class_group_id)
        if academic_level_id is not None:
            enr_subq = enr_subq.where(ClassGroup.academic_level_id == academic_level_id)
        stmt = stmt.where(Guardian.id.in_(enr_subq))
    stmt = stmt.order_by(Guardian.full_name.asc(), Guardian.created_at.desc())
    guardians, meta = await paginate(db, stmt, page=page, page_size=page_size)
    items = await _attach_wards_to_guardians(db, school_id, guardians)

    # Summary stats
    total_guardians = (
        await db.execute(
            select(func.count(Guardian.id)).where(
                Guardian.school_id == school_id,
                Guardian.deleted_at.is_(None),
            )
        )
    ).scalar_one()

    ward_counts_subq = (
        select(
            StudentGuardian.guardian_id,
            func.count(StudentGuardian.student_id).label("cnt"),
        )
        .join(Student, Student.id == StudentGuardian.student_id)
        .where(
            StudentGuardian.school_id == school_id,
            StudentGuardian.deleted_at.is_(None),
            Student.deleted_at.is_(None),
        )
        .group_by(StudentGuardian.guardian_id)
        .subquery()
    )
    multi_ward_guardians = (
        await db.execute(
            select(func.count()).select_from(ward_counts_subq).where(ward_counts_subq.c.cnt > 1)
        )
    ).scalar_one()
    total_linked_students = (
        await db.execute(
            select(func.count(func.distinct(StudentGuardian.student_id)))
            .join(Student, Student.id == StudentGuardian.student_id)
            .where(
                StudentGuardian.school_id == school_id,
                StudentGuardian.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
        )
    ).scalar_one()

    return (
        items,
        meta,
        {
            "total_guardians": total_guardians,
            "multi_ward_guardians": multi_ward_guardians,
            "total_linked_students": total_linked_students,
        },
    )


async def get_guardian(
    db: AsyncSession,
    school_id: UUID,
    guardian_id: UUID,
) -> GuardianResponse:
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
    return (await _attach_wards_to_guardians(db, school_id, [guardian]))[0]


async def update_guardian(
    db: AsyncSession,
    school_id: UUID,
    guardian_id: UUID,
    req: GuardianUpdateRequest,
    audit: AuditContext,
) -> GuardianResponse:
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

    fields_set = req.model_fields_set
    if "full_name" in fields_set and req.full_name is not None:
        guardian.full_name = req.full_name.strip()
    if "email" in fields_set and req.email is not None:
        guardian.email = str(req.email).strip().lower()
    if "phone" in fields_set and req.phone is not None:
        guardian.phone = req.phone.strip()
    if "alternate_phone" in fields_set:
        guardian.alternate_phone = req.alternate_phone.strip() if req.alternate_phone else None
    if "occupation" in fields_set:
        guardian.occupation = req.occupation.strip() if req.occupation else None
    if "address" in fields_set:
        guardian.address = req.address.strip() if req.address else None

    await db.flush()

    # Keep primary Student.guardian_* columns synced on linked wards
    linked_students = (
        (
            await db.execute(
                select(Student)
                .join(StudentGuardian, StudentGuardian.student_id == Student.id)
                .where(
                    StudentGuardian.school_id == school_id,
                    StudentGuardian.guardian_id == guardian.id,
                    StudentGuardian.is_primary.is_(True),
                    StudentGuardian.deleted_at.is_(None),
                    Student.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for stu in linked_students:
        stu.guardian_name = guardian.full_name
        stu.guardian_email = guardian.email
        stu.guardian_phone = guardian.phone

    record_audit_log(
        db,
        audit,
        action="GUARDIAN_UPDATED",
        resource_type="Guardian",
        resource_id=guardian.id,
        diff_payload={"changes": req.model_dump(exclude_unset=True)},
    )
    await _commit_or_conflict(
        db,
        message="This phone number is already linked to another parent or guardian.",
        code="GUARDIAN_PHONE_TAKEN",
    )
    return (await _attach_wards_to_guardians(db, school_id, [guardian]))[0]


async def get_student_medical_profile(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
) -> StudentMedicalProfileResponse:
    await _get_student(db, school_id, student_id)
    profile = (
        await db.execute(
            select(StudentMedicalProfile).where(
                StudentMedicalProfile.school_id == school_id,
                StudentMedicalProfile.student_id == student_id,
                StudentMedicalProfile.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if profile is None:
        return StudentMedicalProfileResponse(student_id=student_id, has_record=False)
    return StudentMedicalProfileResponse(
        student_id=student_id,
        has_record=True,
        blood_group=profile.blood_group,
        genotype=profile.genotype,
        allergies=profile.allergies,
        chronic_conditions=profile.chronic_conditions,
        medications=profile.medications,
        dietary_restrictions=profile.dietary_restrictions,
        emergency_contact_name=profile.emergency_contact_name,
        emergency_contact_phone=profile.emergency_contact_phone,
        emergency_contact_relationship=profile.emergency_contact_relationship,
        notes=profile.notes,
        updated_at=profile.updated_at,
    )


async def upsert_student_medical_profile(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    req: StudentMedicalProfileUpsertRequest,
    current_user: User,
    audit: AuditContext,
) -> StudentMedicalProfileResponse:
    await _get_student(db, school_id, student_id)
    profile = (
        await db.execute(
            select(StudentMedicalProfile).where(
                StudentMedicalProfile.school_id == school_id,
                StudentMedicalProfile.student_id == student_id,
            )
        )
    ).scalar_one_or_none()

    def _clean(val: str | None) -> str | None:
        if val is None:
            return None
        stripped = val.strip()
        return stripped or None

    if profile is None:
        profile = StudentMedicalProfile(
            school_id=school_id,
            student_id=student_id,
            blood_group=_clean(req.blood_group),
            genotype=_clean(req.genotype),
            allergies=_clean(req.allergies),
            chronic_conditions=_clean(req.chronic_conditions),
            medications=_clean(req.medications),
            dietary_restrictions=_clean(req.dietary_restrictions),
            emergency_contact_name=_clean(req.emergency_contact_name),
            emergency_contact_phone=_clean(req.emergency_contact_phone),
            emergency_contact_relationship=_clean(req.emergency_contact_relationship),
            notes=_clean(req.notes),
            updated_by_id=current_user.id,
        )
        db.add(profile)
    else:
        profile.deleted_at = None
        profile.blood_group = _clean(req.blood_group)
        profile.genotype = _clean(req.genotype)
        profile.allergies = _clean(req.allergies)
        profile.chronic_conditions = _clean(req.chronic_conditions)
        profile.medications = _clean(req.medications)
        profile.dietary_restrictions = _clean(req.dietary_restrictions)
        profile.emergency_contact_name = _clean(req.emergency_contact_name)
        profile.emergency_contact_phone = _clean(req.emergency_contact_phone)
        profile.emergency_contact_relationship = _clean(req.emergency_contact_relationship)
        profile.notes = _clean(req.notes)
        profile.updated_by_id = current_user.id

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="STUDENT_MEDICAL_PROFILE_UPDATED",
        resource_type="StudentMedicalProfile",
        resource_id=profile.id,
        diff_payload={"student_id": str(student_id)},
    )
    await db.commit()
    await db.refresh(profile)
    return StudentMedicalProfileResponse(
        student_id=student_id,
        has_record=True,
        blood_group=profile.blood_group,
        genotype=profile.genotype,
        allergies=profile.allergies,
        chronic_conditions=profile.chronic_conditions,
        medications=profile.medications,
        dietary_restrictions=profile.dietary_restrictions,
        emergency_contact_name=profile.emergency_contact_name,
        emergency_contact_phone=profile.emergency_contact_phone,
        emergency_contact_relationship=profile.emergency_contact_relationship,
        notes=profile.notes,
        updated_at=profile.updated_at,
    )
