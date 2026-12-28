"""Class group CRUD, enrichment, and scoped access services."""

from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import build_scope_filter, get_permission_scope, require_scoped_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    ClassArm,
    ClassGroup,
    Department,
)
from app.modules.academic_structure.schemas import (
    ClassGroupCreateRequest,
    ClassGroupListSummary,
    ClassGroupUpdateRequest,
)
from app.modules.academic_structure.services.helpers import (
    _build_class_group_name,
    _class_group_enrollment_count,
    _commit_or_conflict,
    _ensure_class_group_available,
    _get_arm,
    _get_class_group,
    _get_department,
    _get_level,
    _get_session,
    _validate_class_teacher,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment
from app.modules.subjects.models import ClassSubject, TeacherAssignment

CLASS_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}

def _class_group_query(
    school_id: UUID,
    *,
    session_id: UUID | None,
    level_id: UUID | None,
    department_id: UUID | None,
    include_retired: bool,
    has_class_teacher: bool | None = None,
) -> Select[tuple[ClassGroup]]:
    stmt = select(ClassGroup).where(ClassGroup.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(ClassGroup.deleted_at.is_(None))
    if session_id is not None:
        stmt = stmt.where(ClassGroup.academic_session_id == session_id)
    if level_id is not None:
        stmt = stmt.where(ClassGroup.academic_level_id == level_id)
    if department_id is not None:
        stmt = stmt.where(ClassGroup.department_id == department_id)
    if has_class_teacher is True:
        stmt = stmt.where(ClassGroup.class_teacher_id.is_not(None))
    elif has_class_teacher is False:
        stmt = stmt.where(ClassGroup.class_teacher_id.is_(None))
    return stmt.order_by(ClassGroup.display_name.asc())


async def _enrich_class_groups(db: AsyncSession, school_id: UUID, items: list[ClassGroup]) -> None:
    if not items:
        return

    cg_ids = [cg.id for cg in items]
    teacher_ids = [cg.class_teacher_id for cg in items if cg.class_teacher_id is not None]
    session_ids = list({cg.academic_session_id for cg in items})
    level_ids = list({cg.academic_level_id for cg in items})
    dept_ids = list({cg.department_id for cg in items if cg.department_id is not None})
    arm_ids = list({cg.class_arm_id for cg in items})

    teacher_map: dict[UUID, str] = {}
    if teacher_ids:
        teacher_rows = (
            await db.execute(
                select(User.id, User.first_name, User.last_name).where(User.id.in_(teacher_ids))
            )
        ).all()
        teacher_map = {uid: f"{fname} {lname}".strip() for uid, fname, lname in teacher_rows}

    session_map = dict(
        (
            await db.execute(
                select(AcademicSession.id, AcademicSession.name).where(
                    AcademicSession.id.in_(session_ids)
                )
            )
        ).all()
    )
    level_map = dict(
        (
            await db.execute(
                select(AcademicLevel.id, AcademicLevel.name).where(AcademicLevel.id.in_(level_ids))
            )
        ).all()
    )
    dept_map: dict[UUID, str] = {}
    if dept_ids:
        dept_map = dict(
            (
                await db.execute(
                    select(Department.id, Department.name).where(Department.id.in_(dept_ids))
                )
            ).all()
        )
    arm_map = dict(
        (await db.execute(select(ClassArm.id, ClassArm.name).where(ClassArm.id.in_(arm_ids)))).all()
    )

    count_rows = (
        await db.execute(
            select(StudentEnrollment.class_group_id, func.count())
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.enrollment_status == "ENROLLED",
                StudentEnrollment.deleted_at.is_(None),
            )
            .group_by(StudentEnrollment.class_group_id)
        )
    ).all()
    count_map = {cg_id: cnt for cg_id, cnt in count_rows}

    for cg in items:
        cg.class_teacher_name = (
            teacher_map.get(cg.class_teacher_id) if cg.class_teacher_id else None
        )
        cg.student_count = count_map.get(cg.id, 0)
        cg.academic_session_name = session_map.get(cg.academic_session_id)
        cg.academic_level_name = level_map.get(cg.academic_level_id)
        cg.department_name = dept_map.get(cg.department_id) if cg.department_id else None
        cg.class_arm_name = arm_map.get(cg.class_arm_id)


