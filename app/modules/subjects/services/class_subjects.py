"""Class-subject bindings and teacher assignments."""

from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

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
from app.modules.assessments.services import seed_assessment_definitions_for_class_subject
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
    TeacherAssignment,
)
from app.modules.subjects.schemas import (
    ClassGroupSubjectItem,
    ClassSubjectCreateRequest,
    ClassSubjectTeacherSummary,
    MyTeachingAssignmentResponse,
    TeacherAssignmentBulkCreateRequest,
    TeacherAssignmentBulkSkip,
)
from app.modules.subjects.services.helpers import (
    _commit_or_conflict,
    _get_active_class_group,
    _get_class_subject,
    _get_offering,
    _require_class_subject_scope,
    _validate_teacher,
)

ASSIGNABLE_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}
AUTO_REGISTER_TRADE_SUBJECT = "TRADE_ELECTIVE"
AUTO_REGISTER_FREE_ELECTIVE = "FREE_ELECTIVE"

async def _class_subject_active_usage_count(db: AsyncSession, class_subject_id: UUID) -> int:
    assignments = await db.execute(
        select(func.count()).where(
            TeacherAssignment.class_subject_id == class_subject_id,
            TeacherAssignment.is_active.is_(True),
        )
    )
    registrations = await db.execute(
        select(func.count()).where(
            StudentSubjectRegistration.class_subject_id == class_subject_id,
            StudentSubjectRegistration.is_active.is_(True),
        )
    )
    return assignments.scalar_one() + registrations.scalar_one()


async def list_class_subjects(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    class_group_id: UUID | None,
    subject_offering_id: UUID | None,
    page: int,
    page_size: int,
    include_retired: bool,
    academic_session_id: UUID | None = None,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    category: str | None = None,
    has_teacher: bool | None = None,
) -> tuple[list[ClassSubject], PageMeta]:
    scope = await get_permission_scope(db, current_user, "subjects:manage")
    if not scope.has_any_access:
        raise InsufficientPermissionException(permission_code="subjects:manage")

    stmt = (
        select(ClassSubject)
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .where(ClassSubject.school_id == school_id)
    )
    if not include_retired:
        stmt = stmt.where(
            ClassSubject.deleted_at.is_(None),
            ClassGroup.deleted_at.is_(None),
            SubjectOffering.deleted_at.is_(None),
            Subject.deleted_at.is_(None),
        )
    if class_group_id is not None:
        stmt = stmt.where(ClassSubject.class_group_id == class_group_id)
    if subject_offering_id is not None:
        stmt = stmt.where(ClassSubject.subject_offering_id == subject_offering_id)
    if academic_session_id is not None:
        stmt = stmt.where(ClassGroup.academic_session_id == academic_session_id)
    if academic_level_id is not None:
        stmt = stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if department_id is not None:
        stmt = stmt.where(ClassGroup.department_id == department_id)
    if category is not None:
        cat = category.strip().upper()
        if cat == "TRADE":
            stmt = stmt.where(Subject.is_trade_subject.is_(True))
        elif cat == "ELECTIVE":
            stmt = stmt.where(Subject.is_elective.is_(True), Subject.is_trade_subject.is_(False))
        elif cat == "CORE":
            stmt = stmt.where(Subject.is_elective.is_(False), Subject.is_trade_subject.is_(False))
        else:
            raise ValidationException(
                "Please choose a valid subject category: CORE, ELECTIVE, or TRADE."
            )
    if has_teacher is True:
        assigned_sub = select(TeacherAssignment.class_subject_id).where(
            TeacherAssignment.school_id == school_id,
            TeacherAssignment.is_active.is_(True),
            TeacherAssignment.deleted_at.is_(None),
        )
        stmt = stmt.where(ClassSubject.id.in_(assigned_sub))
    elif has_teacher is False:
        assigned_sub = select(TeacherAssignment.class_subject_id).where(
            TeacherAssignment.school_id == school_id,
            TeacherAssignment.is_active.is_(True),
            TeacherAssignment.deleted_at.is_(None),
        )
        stmt = stmt.where(ClassSubject.id.not_in(assigned_sub))
    if not scope.unscoped:
        stmt = stmt.where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )

    stmt = stmt.order_by(ClassGroup.display_name.asc(), Subject.name.asc())
    items, meta = await paginate(db, stmt, page=page, page_size=page_size)
    if items:
        cs_ids = [cs.id for cs in items]
        meta_rows = (
            await db.execute(
                select(
                    ClassSubject.id,
                    Subject.id,
                    Subject.name,
                    Subject.code,
                    Subject.is_elective,
                    Subject.is_trade_subject,
                    ClassGroup.display_name,
                )
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .join(Subject, Subject.id == SubjectOffering.subject_id)
                .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
                .where(ClassSubject.id.in_(cs_ids))
            )
        ).all()
        meta_map = {
            cs_id: (
                subj_id,
                s_name,
                s_code,
                "TRADE" if is_trade else ("ELECTIVE" if is_elective else "CORE"),
                cg_name,
            )
            for cs_id, subj_id, s_name, s_code, is_elective, is_trade, cg_name in meta_rows
        }

        ta_rows = (
            await db.execute(
                select(TeacherAssignment.class_subject_id, User.first_name, User.last_name)
                .join(User, User.id == TeacherAssignment.teacher_id)
                .where(
                    TeacherAssignment.school_id == school_id,
                    TeacherAssignment.class_subject_id.in_(cs_ids),
                    TeacherAssignment.is_active.is_(True),
                    TeacherAssignment.deleted_at.is_(None),
                )
            )
        ).all()
        ta_map: dict[UUID, list[str]] = {}
        for cs_id, fname, lname in ta_rows:
            ta_map.setdefault(cs_id, []).append(f"{fname} {lname}".strip())

        for cs in items:
            info = meta_map.get(cs.id)
            if info:
                (
                    cs.subject_id,
                    cs.subject_name,
                    cs.subject_code,
                    cs.category,
                    cs.class_group_name,
                ) = info
            cs.teacher_names = ta_map.get(cs.id, [])
    return items, meta


