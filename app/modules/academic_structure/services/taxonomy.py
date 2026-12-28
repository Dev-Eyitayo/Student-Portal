"""Academic levels, departments, and class arms CRUD services."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    ClassArm,
    ClassGroup,
    Department,
)
from app.modules.academic_structure.schemas import (
    ArmCreateRequest,
    ArmUpdateRequest,
    DepartmentCreateRequest,
    DepartmentUpdateRequest,
    LevelCreateRequest,
    LevelUpdateRequest,
)
from app.modules.academic_structure.services.helpers import (
    _commit_or_conflict,
    _ensure_arm_name_available,
    _ensure_department_code_available,
    _ensure_level_fields_available,
    _get_arm,
    _get_department,
    _get_level,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.subjects.models import SubjectOffering

CLASS_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}

async def list_levels(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[AcademicLevel], PageMeta]:
    stmt = select(AcademicLevel).where(AcademicLevel.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(AcademicLevel.deleted_at.is_(None))
    stmt = stmt.order_by(AcademicLevel.level_order.asc())
    return await paginate(db, stmt, page=page, page_size=page_size)


async def create_level(
    db: AsyncSession,
    school_id: UUID,
    req: LevelCreateRequest,
    audit: AuditContext,
) -> AcademicLevel:
    code = req.code.strip().upper()
    await _ensure_level_fields_available(
        db,
        school_id,
        code=code,
        level_order=req.level_order,
    )
    level = AcademicLevel(
        school_id=school_id,
        name=req.name.strip(),
        code=code,
        level_order=req.level_order,
        category=req.category.value,
    )
    db.add(level)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_LEVEL_CREATED",
        resource_type="AcademicLevel",
        resource_id=level.id,
        diff_payload={"after": {"name": level.name, "code": code, "ordering": level.level_order}},
    )
    await _commit_or_conflict(
        db,
        message="A class level with this code or position already exists. Please adjust the details.",
        code="LEVEL_CONFLICT",
    )
    await db.refresh(level)
    return level


async def get_level(db: AsyncSession, school_id: UUID, level_id: UUID) -> AcademicLevel:
    return await _get_level(db, school_id, level_id)


async def update_level(
    db: AsyncSession,
    school_id: UUID,
    level_id: UUID,
    req: LevelUpdateRequest,
    audit: AuditContext,
) -> AcademicLevel:
    level = await _get_level(db, school_id, level_id)
    changes = req.model_dump(exclude_unset=True)
    code = req.code.strip().upper() if req.code is not None else None
    await _ensure_level_fields_available(
        db,
        school_id,
        code=code,
        level_order=req.level_order,
        exclude_id=level.id,
    )

    if req.name is not None:
        level.name = req.name.strip()
    if code is not None:
        level.code = code
    if req.level_order is not None:
        level.level_order = req.level_order
    if req.category is not None:
        if req.category.value in ("PRIMARY", "JUNIOR_SECONDARY"):
            has_dept_group = (
                await db.execute(
                    select(ClassGroup.id).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.academic_level_id == level.id,
                        ClassGroup.department_id.is_not(None),
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            has_dept_offering = (
                await db.execute(
                    select(SubjectOffering.id).where(
                        SubjectOffering.school_id == school_id,
                        SubjectOffering.academic_level_id == level.id,
                        SubjectOffering.department_id.is_not(None),
                        SubjectOffering.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if has_dept_group is not None or has_dept_offering is not None:
                level_label = "Primary" if req.category.value == "PRIMARY" else "Junior secondary"
                raise ValidationException(
                    f"{level_label} levels cannot use departments, and this level already has "
                    "classes or subject offerings assigned to a department."
                )
        level.category = req.category.value

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_LEVEL_UPDATED",
        resource_type="AcademicLevel",
        resource_id=level.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This class level could not be saved because its details conflict with another level.",
        code="LEVEL_CONFLICT",
    )
    await db.refresh(level)
    return level


async def retire_level(
    db: AsyncSession,
    school_id: UUID,
    level_id: UUID,
    audit: AuditContext,
) -> AcademicLevel:
    level = await _get_level(db, school_id, level_id)
    level.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_LEVEL_RETIRED",
        resource_type="AcademicLevel",
        resource_id=level.id,
        diff_payload={"deleted_at": level.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This class level could not be retired. Please try again.",
        code="LEVEL_RETIRE_CONFLICT",
    )
    await db.refresh(level)
    return level


async def list_departments(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[Department], PageMeta]:
    stmt = select(Department).where(Department.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(Department.deleted_at.is_(None))
    stmt = stmt.order_by(Department.name.asc())
    return await paginate(db, stmt, page=page, page_size=page_size)


async def create_department(
    db: AsyncSession,
    school_id: UUID,
    req: DepartmentCreateRequest,
    audit: AuditContext,
) -> Department:
    code = req.code.strip().upper()
    await _ensure_department_code_available(db, school_id, code)
    department = Department(
        school_id=school_id,
        name=req.name.strip(),
        code=code,
    )
    db.add(department)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="DEPARTMENT_CREATED",
        resource_type="Department",
        resource_id=department.id,
        diff_payload={"after": {"name": department.name, "code": code}},
    )
    await _commit_or_conflict(
        db,
        message="A department with this code already exists. Please choose another code.",
        code="DEPARTMENT_CONFLICT",
    )
    await db.refresh(department)
    return department


async def get_department(
    db: AsyncSession,
    school_id: UUID,
    department_id: UUID,
) -> Department:
    return await _get_department(db, school_id, department_id)


async def update_department(
    db: AsyncSession,
    school_id: UUID,
    department_id: UUID,
    req: DepartmentUpdateRequest,
    audit: AuditContext,
) -> Department:
    department = await _get_department(db, school_id, department_id)
    changes = req.model_dump(exclude_unset=True)
    code = req.code.strip().upper() if req.code is not None else None
    if code is not None:
        await _ensure_department_code_available(
            db,
            school_id,
            code,
            exclude_id=department.id,
        )
    if req.name is not None:
        department.name = req.name.strip()
    if code is not None:
        department.code = code

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="DEPARTMENT_UPDATED",
        resource_type="Department",
        resource_id=department.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This department could not be saved because its details conflict with another department.",
        code="DEPARTMENT_CONFLICT",
    )
    await db.refresh(department)
    return department


async def retire_department(
    db: AsyncSession,
    school_id: UUID,
    department_id: UUID,
    audit: AuditContext,
) -> Department:
    department = await _get_department(db, school_id, department_id)
    department.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="DEPARTMENT_RETIRED",
        resource_type="Department",
        resource_id=department.id,
        diff_payload={"deleted_at": department.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This department could not be retired. Please try again.",
        code="DEPARTMENT_RETIRE_CONFLICT",
    )
    await db.refresh(department)
    return department


async def list_arms(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[ClassArm], PageMeta]:
    stmt = select(ClassArm).where(ClassArm.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(ClassArm.deleted_at.is_(None))
    stmt = stmt.order_by(ClassArm.name.asc())
    return await paginate(db, stmt, page=page, page_size=page_size)


async def create_arm(
    db: AsyncSession,
    school_id: UUID,
    req: ArmCreateRequest,
    audit: AuditContext,
) -> ClassArm:
    name = req.name.strip()
    await _ensure_arm_name_available(db, school_id, name)
    arm = ClassArm(school_id=school_id, name=name)
    db.add(arm)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_ARM_CREATED",
        resource_type="ClassArm",
        resource_id=arm.id,
        diff_payload={"after": {"name": name}},
    )
    await _commit_or_conflict(
        db,
        message="A class arm with this name already exists. Please choose another name.",
        code="ARM_CONFLICT",
    )
    await db.refresh(arm)
    return arm


async def get_arm(db: AsyncSession, school_id: UUID, arm_id: UUID) -> ClassArm:
    return await _get_arm(db, school_id, arm_id)


async def update_arm(
    db: AsyncSession,
    school_id: UUID,
    arm_id: UUID,
    req: ArmUpdateRequest,
    audit: AuditContext,
) -> ClassArm:
    arm = await _get_arm(db, school_id, arm_id)
    changes = req.model_dump(exclude_unset=True)
    if req.name is not None:
        name = req.name.strip()
        await _ensure_arm_name_available(db, school_id, name, exclude_id=arm.id)
        arm.name = name

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_ARM_UPDATED",
        resource_type="ClassArm",
        resource_id=arm.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This class arm could not be saved because its name conflicts with another arm.",
        code="ARM_CONFLICT",
    )
    await db.refresh(arm)
    return arm


async def retire_arm(
    db: AsyncSession,
    school_id: UUID,
    arm_id: UUID,
    audit: AuditContext,
) -> ClassArm:
    arm = await _get_arm(db, school_id, arm_id)
    arm.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="CLASS_ARM_RETIRED",
        resource_type="ClassArm",
        resource_id=arm.id,
        diff_payload={"deleted_at": arm.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This class arm could not be retired. Please try again.",
        code="ARM_RETIRE_CONFLICT",
    )
    await db.refresh(arm)
    return arm