async def list_class_groups(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    session_id: UUID | None,
    level_id: UUID | None,
    department_id: UUID | None,
    page: int,
    page_size: int,
    include_retired: bool,
    has_class_teacher: bool | None = None,
) -> tuple[list[ClassGroup], PageMeta, ClassGroupListSummary]:


    scope = await get_permission_scope(db, current_user, "structure:manage")
    stmt = _class_group_query(
        school_id,
        session_id=session_id,
        level_id=level_id,
        department_id=department_id,
        include_retired=include_retired,
        has_class_teacher=has_class_teacher,
    )
    if scope.has_any_access:
        if not scope.unscoped:
            stmt = stmt.where(
                build_scope_filter(
                    scope,
                    department_column=ClassGroup.department_id,
                    academic_level_column=ClassGroup.academic_level_id,
                    class_group_column=ClassGroup.id,
                )
            )
    else:
        assigned_cg_ids = set(
            (
                await db.execute(
                    select(ClassSubject.class_group_id)
                    .join(TeacherAssignment, TeacherAssignment.class_subject_id == ClassSubject.id)
                    .where(
                        TeacherAssignment.school_id == school_id,
                        TeacherAssignment.teacher_id == current_user.id,
                        TeacherAssignment.is_active.is_(True),
                        TeacherAssignment.deleted_at.is_(None),
                        ClassSubject.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        form_cg_ids = set(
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
        allowed_cg_ids = assigned_cg_ids | form_cg_ids
        if not allowed_cg_ids:
            raise InsufficientPermissionException(permission_code="structure:manage")
        stmt = stmt.where(ClassGroup.id.in_(allowed_cg_ids))
    items, meta = await paginate(db, stmt, page=page, page_size=page_size)
    await _enrich_class_groups(db, school_id, items)

    summary_stmt = select(
        func.count(ClassGroup.id),
        func.count(ClassGroup.id).filter(ClassGroup.class_teacher_id.is_(None)),
    ).where(ClassGroup.school_id == school_id)
    if not include_retired:
        summary_stmt = summary_stmt.where(ClassGroup.deleted_at.is_(None))
    if session_id is not None:
        summary_stmt = summary_stmt.where(ClassGroup.academic_session_id == session_id)
    if level_id is not None:
        summary_stmt = summary_stmt.where(ClassGroup.academic_level_id == level_id)
    if department_id is not None:
        summary_stmt = summary_stmt.where(ClassGroup.department_id == department_id)
    if has_class_teacher is True:
        summary_stmt = summary_stmt.where(ClassGroup.class_teacher_id.is_not(None))
    elif has_class_teacher is False:
        summary_stmt = summary_stmt.where(ClassGroup.class_teacher_id.is_(None))
    if scope.has_any_access and not scope.unscoped:
        summary_stmt = summary_stmt.where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )
    elif not scope.has_any_access:
        summary_stmt = summary_stmt.where(ClassGroup.id.in_(allowed_cg_ids))
    total_count, without_teacher_count = (await db.execute(summary_stmt)).one()

    return (
        items,
        meta,
        ClassGroupListSummary(
            total=int(total_count or 0),
            without_class_teacher=int(without_teacher_count or 0),
        ),
    )


async def create_class_group(
    db: AsyncSession,
    school_id: UUID,
    req: ClassGroupCreateRequest,
    current_user: User,
    audit: AuditContext,
) -> ClassGroup:
    session = await _get_session(db, school_id, req.academic_session_id)
    level = await _get_level(db, school_id, req.academic_level_id)
    arm = await _get_arm(db, school_id, req.class_arm_id)

    department: Department | None = None
    if level.category in ("JUNIOR_SECONDARY", "PRIMARY") and req.department_id is not None:
        level_label = "Primary" if level.category == "PRIMARY" else "Junior secondary"
        raise ValidationException(
            f"{level_label} classes do not use a department. Please leave the department "
            "empty for this class."
        )
    if req.department_id is not None:
        department = await _get_department(db, school_id, req.department_id)

    await require_scoped_permission(
        db,
        current_user,
        "structure:manage",
        department_id=department.id if department else None,
        academic_level_id=level.id,
    )

    if req.class_teacher_id is not None:
        await _validate_class_teacher(
            db,
            school_id,
            req.class_teacher_id,
            session_id=session.id,
        )

    await _ensure_class_group_available(
        db,
        school_id,
        session_id=session.id,
        level_id=level.id,
        department_id=department.id if department else None,
        arm_id=arm.id,
    )

    display_name = (
        req.display_name.strip()
        if req.display_name
        else _build_class_group_name(level, department, arm)
    )
    class_group = ClassGroup(
        school_id=school_id,
        academic_session_id=session.id,
        academic_level_id=level.id,
        department_id=department.id if department else None,
        class_arm_id=arm.id,
        class_teacher_id=req.class_teacher_id,
        display_name=display_name,
    )
    db.add(class_group)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_GROUP_CREATED",
        resource_type="ClassGroup",
        resource_id=class_group.id,
        diff_payload={"after": {"display_name": display_name}},
    )
    await _commit_or_conflict(
        db,
        message="This class group already exists. Please edit the existing class group instead.",
        code="CLASS_GROUP_CONFLICT",
    )
    await db.refresh(class_group)
    return class_group


async def _require_class_group_scope(
    db: AsyncSession,
    current_user: User,
    class_group: ClassGroup,
    permission_code: str = "structure:manage",
) -> None:
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=class_group.department_id,
        academic_level_id=class_group.academic_level_id,
        class_group_id=class_group.id,
    )


async def get_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    current_user: User,
) -> ClassGroup:
    class_group = await _get_class_group(db, school_id, class_group_id)
    if class_group.class_teacher_id != current_user.id:
        from app.modules.subjects.models import ClassSubject, TeacherAssignment

        is_subject_teacher = (
            await db.execute(
                select(TeacherAssignment.id)
                .join(ClassSubject, ClassSubject.id == TeacherAssignment.class_subject_id)
                .where(
                    TeacherAssignment.school_id == school_id,
                    TeacherAssignment.teacher_id == current_user.id,
                    TeacherAssignment.is_active.is_(True),
                    TeacherAssignment.deleted_at.is_(None),
                    ClassSubject.class_group_id == class_group.id,
                    ClassSubject.deleted_at.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if is_subject_teacher is None:
            await _require_class_group_scope(db, current_user, class_group)
    await _enrich_class_groups(db, school_id, [class_group])
    return class_group


async def update_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    req: ClassGroupUpdateRequest,
    current_user: User,
    audit: AuditContext,
) -> ClassGroup:
    class_group = await _get_class_group(db, school_id, class_group_id)
    await _require_class_group_scope(db, current_user, class_group)
    changes = req.model_dump(exclude_unset=True)

    if "class_teacher_id" in req.model_fields_set:
        if req.class_teacher_id is not None:
            await _validate_class_teacher(
                db,
                school_id,
                req.class_teacher_id,
                session_id=class_group.academic_session_id,
                exclude_class_group_id=class_group.id,
            )
        class_group.class_teacher_id = req.class_teacher_id
    if req.display_name is not None:
        class_group.display_name = req.display_name.strip()

    if (
        "assigned_class_subject_ids" in req.model_fields_set
        and req.assigned_class_subject_ids is not None
    ):
        from app.modules.subjects.models import ClassSubject, TeacherAssignment
        from app.modules.subjects.services import _assign_teacher_to_class_subject

        requested_ids = list(dict.fromkeys(req.assigned_class_subject_ids))
        if requested_ids and class_group.class_teacher_id is None:
            raise ValidationException(
                "Please select a Class Teacher before choosing subjects for them to teach."
            )

        if class_group.class_teacher_id is not None:
            teacher_user = await db.get(User, class_group.class_teacher_id)
            if teacher_user is None or teacher_user.deleted_at is not None:
                raise ResourceNotFoundException("Teacher", str(class_group.class_teacher_id))

            arm_subjects = (
                (
                    await db.execute(
                        select(ClassSubject).where(
                            ClassSubject.school_id == school_id,
                            ClassSubject.class_group_id == class_group.id,
                            ClassSubject.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            arm_subjects_by_id = {cs.id: cs for cs in arm_subjects}
            invalid_ids = [cs_id for cs_id in requested_ids if cs_id not in arm_subjects_by_id]
            if invalid_ids:
                raise ValidationException(
                    "One or more selected subjects do not belong to this class arm."
                )

            requested_set = set(requested_ids)
            for cs_id in requested_ids:
                await _assign_teacher_to_class_subject(
                    db, school_id, arm_subjects_by_id[cs_id], teacher_user, current_user.id
                )

            unticked_ids = [cs_id for cs_id in arm_subjects_by_id if cs_id not in requested_set]
            if unticked_ids:
                existing_assignments = (
                    (
                        await db.execute(
                            select(TeacherAssignment).where(
                                TeacherAssignment.school_id == school_id,
                                TeacherAssignment.teacher_id == teacher_user.id,
                                TeacherAssignment.class_subject_id.in_(unticked_ids),
                                TeacherAssignment.is_active.is_(True),
                                TeacherAssignment.deleted_at.is_(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for assignment in existing_assignments:
                    assignment.is_active = False
                    assignment.end_date = date.today()

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_GROUP_UPDATED",
        resource_type="ClassGroup",
        resource_id=class_group.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This class group could not be saved. Please try again.",
        code="CLASS_GROUP_CONFLICT",
    )
    await db.refresh(class_group)
    return class_group


async def retire_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> ClassGroup:
    class_group = await _get_class_group(db, school_id, class_group_id)
    await _require_class_group_scope(db, current_user, class_group)
    enrollment_count = await _class_group_enrollment_count(db, class_group.id)
    if enrollment_count > 0:
        raise ValidationException(
            f"This class group still has {enrollment_count} enrolled student(s), so it cannot "
            "be retired. Please move those students to another class first."
        )

    class_group.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_GROUP_RETIRED",
        resource_type="ClassGroup",
        resource_id=class_group.id,
        diff_payload={"deleted_at": class_group.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This class group could not be retired. Please try again.",
        code="CLASS_GROUP_RETIRE_CONFLICT",
    )
    await db.refresh(class_group)
    return class_group


