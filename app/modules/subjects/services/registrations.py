"""Student subject registrations and compulsory auto-registration."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
)
from app.modules.subjects.services.helpers import (
    _commit_or_conflict,
    _get_class_subject,
    _require_class_subject_scope,
    _require_enrollment_scope,
)

ASSIGNABLE_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}
AUTO_REGISTER_TRADE_SUBJECT = "TRADE_ELECTIVE"
AUTO_REGISTER_FREE_ELECTIVE = "FREE_ELECTIVE"

async def list_subject_registrations(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    current_user: User,
    *,
    page: int,
    page_size: int,
    include_inactive: bool,
) -> tuple[list[StudentSubjectRegistration], PageMeta]:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    await _require_enrollment_scope(db, current_user, enrollment, "subjects:register_electives")
    stmt = select(StudentSubjectRegistration).where(
        StudentSubjectRegistration.school_id == school_id,
        StudentSubjectRegistration.student_enrollment_id == enrollment_id,
    )
    if not include_inactive:
        stmt = stmt.where(StudentSubjectRegistration.is_active.is_(True))
    return await paginate(db, stmt, page=page, page_size=page_size)


async def _get_enrollment(
    db: AsyncSession, school_id: UUID, enrollment_id: UUID
) -> StudentEnrollment:
    stmt = select(StudentEnrollment).where(
        StudentEnrollment.id == enrollment_id,
        StudentEnrollment.school_id == school_id,
        StudentEnrollment.deleted_at.is_(None),
    )
    enrollment = (await db.execute(stmt)).scalar_one_or_none()
    if not enrollment:
        raise ResourceNotFoundException("student enrollment", enrollment_id)
    return enrollment


async def _register_subject_for_enrollment(
    db: AsyncSession,
    school_id: UUID,
    enrollment: StudentEnrollment,
    class_subject: ClassSubject,
    subject: Subject,
) -> StudentSubjectRegistration:
    if not subject.is_elective:
        raise ValidationException(
            "This subject is automatically registered when a student enrolls and cannot be "
            "registered manually."
        )
    category = (
        AUTO_REGISTER_TRADE_SUBJECT if subject.is_trade_subject else AUTO_REGISTER_FREE_ELECTIVE
    )

    existing_stmt = select(StudentSubjectRegistration).where(
        StudentSubjectRegistration.student_enrollment_id == enrollment.id,
        StudentSubjectRegistration.class_subject_id == class_subject.id,
    )
    existing = (await db.execute(existing_stmt)).scalar_one_or_none()
    if existing:
        if existing.is_active:
            raise ConflictException(
                message="This student is already registered for this subject.",
                code="SUBJECT_REGISTRATION_CONFLICT",
            )
        existing.is_active = True
        existing.subject_category = category
        await db.flush()
        return existing

    registration = StudentSubjectRegistration(
        school_id=school_id,
        student_enrollment_id=enrollment.id,
        class_subject_id=class_subject.id,
        subject_category=category,
    )
    db.add(registration)
    await db.flush()
    return registration


async def create_subject_registration(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    class_subject_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> StudentSubjectRegistration:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    if class_subject.class_group_id != enrollment.class_group_id:
        raise ValidationException(
            "This subject is not offered to the student's current class group."
        )
    await _require_enrollment_scope(db, current_user, enrollment, "subjects:register_electives")

    offering_stmt = select(SubjectOffering).where(
        SubjectOffering.id == class_subject.subject_offering_id
    )
    offering = (await db.execute(offering_stmt)).scalar_one()
    subject_stmt = select(Subject).where(Subject.id == offering.subject_id)
    subject = (await db.execute(subject_stmt)).scalar_one()

    registration = await _register_subject_for_enrollment(
        db, school_id, enrollment, class_subject, subject
    )
    record_audit_log(
        db,
        audit,
        action="STUDENT_SUBJECT_REGISTERED",
        resource_type="StudentSubjectRegistration",
        resource_id=registration.id,
        diff_payload={
            "after": {
                "student_enrollment_id": str(enrollment.id),
                "class_subject_id": str(class_subject.id),
                "subject_category": registration.subject_category,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This student could not be registered for this subject.",
        code="SUBJECT_REGISTRATION_CONFLICT",
    )
    await db.refresh(registration)
    return registration


async def deactivate_subject_registration(
    db: AsyncSession,
    school_id: UUID,
    enrollment_id: UUID,
    registration_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> StudentSubjectRegistration:
    enrollment = await _get_enrollment(db, school_id, enrollment_id)
    await _require_enrollment_scope(db, current_user, enrollment, "subjects:register_electives")

    stmt = select(StudentSubjectRegistration).where(
        StudentSubjectRegistration.id == registration_id,
        StudentSubjectRegistration.student_enrollment_id == enrollment_id,
        StudentSubjectRegistration.school_id == school_id,
        StudentSubjectRegistration.is_active.is_(True),
    )
    registration = (await db.execute(stmt)).scalar_one_or_none()
    if not registration:
        raise ResourceNotFoundException("subject registration", registration_id)

    registration.is_active = False
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="STUDENT_SUBJECT_UNREGISTERED",
        resource_type="StudentSubjectRegistration",
        resource_id=registration.id,
        diff_payload={"after": {"is_active": False}},
    )
    await _commit_or_conflict(
        db,
        message="This subject registration could not be removed. Please try again.",
        code="SUBJECT_REGISTRATION_CONFLICT",
    )
    await db.refresh(registration)
    return registration


async def bulk_register_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    enrollment_ids: list[UUID],
    current_user: User,
    audit: AuditContext,
) -> tuple[list[StudentSubjectRegistration], list[tuple[UUID, str]]]:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(
        db, current_user, class_subject, "subjects:register_electives"
    )
    offering_stmt = select(SubjectOffering).where(
        SubjectOffering.id == class_subject.subject_offering_id
    )
    offering = (await db.execute(offering_stmt)).scalar_one()
    subject_stmt = select(Subject).where(Subject.id == offering.subject_id)
    subject = (await db.execute(subject_stmt)).scalar_one()

    registered: list[StudentSubjectRegistration] = []
    skipped: list[tuple[UUID, str]] = []

    for enrollment_id in enrollment_ids:
        try:
            enrollment = await _get_enrollment(db, school_id, enrollment_id)
        except ResourceNotFoundException:
            skipped.append((enrollment_id, "This student enrollment could not be found."))
            continue
        if enrollment.class_group_id != class_subject.class_group_id:
            skipped.append(
                (enrollment_id, "This subject is not offered to the student's class group.")
            )
            continue
        try:
            registration = await _register_subject_for_enrollment(
                db, school_id, enrollment, class_subject, subject
            )
        except (ValidationException, ConflictException) as exc:
            skipped.append((enrollment_id, exc.message))
            continue
        registered.append(registration)

    record_audit_log(
        db,
        audit,
        action="STUDENT_SUBJECT_BULK_REGISTERED",
        resource_type="ClassSubject",
        resource_id=class_subject.id,
        diff_payload={"registered_count": len(registered), "skipped_count": len(skipped)},
    )
    await _commit_or_conflict(
        db,
        message="This bulk subject registration could not be saved. Please try again.",
        code="SUBJECT_REGISTRATION_CONFLICT",
    )
    for registration in registered:
        await db.refresh(registration)
    return registered, skipped


# --------------------------------------------------------------------------
# Enrollment auto-registration hook (called from students.services)
# --------------------------------------------------------------------------


async def get_compulsory_class_subjects(
    db: AsyncSession,
    class_group_id: UUID,
) -> list[tuple[ClassSubject, SubjectOffering]]:
    """Non-elective (ClassSubject, SubjectOffering) pairs offered to a class group.

    Shared by every caller that auto-registers compulsory subjects, so the result
    can be fetched once and reused across many students instead of re-querying it
    per student.
    """
    stmt = (
        select(ClassSubject, SubjectOffering)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .where(
            ClassSubject.class_group_id == class_group_id,
            ClassSubject.deleted_at.is_(None),
            SubjectOffering.deleted_at.is_(None),
            Subject.deleted_at.is_(None),
            Subject.is_elective.is_(False),
        )
    )
    return (await db.execute(stmt)).all()


async def auto_register_compulsory_subjects(
    db: AsyncSession,
    school_id: UUID,
    enrollment: StudentEnrollment,
    class_group: ClassGroup,
    audit: AuditContext,
) -> list[StudentSubjectRegistration]:
    """Registers every non-elective class subject offered to a class group when a
    student is enrolled into it. Electives (including trade subjects) are never
    auto-registered; they require an explicit registration call.
    """
    rows = await get_compulsory_class_subjects(db, class_group.id)

    registrations: list[StudentSubjectRegistration] = []
    for class_subject, offering in rows:
        category = "COMPULSORY_CORE" if offering.department_id is None else "DEPARTMENT_CORE"
        registration = StudentSubjectRegistration(
            school_id=school_id,
            student_enrollment_id=enrollment.id,
            class_subject_id=class_subject.id,
            subject_category=category,
        )
        db.add(registration)
        registrations.append(registration)

    if registrations:
        await db.flush()
        record_audit_log(
            db,
            audit,
            action="STUDENT_AUTO_REGISTERED_SUBJECTS",
            resource_type="StudentEnrollment",
            resource_id=enrollment.id,
            diff_payload={
                "class_subject_ids": [str(r.class_subject_id) for r in registrations],
            },
        )
    return registrations


async def backfill_compulsory_registrations_for_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group: ClassGroup,
) -> int:
    """Registers compulsory core subjects for students already enrolled in a class.

    This is used when a structure/subject template adds subjects to an existing
    class group, so historical enrollments receive the same roster as new ones.
    """
    subject_rows = (
        await db.execute(
            select(ClassSubject, SubjectOffering)
            .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                ClassSubject.school_id == school_id,
                ClassSubject.class_group_id == class_group.id,
                ClassSubject.deleted_at.is_(None),
                SubjectOffering.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
                Subject.is_elective.is_(False),
            )
        )
    ).all()
    if not subject_rows:
        return 0

    enrollments = (
        (
            await db.execute(
                select(StudentEnrollment).where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.class_group_id == class_group.id,
                    StudentEnrollment.enrollment_status.in_(["ENROLLED", "REPEATING"]),
                    StudentEnrollment.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not enrollments:
        return 0

    enrollment_ids = [enrollment.id for enrollment in enrollments]
    class_subject_ids = [class_subject.id for class_subject, _ in subject_rows]
    existing_pairs = set(
        (
            await db.execute(
                select(
                    StudentSubjectRegistration.student_enrollment_id,
                    StudentSubjectRegistration.class_subject_id,
                ).where(
                    StudentSubjectRegistration.school_id == school_id,
                    StudentSubjectRegistration.student_enrollment_id.in_(enrollment_ids),
                    StudentSubjectRegistration.class_subject_id.in_(class_subject_ids),
                )
            )
        ).all()
    )

    registrations: list[StudentSubjectRegistration] = []
    for enrollment in enrollments:
        for class_subject, offering in subject_rows:
            key = (enrollment.id, class_subject.id)
            if key in existing_pairs:
                continue
            category = "COMPULSORY_CORE" if offering.department_id is None else "DEPARTMENT_CORE"
            registration = StudentSubjectRegistration(
                school_id=school_id,
                student_enrollment_id=enrollment.id,
                class_subject_id=class_subject.id,
                subject_category=category,
            )
            db.add(registration)
            existing_pairs.add(key)
            registrations.append(registration)

    if registrations:
        await db.flush()
    return len(registrations)


# --------------------------------------------------------------------------
# Roster filtering (consumed by the assessments module)
# --------------------------------------------------------------------------


async def get_registered_enrollment_ids_for_class_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
) -> list[UUID]:
    stmt = select(StudentSubjectRegistration.student_enrollment_id).where(
        StudentSubjectRegistration.school_id == school_id,
        StudentSubjectRegistration.class_subject_id == class_subject_id,
        StudentSubjectRegistration.is_active.is_(True),
    )
    return list((await db.execute(stmt)).scalars().all())