async def get_subjects_summary(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID | None = None
) -> dict[str, int]:
    total_subjects, elective_or_trade = (
        await db.execute(
            select(
                func.count(Subject.id),
                func.count(Subject.id).filter(
                    or_(Subject.is_elective.is_(True), Subject.is_trade_subject.is_(True))
                ),
            ).where(
                Subject.school_id == school_id,
                Subject.deleted_at.is_(None),
            )
        )
    ).one()

    target_session_id = academic_session_id
    if target_session_id is None:
        target_session_id = (
            await db.execute(
                select(AcademicSession.id).where(
                    AcademicSession.school_id == school_id,
                    AcademicSession.is_current.is_(True),
                    AcademicSession.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    class_allocations = 0
    without_teacher = 0
    if target_session_id is not None:
        has_active_teacher = (
            select(TeacherAssignment.id)
            .where(
                TeacherAssignment.school_id == school_id,
                TeacherAssignment.class_subject_id == ClassSubject.id,
                TeacherAssignment.is_active.is_(True),
                TeacherAssignment.deleted_at.is_(None),
            )
            .exists()
        )
        class_allocations, without_teacher = (
            await db.execute(
                select(
                    func.count(ClassSubject.id),
                    func.count(ClassSubject.id).filter(~has_active_teacher),
                )
                .select_from(ClassSubject)
                .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .join(Subject, Subject.id == SubjectOffering.subject_id)
                .where(
                    ClassSubject.school_id == school_id,
                    ClassSubject.deleted_at.is_(None),
                    ClassGroup.deleted_at.is_(None),
                    SubjectOffering.deleted_at.is_(None),
                    Subject.deleted_at.is_(None),
                    ClassGroup.academic_session_id == target_session_id,
                )
            )
        ).one()

    return {
        "total_subjects": total_subjects,
        "class_allocations": class_allocations,
        "without_teacher": without_teacher,
        "elective_or_trade": elective_or_trade,
    }


async def _create_class_subject_record(
    db: AsyncSession,
    school_id: UUID,
    offering: SubjectOffering,
    class_group: ClassGroup,
) -> ClassSubject:
    class_subject = ClassSubject(
        school_id=school_id,
        subject_offering_id=offering.id,
        class_group_id=class_group.id,
    )
    db.add(class_subject)
    await db.flush()
    await seed_assessment_definitions_for_class_subject(db, school_id, class_subject)
    return class_subject


async def get_or_create_class_subject_with_status(
    db: AsyncSession,
    school_id: UUID,
    offering: SubjectOffering,
    class_group: ClassGroup,
) -> tuple[ClassSubject, bool]:
    stmt = select(ClassSubject).where(
        ClassSubject.subject_offering_id == offering.id,
        ClassSubject.class_group_id == class_group.id,
        ClassSubject.deleted_at.is_(None),
    )
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing:
        return existing, False
    return await _create_class_subject_record(db, school_id, offering, class_group), True


async def get_or_create_class_subject(
    db: AsyncSession,
    school_id: UUID,
    offering: SubjectOffering,
    class_group: ClassGroup,
) -> ClassSubject:
    class_subject, _ = await get_or_create_class_subject_with_status(
        db, school_id, offering, class_group
    )
    return class_subject


async def create_class_subject(
    db: AsyncSession,
    school_id: UUID,
    req: ClassSubjectCreateRequest,
    current_user: User,
    audit: AuditContext,
) -> ClassSubject:
    offering = await _get_offering(db, school_id, req.subject_offering_id)
    class_group = await _get_active_class_group(db, school_id, req.class_group_id)
    if class_group.academic_session_id != offering.academic_session_id:
        raise ValidationException(
            "This class group does not belong to the same academic session as the subject "
            "offering. Please choose a class group from the matching session."
        )
    await require_scoped_permission(
        db,
        current_user,
        "subjects:manage",
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )

    existing_stmt = select(ClassSubject.id).where(
        ClassSubject.subject_offering_id == offering.id,
        ClassSubject.class_group_id == class_group.id,
        ClassSubject.deleted_at.is_(None),
    )
    if (await db.execute(existing_stmt)).scalar_one_or_none():
        raise ConflictException(
            message=(
                "This subject is already linked to this class group. Please edit the existing "
                "link instead."
            ),
            code="CLASS_SUBJECT_CONFLICT",
        )

    class_subject = await _create_class_subject_record(db, school_id, offering, class_group)
    record_audit_log(
        db,
        audit,
        action="CLASS_SUBJECT_CREATED",
        resource_type="ClassSubject",
        resource_id=class_subject.id,
        diff_payload={
            "after": {
                "subject_offering_id": str(offering.id),
                "class_group_id": str(class_group.id),
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This subject is already linked to this class group.",
        code="CLASS_SUBJECT_CONFLICT",
    )
    await db.refresh(class_subject)
    return class_subject


async def get_class_subject(
    db: AsyncSession, school_id: UUID, class_subject_id: UUID, current_user: User
) -> ClassSubject:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(db, current_user, class_subject, "subjects:manage")
    return class_subject


async def retire_class_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> ClassSubject:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(db, current_user, class_subject, "subjects:manage")
    usage_count = await _class_subject_active_usage_count(db, class_subject.id)
    if usage_count > 0:
        raise ValidationException(
            "This class subject still has active teacher assignments or student registrations, "
            "so it cannot be retired. Please remove those first."
        )

    class_subject.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_SUBJECT_RETIRED",
        resource_type="ClassSubject",
        resource_id=class_subject.id,
        diff_payload={"deleted_at": class_subject.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This class subject could not be retired. Please try again.",
        code="CLASS_SUBJECT_RETIRE_CONFLICT",
    )
    await db.refresh(class_subject)
    return class_subject


# --------------------------------------------------------------------------
# Teacher Assignments
# --------------------------------------------------------------------------


async def list_teacher_assignments(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    current_user: User,
    *,
    page: int,
    page_size: int,
    include_inactive: bool,
) -> tuple[list[TeacherAssignment], PageMeta]:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(db, current_user, class_subject, "teachers:assign")
    stmt = select(TeacherAssignment).where(
        TeacherAssignment.school_id == school_id,
        TeacherAssignment.class_subject_id == class_subject_id,
    )
    if not include_inactive:
        stmt = stmt.where(TeacherAssignment.is_active.is_(True))
    stmt = stmt.order_by(TeacherAssignment.start_date.desc())
    return await paginate(db, stmt, page=page, page_size=page_size)


async def _assign_teacher_to_class_subject(
    db: AsyncSession,
    school_id: UUID,
    class_subject: ClassSubject,
    teacher: User,
    assigned_by_id: UUID,
) -> tuple[TeacherAssignment, bool]:
    """Returns (assignment, already_active). Reuses an inactive row if one exists."""
    active_stmt = select(TeacherAssignment).where(
        TeacherAssignment.class_subject_id == class_subject.id,
        TeacherAssignment.teacher_id == teacher.id,
        TeacherAssignment.is_active.is_(True),
    )
    active = (await db.execute(active_stmt)).scalar_one_or_none()
    if active:
        return active, True

    inactive_stmt = (
        select(TeacherAssignment)
        .where(
            TeacherAssignment.class_subject_id == class_subject.id,
            TeacherAssignment.teacher_id == teacher.id,
            TeacherAssignment.is_active.is_(False),
        )
        .order_by(TeacherAssignment.created_at.desc())
        .limit(1)
    )
    inactive = (await db.execute(inactive_stmt)).scalar_one_or_none()
    if inactive:
        inactive.is_active = True
        inactive.end_date = None
        inactive.start_date = date.today()
        inactive.assigned_by_id = assigned_by_id
        await db.flush()
        return inactive, False

    assignment = TeacherAssignment(
        school_id=school_id,
        teacher_id=teacher.id,
        class_subject_id=class_subject.id,
        assigned_by_id=assigned_by_id,
    )
    db.add(assignment)
    await db.flush()
    return assignment, False


async def create_teacher_assignment(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    teacher_id: UUID,
    assigned_by_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> TeacherAssignment:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(db, current_user, class_subject, "teachers:assign")
    teacher = await _validate_teacher(db, school_id, teacher_id)

    assignment, already_active = await _assign_teacher_to_class_subject(
        db, school_id, class_subject, teacher, assigned_by_id
    )
    if already_active:
        raise ConflictException(
            message="This teacher is already assigned to this class subject.",
            code="TEACHER_ASSIGNMENT_CONFLICT",
        )

    record_audit_log(
        db,
        audit,
        action="TEACHER_ASSIGNED",
        resource_type="TeacherAssignment",
        resource_id=assignment.id,
        diff_payload={
            "after": {"teacher_id": str(teacher.id), "class_subject_id": str(class_subject.id)}
        },
    )
    await _commit_or_conflict(
        db,
        message="This teacher could not be assigned to this class subject.",
        code="TEACHER_ASSIGNMENT_CONFLICT",
    )
    await db.refresh(assignment)
    return assignment


async def deactivate_teacher_assignment(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
    assignment_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> TeacherAssignment:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    await _require_class_subject_scope(db, current_user, class_subject, "teachers:assign")

    stmt = select(TeacherAssignment).where(
        TeacherAssignment.id == assignment_id,
        TeacherAssignment.class_subject_id == class_subject_id,
        TeacherAssignment.school_id == school_id,
        TeacherAssignment.is_active.is_(True),
    )
    assignment = (await db.execute(stmt)).scalar_one_or_none()
    if not assignment:
        raise ResourceNotFoundException("teacher assignment", assignment_id)

    assignment.is_active = False
    assignment.end_date = date.today()
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="TEACHER_UNASSIGNED",
        resource_type="TeacherAssignment",
        resource_id=assignment.id,
        diff_payload={"after": {"is_active": False, "end_date": str(assignment.end_date)}},
    )
    await _commit_or_conflict(
        db,
        message="This teacher assignment could not be removed. Please try again.",
        code="TEACHER_ASSIGNMENT_CONFLICT",
    )
    await db.refresh(assignment)
    return assignment


async def bulk_assign_teacher(
    db: AsyncSession,
    school_id: UUID,
    req: TeacherAssignmentBulkCreateRequest,
    assigned_by_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> tuple[list[TeacherAssignment], list[TeacherAssignmentBulkSkip]]:
    offering = await _get_offering(db, school_id, req.subject_offering_id)
    teacher = await _validate_teacher(db, school_id, req.teacher_id)

    assigned: list[TeacherAssignment] = []
    skipped: list[TeacherAssignmentBulkSkip] = []

    for class_group_id in req.class_group_ids:
        try:
            class_group = await _get_active_class_group(db, school_id, class_group_id)
        except ResourceNotFoundException:
            skipped.append(
                TeacherAssignmentBulkSkip(
                    class_group_id=class_group_id,
                    reason="This class group could not be found in your school.",
                )
            )
            continue
        if class_group.academic_session_id != offering.academic_session_id:
            skipped.append(
                TeacherAssignmentBulkSkip(
                    class_group_id=class_group_id,
                    reason="This class group does not belong to the same academic session as the subject offering.",
                )
            )
            continue
        try:
            await require_scoped_permission(
                db,
                current_user,
                "teachers:assign",
                department_id=class_group.department_id,
                academic_level_id=class_group.academic_level_id,
                class_group_id=class_group.id,
            )
        except InsufficientPermissionException:
            skipped.append(
                TeacherAssignmentBulkSkip(
                    class_group_id=class_group_id,
                    reason="You don't have permission to assign teachers for this class group.",
                )
            )
            continue

        class_subject = await get_or_create_class_subject(db, school_id, offering, class_group)
        assignment, already_active = await _assign_teacher_to_class_subject(
            db, school_id, class_subject, teacher, assigned_by_id
        )
        if already_active:
            skipped.append(
                TeacherAssignmentBulkSkip(
                    class_group_id=class_group_id,
                    reason="This teacher is already assigned to this class subject.",
                )
            )
            continue
        assigned.append(assignment)

    record_audit_log(
        db,
        audit,
        action="TEACHER_BULK_ASSIGNED",
        resource_type="TeacherAssignment",
        resource_id=teacher.id,
        diff_payload={
            "after": {
                "teacher_id": str(teacher.id),
                "subject_offering_id": str(offering.id),
                "assigned_class_group_ids": [str(a.class_subject_id) for a in assigned],
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This bulk teacher assignment could not be saved. Please try again.",
        code="TEACHER_ASSIGNMENT_CONFLICT",
    )
    for assignment in assigned:
        await db.refresh(assignment)
    return assigned, skipped


# --------------------------------------------------------------------------
# Student Subject Registrations
# --------------------------------------------------------------------------



async def is_teacher_assigned_to_class_subject(
    db: AsyncSession,
    school_id: UUID,
    teacher_id: UUID,
    class_subject_id: UUID,
) -> bool:
    stmt = select(TeacherAssignment.id).where(
        TeacherAssignment.school_id == school_id,
        TeacherAssignment.teacher_id == teacher_id,
        TeacherAssignment.class_subject_id == class_subject_id,
        TeacherAssignment.is_active.is_(True),
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def get_class_subject_with_context(
    db: AsyncSession,
    school_id: UUID,
    class_subject_id: UUID,
) -> tuple[ClassSubject, SubjectOffering, Subject]:
    class_subject = await _get_class_subject(db, school_id, class_subject_id)
    offering_stmt = select(SubjectOffering).where(
        SubjectOffering.id == class_subject.subject_offering_id
    )
    offering = (await db.execute(offering_stmt)).scalar_one()
    subject_stmt = select(Subject).where(Subject.id == offering.subject_id)
    subject = (await db.execute(subject_stmt)).scalar_one()
    return class_subject, offering, subject


async def list_my_teaching_assignments(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    academic_session_id: UUID | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[MyTeachingAssignmentResponse], PageMeta]:
    base_stmt = (
        select(TeacherAssignment, ClassSubject, ClassGroup, Subject)
        .join(ClassSubject, ClassSubject.id == TeacherAssignment.class_subject_id)
        .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
        .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
        .join(Subject, Subject.id == SubjectOffering.subject_id)
        .where(
            TeacherAssignment.school_id == school_id,
            TeacherAssignment.teacher_id == current_user.id,
            TeacherAssignment.is_active.is_(True),
            TeacherAssignment.deleted_at.is_(None),
            ClassSubject.deleted_at.is_(None),
            ClassGroup.deleted_at.is_(None),
            SubjectOffering.deleted_at.is_(None),
            Subject.deleted_at.is_(None),
        )
    )
    if academic_session_id is not None:
        base_stmt = base_stmt.where(ClassGroup.academic_session_id == academic_session_id)

    total_stmt = select(func.count()).select_from(base_stmt.subquery())
    total = int((await db.execute(total_stmt)).scalar_one() or 0)
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 0

    rows = (
        await db.execute(
            base_stmt.order_by(ClassGroup.display_name.asc(), Subject.name.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()

    items = [
        MyTeachingAssignmentResponse(
            assignment_id=assignment.id,
            class_subject_id=class_subject.id,
            class_group_id=class_group.id,
            class_group_name=class_group.display_name,
            academic_session_id=class_group.academic_session_id,
            subject_id=subject.id,
            subject_name=subject.name,
            subject_code=subject.code,
            is_elective=subject.is_elective,
            is_trade_subject=subject.is_trade_subject,
            start_date=assignment.start_date,
        )
        for assignment, class_subject, class_group, subject in rows
    ]
    return items, PageMeta(
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


async def list_class_group_subjects(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    current_user: User,
) -> list[ClassGroupSubjectItem]:
    class_group = await _get_active_class_group(db, school_id, class_group_id)

    if class_group.class_teacher_id != current_user.id:
        allowed = False
        for perm_code in ("subjects:manage", "teachers:assign", "structure:manage"):
            try:
                await require_scoped_permission(
                    db,
                    current_user,
                    perm_code,
                    department_id=class_group.department_id,
                    academic_level_id=class_group.academic_level_id,
                    class_group_id=class_group.id,
                )
                allowed = True
                break
            except InsufficientPermissionException:
                continue
        if not allowed:
            raise InsufficientPermissionException("subjects:manage")

    cs_rows = (
        await db.execute(
            select(ClassSubject, SubjectOffering, Subject)
            .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                ClassSubject.school_id == school_id,
                ClassSubject.class_group_id == class_group.id,
                ClassSubject.deleted_at.is_(None),
                SubjectOffering.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
            )
            .order_by(Subject.name.asc())
        )
    ).all()

    cs_ids = [cs.id for cs, _, _ in cs_rows]
    teachers_by_cs: dict[UUID, list[ClassSubjectTeacherSummary]] = {}
    if cs_ids:
        ta_rows = (
            await db.execute(
                select(TeacherAssignment, User)
                .join(User, User.id == TeacherAssignment.teacher_id)
                .where(
                    TeacherAssignment.school_id == school_id,
                    TeacherAssignment.class_subject_id.in_(cs_ids),
                    TeacherAssignment.is_active.is_(True),
                    TeacherAssignment.deleted_at.is_(None),
                )
                .order_by(User.first_name.asc(), User.last_name.asc())
            )
        ).all()
        for assignment, teacher in ta_rows:
            teachers_by_cs.setdefault(assignment.class_subject_id, []).append(
                ClassSubjectTeacherSummary(
                    assignment_id=assignment.id,
                    teacher_id=teacher.id,
                    first_name=teacher.first_name,
                    last_name=teacher.last_name,
                    email=teacher.email,
                    start_date=assignment.start_date,
                )
            )

    return [
        ClassGroupSubjectItem(
            class_subject_id=cs.id,
            subject_offering_id=offering.id,
            subject_id=subject.id,
            subject_name=subject.name,
            subject_code=subject.code,
            is_elective=subject.is_elective,
            is_trade_subject=subject.is_trade_subject,
            teachers=teachers_by_cs.get(cs.id, []),
        )
        for cs, offering, subject in cs_rows
    ]


# --------------------------------------------------------------------------
# Teacher Subject Qualifications ("this teacher takes this subject", level/
# class-independent -- distinct from TeacherAssignment). Set once per teacher
# from the Staff page; used to soft-filter (prioritize, never hide) the
# teacher pool offered when assigning a subject teacher to a class arm.
# --------------------------------------------------------------------------


