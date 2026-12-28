"""Canonical subjects, school subject catalog, and subject offerings."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Select, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import build_scope_filter, get_permission_scope, require_scoped_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    Department,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.identity.models import User
from app.modules.subjects.models import (
    CanonicalSubject,
    ClassSubject,
    Subject,
    SubjectOffering,
)
from app.modules.subjects.schemas import (
    OfferingCreateRequest,
    OfferingUpdateRequest,
    SubjectCreateRequest,
    SubjectUpdateRequest,
)
from app.modules.subjects.services.helpers import (
    _commit_or_conflict,
    _ensure_canonical_subject_exists,
    _ensure_subject_code_available,
    _get_offering,
    _get_subject,
)

ASSIGNABLE_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}
AUTO_REGISTER_TRADE_SUBJECT = "TRADE_ELECTIVE"
AUTO_REGISTER_FREE_ELECTIVE = "FREE_ELECTIVE"

async def list_canonical_subjects(
    db: AsyncSession,
    *,
    level_band: str | None = None,
    is_trade_subject: bool | None = None,
    q: str | None = None,
) -> list[CanonicalSubject]:
    stmt = select(CanonicalSubject).where(
        CanonicalSubject.is_active.is_(True),
        CanonicalSubject.deleted_at.is_(None),
    )
    if level_band:
        stmt = stmt.where(CanonicalSubject.level_band == level_band.strip().upper())
    if is_trade_subject is not None:
        stmt = stmt.where(CanonicalSubject.is_trade_subject.is_(is_trade_subject))
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                CanonicalSubject.name.ilike(pattern),
                CanonicalSubject.code.ilike(pattern),
            )
        )
    stmt = stmt.order_by(
        CanonicalSubject.level_band.asc(),
        CanonicalSubject.track.asc(),
        CanonicalSubject.name.asc(),
    )
    return list((await db.execute(stmt)).scalars().all())



async def list_subjects(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[Subject], PageMeta]:
    stmt = (
        select(Subject)
        .options(selectinload(Subject.canonical_subject))
        .where(Subject.school_id == school_id)
    )
    if not include_retired:
        stmt = stmt.where(Subject.deleted_at.is_(None))
    stmt = stmt.order_by(Subject.name.asc())
    return await paginate(db, stmt, page=page, page_size=page_size)


async def create_subject(
    db: AsyncSession,
    school_id: UUID,
    req: SubjectCreateRequest,
    audit: AuditContext,
) -> Subject:
    code = req.code.strip().upper()
    await _ensure_subject_code_available(db, school_id, code)
    if req.canonical_subject_id is not None:
        await _ensure_canonical_subject_exists(db, req.canonical_subject_id)
    subject = Subject(
        school_id=school_id,
        canonical_subject_id=req.canonical_subject_id,
        name=req.name.strip(),
        code=code,
        is_elective=req.is_elective,
        is_trade_subject=req.is_trade_subject,
    )
    db.add(subject)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_CREATED",
        resource_type="Subject",
        resource_id=subject.id,
        diff_payload={"after": {"name": subject.name, "code": code}},
    )
    await _commit_or_conflict(
        db,
        message="A subject with this code already exists. Please choose another code.",
        code="SUBJECT_CODE_TAKEN",
    )
    return await _get_subject(db, school_id, subject.id)


async def bulk_create_subjects_from_canonical(
    db: AsyncSession,
    school_id: UUID,
    canonical_subject_ids: list[UUID],
    audit: AuditContext,
) -> tuple[list[Subject], list[str]]:
    unique_ids = list(dict.fromkeys(canonical_subject_ids))
    canonical_rows = list(
        (
            await db.execute(
                select(CanonicalSubject).where(
                    CanonicalSubject.id.in_(unique_ids),
                    CanonicalSubject.is_active.is_(True),
                    CanonicalSubject.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not canonical_rows:
        raise ValidationException("None of the selected standard subjects could be found.")

    canonical_by_id = {row.id: row for row in canonical_rows}
    ordered_canonicals = [canonical_by_id[cid] for cid in unique_ids if cid in canonical_by_id]

    # Serialize concurrent canonical bulk-seeding per school to avoid code/canonical races.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:lock_key))"),
        {"lock_key": f"subjects_canonical:{school_id}"},
    )

    existing_rows = (
        await db.execute(
            select(Subject.code, Subject.canonical_subject_id).where(
                Subject.school_id == school_id,
                Subject.deleted_at.is_(None),
            )
        )
    ).all()
    existing_codes = {row.code.upper() for row in existing_rows}
    existing_canonical_ids = {
        row.canonical_subject_id for row in existing_rows if row.canonical_subject_id is not None
    }

    new_subjects: list[Subject] = []
    skipped_codes: list[str] = []

    for canonical in ordered_canonicals:
        if canonical.id in existing_canonical_ids:
            skipped_codes.append(canonical.code)
            continue

        short_code = canonical.code.split("-", 1)[1] if "-" in canonical.code else canonical.code
        candidate_code = short_code[:16]
        if candidate_code in existing_codes:
            candidate_code = canonical.code[:16]
        if candidate_code in existing_codes:
            skipped_codes.append(canonical.code)
            continue

        existing_codes.add(candidate_code)
        existing_canonical_ids.add(canonical.id)
        new_subjects.append(
            Subject(
                school_id=school_id,
                canonical_subject_id=canonical.id,
                name=canonical.name,
                code=candidate_code,
                is_elective=canonical.is_elective,
                is_trade_subject=canonical.is_trade_subject,
            )
        )

    if not new_subjects:
        return [], skipped_codes

    db.add_all(new_subjects)
    await db.flush()
    created_ids = [item.id for item in new_subjects]
    record_audit_log(
        db,
        audit,
        action="SUBJECTS_BULK_SEEDED_FROM_CANONICAL",
        resource_type="Subject",
        resource_id=created_ids[0],
        diff_payload={"created_count": len(created_ids), "skipped_codes": skipped_codes},
    )
    await _commit_or_conflict(
        db,
        message="Some selected subjects could not be added because their codes already exist.",
        code="SUBJECT_CODE_TAKEN",
    )

    loaded = list(
        (
            await db.execute(
                select(Subject)
                .options(selectinload(Subject.canonical_subject))
                .where(Subject.id.in_(created_ids))
                .order_by(Subject.name.asc())
            )
        )
        .scalars()
        .all()
    )
    return loaded, skipped_codes


async def get_subject(db: AsyncSession, school_id: UUID, subject_id: UUID) -> Subject:
    return await _get_subject(db, school_id, subject_id)


async def update_subject(
    db: AsyncSession,
    school_id: UUID,
    subject_id: UUID,
    req: SubjectUpdateRequest,
    audit: AuditContext,
) -> Subject:
    subject = await _get_subject(db, school_id, subject_id)
    changes = req.model_dump(exclude_unset=True)

    if req.code is not None:
        code = req.code.strip().upper()
        await _ensure_subject_code_available(db, school_id, code, exclude_id=subject.id)
        subject.code = code
    if req.name is not None:
        subject.name = req.name.strip()
    if req.is_elective is not None:
        subject.is_elective = req.is_elective
    if req.is_trade_subject is not None:
        subject.is_trade_subject = req.is_trade_subject
    if "canonical_subject_id" in changes:
        if req.canonical_subject_id is not None:
            await _ensure_canonical_subject_exists(db, req.canonical_subject_id)
        subject.canonical_subject_id = req.canonical_subject_id

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_UPDATED",
        resource_type="Subject",
        resource_id=subject.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This subject could not be saved because its code conflicts with another subject.",
        code="SUBJECT_CODE_TAKEN",
    )
    return await _get_subject(db, school_id, subject.id)


async def retire_subject(
    db: AsyncSession,
    school_id: UUID,
    subject_id: UUID,
    audit: AuditContext,
) -> Subject:
    subject = await _get_subject(db, school_id, subject_id)
    subject.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_RETIRED",
        resource_type="Subject",
        resource_id=subject.id,
        diff_payload={"deleted_at": subject.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This subject could not be retired. Please try again.",
        code="SUBJECT_RETIRE_CONFLICT",
    )
    await db.refresh(subject)
    return subject


# --------------------------------------------------------------------------
# Subject Offerings
# --------------------------------------------------------------------------


def _offering_query(
    school_id: UUID,
    *,
    subject_id: UUID | None,
    academic_session_id: UUID | None,
    academic_level_id: UUID | None,
    include_retired: bool,
) -> Select[tuple[SubjectOffering]]:
    stmt = select(SubjectOffering).where(SubjectOffering.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(SubjectOffering.deleted_at.is_(None))
    if subject_id is not None:
        stmt = stmt.where(SubjectOffering.subject_id == subject_id)
    if academic_session_id is not None:
        stmt = stmt.where(SubjectOffering.academic_session_id == academic_session_id)
    if academic_level_id is not None:
        stmt = stmt.where(SubjectOffering.academic_level_id == academic_level_id)
    return stmt.order_by(SubjectOffering.created_at.desc(), SubjectOffering.id.desc())


async def list_offerings(
    db: AsyncSession,
    school_id: UUID,
    current_user: User,
    *,
    subject_id: UUID | None,
    academic_session_id: UUID | None,
    academic_level_id: UUID | None,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[SubjectOffering], PageMeta]:
    scope = await get_permission_scope(db, current_user, "subjects:manage")
    if not scope.has_any_access:
        raise InsufficientPermissionException(permission_code="subjects:manage")

    stmt = _offering_query(
        school_id,
        subject_id=subject_id,
        academic_session_id=academic_session_id,
        academic_level_id=academic_level_id,
        include_retired=include_retired,
    )
    if not scope.unscoped:
        stmt = stmt.where(
            build_scope_filter(
                scope,
                department_column=SubjectOffering.department_id,
                academic_level_column=SubjectOffering.academic_level_id,
            )
        )
    items, meta = await paginate(db, stmt, page=page, page_size=page_size)
    if items:
        subj_ids = list({o.subject_id for o in items})
        level_ids = list({o.academic_level_id for o in items})
        dept_ids = list({o.department_id for o in items if o.department_id is not None})

        subj_map = {
            sid: (name, code)
            for sid, name, code in (
                await db.execute(
                    select(Subject.id, Subject.name, Subject.code).where(Subject.id.in_(subj_ids))
                )
            ).all()
        }
        level_map = dict(
            (
                await db.execute(
                    select(AcademicLevel.id, AcademicLevel.name).where(
                        AcademicLevel.id.in_(level_ids)
                    )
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
        for o in items:
            s_info = subj_map.get(o.subject_id)
            if s_info:
                o.subject_name, o.subject_code = s_info
            o.academic_level_name = level_map.get(o.academic_level_id)
            o.department_name = dept_map.get(o.department_id) if o.department_id else None
    return items, meta


async def _validate_offering_department(
    db: AsyncSession,
    school_id: UUID,
    level: AcademicLevel,
    department_id: UUID | None,
) -> Department | None:
    if department_id is None:
        return None
    if level.category in ("JUNIOR_SECONDARY", "PRIMARY"):
        level_label = "Primary" if level.category == "PRIMARY" else "Junior secondary"
        raise ValidationException(
            f"{level_label} subject offerings do not use a department. Please leave the "
            "department empty for this offering."
        )
    stmt = select(Department).where(
        Department.id == department_id,
        Department.school_id == school_id,
        Department.deleted_at.is_(None),
    )
    department = (await db.execute(stmt)).scalar_one_or_none()
    if not department:
        raise ResourceNotFoundException("department", department_id)
    return department


async def _validate_offering_scope_exclusivity(
    db: AsyncSession,
    school_id: UUID,
    subject_id: UUID,
    session_id: UUID,
    level_id: UUID,
    department_id: UUID | None,
    exclude_offering_id: UUID | None = None,
) -> None:
    """Prevent mixing a General (department=NULL) offering with department-specific ones."""
    stmt = select(SubjectOffering).where(
        SubjectOffering.school_id == school_id,
        SubjectOffering.subject_id == subject_id,
        SubjectOffering.academic_session_id == session_id,
        SubjectOffering.academic_level_id == level_id,
        SubjectOffering.deleted_at.is_(None),
    )
    if exclude_offering_id is not None:
        stmt = stmt.where(SubjectOffering.id != exclude_offering_id)
    existing = (await db.execute(stmt)).scalars().all()
    if department_id is None and any(o.department_id is not None for o in existing):
        raise ValidationException(
            "This subject already has department-specific offerings for this level. "
            "Please retire them before creating a General offering."
        )
    if department_id is not None and any(o.department_id is None for o in existing):
        raise ValidationException(
            "This subject is already offered as General (all departments) for this level, "
            "so separate department offerings are not needed."
        )


async def create_offering(
    db: AsyncSession,
    school_id: UUID,
    req: OfferingCreateRequest,
    current_user: User,
    audit: AuditContext,
) -> SubjectOffering:
    subject = await _get_subject(db, school_id, req.subject_id)

    session_stmt = select(AcademicSession).where(
        AcademicSession.id == req.academic_session_id,
        AcademicSession.school_id == school_id,
        AcademicSession.deleted_at.is_(None),
    )
    session = (await db.execute(session_stmt)).scalar_one_or_none()
    if not session:
        raise ResourceNotFoundException("academic session", req.academic_session_id)

    level_stmt = select(AcademicLevel).where(
        AcademicLevel.id == req.academic_level_id,
        AcademicLevel.school_id == school_id,
        AcademicLevel.deleted_at.is_(None),
    )
    level = (await db.execute(level_stmt)).scalar_one_or_none()
    if not level:
        raise ResourceNotFoundException("academic level", req.academic_level_id)

    department = await _validate_offering_department(db, school_id, level, req.department_id)
    await _validate_offering_scope_exclusivity(
        db,
        school_id,
        subject.id,
        session.id,
        level.id,
        department.id if department else None,
    )
    await require_scoped_permission(
        db,
        current_user,
        "subjects:manage",
        department_id=department.id if department else None,
        academic_level_id=level.id,
    )

    offering = SubjectOffering(
        school_id=school_id,
        subject_id=subject.id,
        academic_session_id=session.id,
        academic_level_id=level.id,
        department_id=department.id if department else None,
    )
    db.add(offering)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_OFFERING_CREATED",
        resource_type="SubjectOffering",
        resource_id=offering.id,
        diff_payload={
            "after": {
                "subject_id": str(subject.id),
                "academic_session_id": str(session.id),
                "academic_level_id": str(level.id),
                "department_id": str(department.id) if department else None,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "This subject offering already exists for the selected session, level, and "
            "department. Please edit the existing offering instead."
        ),
        code="OFFERING_CONFLICT",
    )
    await db.refresh(offering)
    return offering


async def get_offering(
    db: AsyncSession, school_id: UUID, offering_id: UUID, current_user: User
) -> SubjectOffering:
    offering = await _get_offering(db, school_id, offering_id)
    await require_scoped_permission(
        db,
        current_user,
        "subjects:manage",
        department_id=offering.department_id,
        academic_level_id=offering.academic_level_id,
    )
    return offering


async def update_offering(
    db: AsyncSession,
    school_id: UUID,
    offering_id: UUID,
    req: OfferingUpdateRequest,
    current_user: User,
    audit: AuditContext,
) -> SubjectOffering:
    offering = await _get_offering(db, school_id, offering_id)
    await require_scoped_permission(
        db,
        current_user,
        "subjects:manage",
        department_id=offering.department_id,
        academic_level_id=offering.academic_level_id,
    )

    active_links = await db.execute(
        select(func.count()).where(
            ClassSubject.subject_offering_id == offering.id,
            ClassSubject.deleted_at.is_(None),
        )
    )
    if active_links.scalar_one() > 0:
        raise ValidationException(
            "This offering is already linked to one or more class groups, so its department "
            "cannot be changed. Please retire the offering and create a new one instead."
        )

    level_stmt = select(AcademicLevel).where(AcademicLevel.id == offering.academic_level_id)
    level = (await db.execute(level_stmt)).scalar_one()

    department = await _validate_offering_department(db, school_id, level, req.department_id)
    await _validate_offering_scope_exclusivity(
        db,
        school_id,
        offering.subject_id,
        offering.academic_session_id,
        offering.academic_level_id,
        department.id if department else None,
        exclude_offering_id=offering.id,
    )

    changes = req.model_dump(exclude_unset=True)
    offering.department_id = department.id if department else None

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_OFFERING_UPDATED",
        resource_type="SubjectOffering",
        resource_id=offering.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This offering could not be saved because it conflicts with another offering.",
        code="OFFERING_CONFLICT",
    )
    await db.refresh(offering)
    return offering


async def retire_offering(
    db: AsyncSession,
    school_id: UUID,
    offering_id: UUID,
    current_user: User,
    audit: AuditContext,
) -> SubjectOffering:
    offering = await _get_offering(db, school_id, offering_id)
    await require_scoped_permission(
        db,
        current_user,
        "subjects:manage",
        department_id=offering.department_id,
        academic_level_id=offering.academic_level_id,
    )
    offering.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SUBJECT_OFFERING_RETIRED",
        resource_type="SubjectOffering",
        resource_id=offering.id,
        diff_payload={"deleted_at": offering.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This offering could not be retired. Please try again.",
        code="OFFERING_RETIRE_CONFLICT",
    )
    await db.refresh(offering)
    return offering


# --------------------------------------------------------------------------
# Class Subjects
# --------------------------------------------------------------------------


