"""Guardian directory and student medical profile services."""

from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ResourceNotFoundException,
)
from app.modules.academic_structure.models import (
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.students.models import (
    Guardian,
    Student,
    StudentEnrollment,
    StudentGuardian,
    StudentMedicalProfile,
)
from app.modules.students.schemas import (
    GuardianResponse,
    GuardianUpdateRequest,
    GuardianWardItem,
    StudentMedicalProfileResponse,
    StudentMedicalProfileUpsertRequest,
)
from app.modules.students.services.helpers import (
    _attach_current_class,
    _commit_or_conflict,
    _get_student,
)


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
