"""Student directory, profile CRUD, lifecycle status, and bulk provisioning."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicSession,
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.models import generate_uuid7
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.students.bulk_import import ParsedStudentRow
from app.modules.students.models import (
    Guardian,
    Student,
    StudentEnrollment,
    StudentGuardian,
)
from app.modules.students.schemas import (
    StudentCreateRequest,
    StudentStatusUpdateRequest,
    StudentUpdateRequest,
)
from app.modules.students.services.helpers import (
    ALLOWED_STUDENT_STATUSES,
    ARCHIVED_STUDENT_STATUSES,
    STUDENT_STATUS_TRANSITIONS,
    _attach_current_class,
    _attach_primary_guardian_ids,
    _commit_or_conflict,
    _ensure_admission_available,
    _get_active_class_group,
    _get_student,
    _normalize_admission_number,
    _normalize_gender,
    _resolve_allowed_class_group_ids,
    _resolve_or_create_guardian,
    _student_query,
    _validate_student_dates,
)
from app.modules.subjects.services import auto_register_compulsory_subjects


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


