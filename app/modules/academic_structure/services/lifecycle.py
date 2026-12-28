"""Structure templates, session rollover, and class group promotion services."""

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import require_scoped_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    ClassArm,
    ClassGroup,
    Department,
)
from app.modules.academic_structure.schemas import (
    ClassGroupPromoteRequest,
    ClassGroupPromoteResponse,
    SessionRolloverRequest,
    SessionRolloverResponse,
    StructureTemplateApplyRequest,
    StructureTemplateApplyResponse,
    StructureTemplateType,
)
from app.modules.academic_structure.services.helpers import (
    _commit_or_conflict,
    _ensure_session_name_available,
    _get_class_group,
    _get_level,
    _get_session,
    _unset_current_sessions,
)
from app.modules.academic_structure.templates import (
    COMBINED_STRUCTURE_TEMPLATE_ID,
    PRIMARY_STRUCTURE_TEMPLATE_ID,
    SECONDARY_STRUCTURE_TEMPLATE_ID,
    get_structure_template_preview,
)
from app.modules.assessments.services import (
    seed_assessment_definitions_for_class_subject,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment
from app.modules.subjects.models import ClassSubject, Subject, SubjectOffering, TeacherAssignment
from app.modules.subjects.services import (
    backfill_compulsory_registrations_for_class_group,
    get_or_create_class_subject_with_status,
)

CLASS_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}

def _resolve_structure_template_id(req: StructureTemplateApplyRequest) -> str:
    if req.template_id is not None:
        return req.template_id
    if req.template_type == StructureTemplateType.PRIMARY:
        return PRIMARY_STRUCTURE_TEMPLATE_ID
    if req.template_type == StructureTemplateType.COMBINED:
        return COMBINED_STRUCTURE_TEMPLATE_ID
    return SECONDARY_STRUCTURE_TEMPLATE_ID


async def _get_or_create_core_subject(
    db: AsyncSession,
    school_id: UUID,
    item: dict[str, Any],
) -> tuple[Subject, bool]:
    code = item["code"].strip().upper()
    stmt = select(Subject).where(
        Subject.school_id == school_id,
        Subject.code == code,
        Subject.deleted_at.is_(None),
    )
    subject = (await db.execute(stmt)).scalar_one_or_none()
    if subject is not None:
        return subject, False

    subject = Subject(
        school_id=school_id,
        name=item["name"].strip(),
        code=code,
        is_elective=False,
        is_trade_subject=False,
    )
    db.add(subject)
    await db.flush()
    return subject, True


async def _provision_template_subjects(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    preview: dict[str, Any],
    levels_by_code: dict[str, AcademicLevel],
    *,
    departments_by_code: dict[str, Department] | None = None,
    selected_subject_codes: list[str] | None = None,
    separate_senior_departments: bool = True,
) -> dict[str, int]:
    subject_items = preview.get("subjects") or []
    counts = {
        "subjects_created": 0,
        "subjects_reused": 0,
        "subject_offerings_created": 0,
        "subject_offerings_reused": 0,
        "class_subjects_created": 0,
        "class_subjects_reused": 0,
        "subject_registrations_created": 0,
    }
    if selected_subject_codes is not None:
        allowed_codes = {code.strip().upper() for code in selected_subject_codes if code.strip()}
        subject_items = [
            item for item in subject_items if str(item["code"]).strip().upper() in allowed_codes
        ]
    if not subject_items:
        return counts

    class_groups = (
        (
            await db.execute(
                select(ClassGroup).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.academic_session_id == session_id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    groups_by_level: dict[UUID, list[ClassGroup]] = {}
    for group in class_groups:
        groups_by_level.setdefault(group.academic_level_id, []).append(group)

    existing_subjects = (
        (
            await db.execute(
                select(Subject).where(
                    Subject.school_id == school_id,
                    Subject.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    subjects_by_code = {subj.code.upper(): subj for subj in existing_subjects}
    subjects_by_name = {subj.name.lower(): subj for subj in existing_subjects}

    new_subjects: list[Subject] = []
    resolved_items: list[tuple[Subject, dict[str, Any]]] = []
    for item in subject_items:
        code_upper = str(item["code"]).strip().upper()
        name_lower = str(item["name"]).strip().lower()
        existing = subjects_by_code.get(code_upper) or subjects_by_name.get(name_lower)
        if existing is not None:
            counts["subjects_reused"] += 1
            resolved_items.append((existing, item))
        else:
            dept_codes = {str(c).strip().upper() for c in (item.get("department_codes") or [])}
            is_stream_specific = bool(dept_codes) and dept_codes != {"SCI", "ART", "COMM"}
            created_subj = Subject(
                school_id=school_id,
                name=str(item["name"]).strip(),
                code=code_upper,
                is_elective=bool(
                    item.get("is_elective", False)
                    or (not separate_senior_departments and is_stream_specific)
                ),
                is_trade_subject=bool(item.get("is_trade_subject", False)),
            )
            db.add(created_subj)
            new_subjects.append(created_subj)
            subjects_by_code[code_upper] = created_subj
            subjects_by_name[name_lower] = created_subj
            counts["subjects_created"] += 1
            resolved_items.append((created_subj, item))
    if new_subjects:
        await db.flush()

    existing_offerings = (
        (
            await db.execute(
                select(SubjectOffering).where(
                    SubjectOffering.school_id == school_id,
                    SubjectOffering.academic_session_id == session_id,
                    SubjectOffering.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    offerings_by_key = {
        (o.subject_id, o.academic_level_id, o.department_id): o for o in existing_offerings
    }

    dept_lookup = {k.upper(): v for k, v in (departments_by_code or {}).items()}
    new_offerings: list[SubjectOffering] = []
    target_offerings: list[tuple[SubjectOffering, AcademicLevel, UUID | None]] = []

    for subject, item in resolved_items:
        item_categories = set(item.get("categories") or [])
        item_dept_codes = [str(c).strip().upper() for c in (item.get("department_codes") or [])]
        for level_item in preview["levels"]:
            if item_categories and level_item.get("category") not in item_categories:
                continue
            level = levels_by_code[level_item["code"]]
            is_senior_level = bool(
                level_item.get("requires_department")
                or level_item.get("category") == "SENIOR_SECONDARY"
            )
            if separate_senior_departments and is_senior_level and item_dept_codes:
                target_dept_ids: list[UUID | None] = [
                    dept_lookup[dc].id for dc in item_dept_codes if dc in dept_lookup
                ]
            else:
                target_dept_ids = [None]

            for dept_id in target_dept_ids:
                key = (subject.id, level.id, dept_id)
                offering = offerings_by_key.get(key)
                if offering is None:
                    offering = SubjectOffering(
                        school_id=school_id,
                        subject_id=subject.id,
                        academic_session_id=session_id,
                        academic_level_id=level.id,
                        department_id=dept_id,
                    )
                    db.add(offering)
                    new_offerings.append(offering)
                    offerings_by_key[key] = offering
                    counts["subject_offerings_created"] += 1
                else:
                    counts["subject_offerings_reused"] += 1
                target_offerings.append((offering, level, dept_id))
    if new_offerings:
        await db.flush()

    class_group_ids = [group.id for group in class_groups]
    existing_class_subjects: set[tuple[UUID, UUID]] = set()
    if class_group_ids:
        existing_cs_rows = (
            await db.execute(
                select(ClassSubject.subject_offering_id, ClassSubject.class_group_id).where(
                    ClassSubject.school_id == school_id,
                    ClassSubject.class_group_id.in_(class_group_ids),
                    ClassSubject.deleted_at.is_(None),
                )
            )
        ).all()
        existing_class_subjects = {(oid, cgid) for oid, cgid in existing_cs_rows}

    for offering, level, dept_id in target_offerings:
        for class_group in groups_by_level.get(level.id, []):
            if dept_id is not None and class_group.department_id != dept_id:
                continue
            if (offering.id, class_group.id) in existing_class_subjects:
                counts["class_subjects_reused"] += 1
            else:
                _, cs_created = await get_or_create_class_subject_with_status(
                    db, school_id, offering, class_group
                )
                existing_class_subjects.add((offering.id, class_group.id))
                counts["class_subjects_created" if cs_created else "class_subjects_reused"] += 1

    for class_group in class_groups:
        counts[
            "subject_registrations_created"
        ] += await backfill_compulsory_registrations_for_class_group(db, school_id, class_group)

    return counts


async def apply_structure_template(
    db: AsyncSession,
    school_id: UUID,
    req: StructureTemplateApplyRequest,
    audit: AuditContext,
) -> StructureTemplateApplyResponse:
    from app.modules.identity.models import SchoolConfiguration

    config = (
        await db.execute(
            select(SchoolConfiguration).where(
                SchoolConfiguration.school_id == school_id,
                SchoolConfiguration.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if config is not None and config.setup_wizard_completed:
        raise ConflictException(
            message=(
                "Your school's initial setup is already complete. To avoid duplicating classes, "
                "arms, or subjects, please manage changes directly in Classes & Terms and Subjects."
            ),
            code="SETUP_WIZARD_ALREADY_COMPLETED",
        )

    template_id = _resolve_structure_template_id(req)
    preview = get_structure_template_preview(
        template_id,
        arms_per_level=req.arms_per_level,
        department_arm_counts=req.department_arm_counts,
        level_arm_counts=req.level_arm_counts,
        level_department_arm_counts=req.level_department_arm_counts,
        separate_senior_departments=req.separate_senior_departments,
    )
    if preview is None:
        raise ValidationException(
            "We couldn't find that structure template. Please refresh the setup page and choose one of the available templates."
        )

    session: AcademicSession | None = None
    if req.academic_session_id is not None:
        session = (
            await db.execute(
                select(AcademicSession).where(
                    AcademicSession.id == req.academic_session_id,
                    AcademicSession.school_id == school_id,
                    AcademicSession.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if session is None:
            raise ResourceNotFoundException("academic session", req.academic_session_id)
    else:
        assert req.session_name is not None
        assert req.session_start_date is not None
        assert req.session_end_date is not None
        await _ensure_session_name_available(db, school_id, req.session_name)
        session = AcademicSession(
            school_id=school_id,
            name=req.session_name.strip(),
            start_date=req.session_start_date,
            end_date=req.session_end_date,
            is_current=True,
        )
        await _unset_current_sessions(db, school_id)
        db.add(session)
        await db.flush()

    level_rows = (
        (
            await db.execute(
                select(AcademicLevel).where(
                    AcademicLevel.school_id == school_id,
                    AcademicLevel.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    levels_by_code = {level.code: level for level in level_rows}
    used_level_orders = {level.level_order for level in level_rows}
    levels_created = 0
    for item in preview["levels"]:
        if item["code"] not in levels_by_code:
            desired_order = item["level_order"]
            if desired_order in used_level_orders:
                desired_order = max(used_level_orders, default=0) + 1
            used_level_orders.add(desired_order)
            level = AcademicLevel(
                school_id=school_id,
                name=item["name"],
                code=item["code"],
                level_order=desired_order,
                category=item["category"],
            )
            db.add(level)
            levels_by_code[item["code"]] = level
            levels_created += 1

    department_rows = (
        (
            await db.execute(
                select(Department).where(
                    Department.school_id == school_id,
                    Department.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    departments_by_code = {department.code: department for department in department_rows}
    departments_created = 0
    for item in preview["departments"]:
        if item["code"] not in departments_by_code:
            department = Department(
                school_id=school_id,
                name=item["name"],
                code=item["code"],
            )
            db.add(department)
            departments_by_code[item["code"]] = department
            departments_created += 1

    arm_rows = (
        (
            await db.execute(
                select(ClassArm).where(
                    ClassArm.school_id == school_id,
                    ClassArm.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    arms_by_name = {arm.name: arm for arm in arm_rows}
    arms_created = 0
    for arm_name in preview["arms"]:
        if arm_name not in arms_by_name:
            arm = ClassArm(school_id=school_id, name=arm_name)
            db.add(arm)
            arms_by_name[arm_name] = arm
            arms_created += 1

    # New levels/departments/arms are only assigned a real id once flushed; the
    # class-group loop below needs those ids to build FK values and the dedup key.
    await db.flush()

    class_groups_created = 0
    class_groups_reused = 0
    if req.include_class_groups:
        existing_groups = (
            (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.academic_session_id == session.id,
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        group_keys = {
            (group.academic_level_id, group.department_id, group.class_arm_id)
            for group in existing_groups
        }
        for item in preview["class_groups"]:
            level = levels_by_code[item["level_code"]]
            department = (
                departments_by_code[item["department_code"]]
                if item["department_code"] is not None
                else None
            )
            arm = arms_by_name[item["arm_name"]]
            key = (level.id, department.id if department else None, arm.id)
            if key in group_keys:
                class_groups_reused += 1
                continue
            department_name = f" {department.name}" if department is not None else ""
            db.add(
                ClassGroup(
                    school_id=school_id,
                    academic_session_id=session.id,
                    academic_level_id=level.id,
                    department_id=department.id if department is not None else None,
                    class_arm_id=arm.id,
                    display_name=f"{level.name}{department_name} {arm.name}".strip(),
                )
            )
            group_keys.add(key)
            class_groups_created += 1

    await db.flush()
    subject_counts = await _provision_template_subjects(
        db,
        school_id,
        session.id,
        preview,
        levels_by_code,
        departments_by_code=departments_by_code,
        selected_subject_codes=req.selected_subject_codes,
        separate_senior_departments=req.separate_senior_departments,
    )
    record_audit_log(
        db,
        audit,
        action="STRUCTURE_TEMPLATE_APPLIED",
        resource_type="AcademicSession",
        resource_id=session.id,
        diff_payload={
            "template_id": template_id,
            "template_type": preview["template_type"],
            "levels_created": levels_created,
            "departments_created": departments_created,
            "arms_created": arms_created,
            "class_groups_created": class_groups_created,
            **subject_counts,
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "The structure template could not be applied. Please review your existing classes "
            "and try again."
        ),
        code="STRUCTURE_TEMPLATE_CONFLICT",
    )

    return StructureTemplateApplyResponse(
        template_id=template_id,
        template_type=StructureTemplateType(preview["template_type"]),
        academic_session_id=session.id,
        levels_created=levels_created,
        levels_reused=len(preview["levels"]) - levels_created,
        departments_created=departments_created,
        departments_reused=len(preview["departments"]) - departments_created,
        arms_created=arms_created,
        arms_reused=len(preview["arms"]) - arms_created,
        class_groups_created=class_groups_created,
        class_groups_reused=class_groups_reused,
        **subject_counts,
        message=("The structure template has been applied. Existing records were kept unchanged."),
    )


def _format_rollover_summary(
    source_name: str,
    target_name: str,
    *,
    class_groups_created: int,
    subject_offerings_created: int,
    class_subjects_created: int,
    teacher_assignments_created: int,
    skipped_inactive_teachers: int,
) -> str:
    parts: list[str] = []
    if class_groups_created:
        parts.append(
            f"{class_groups_created} class {'arm' if class_groups_created == 1 else 'arms'}"
        )
    if subject_offerings_created:
        label = "subject offering" if subject_offerings_created == 1 else "subject offerings"
        parts.append(f"{subject_offerings_created} {label}")
    if class_subjects_created:
        label = "class subject" if class_subjects_created == 1 else "class subjects"
        parts.append(f"{class_subjects_created} {label}")
    if teacher_assignments_created:
        label = "teacher assignment" if teacher_assignments_created == 1 else "teacher assignments"
        parts.append(f"{teacher_assignments_created} {label}")

    if parts:
        if len(parts) > 1:
            joined = ", ".join(parts[:-1]) + f" and {parts[-1]}"
        else:
            joined = parts[0]
        base = f"{target_name} is now set up from {source_name}: added {joined}."
    else:
        base = (
            f"{target_name} already has all matching classes and subjects from {source_name} — "
            "nothing new needed to be added."
        )

    if skipped_inactive_teachers > 0:
        noun = "teacher was" if skipped_inactive_teachers == 1 else "teachers were"
        base += (
            f" Note: {skipped_inactive_teachers} inactive or former {noun} skipped so you can "
            "assign active staff."
        )
    return base


async def rollover_session(
    db: AsyncSession,
    school_id: UUID,
    target_session_id: UUID,
    req: SessionRolloverRequest,
    actor_user_id: UUID,
    audit: AuditContext,
) -> SessionRolloverResponse:
    """Idempotently copy class arms, offerings, class subjects, and active teachers into a session."""
    if req.source_session_id == target_session_id:
        raise ValidationException(
            "Please choose a different previous session to copy from."
        )

    sessions = (
        (
            await db.execute(
                select(AcademicSession).where(
                    AcademicSession.school_id == school_id,
                    AcademicSession.id.in_([req.source_session_id, target_session_id]),
                    AcademicSession.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    sessions_by_id = {s.id: s for s in sessions}
    source_session = sessions_by_id.get(req.source_session_id)
    target_session = sessions_by_id.get(target_session_id)
    if source_session is None or target_session is None:
        missing_id = target_session_id if target_session is None else req.source_session_id
        raise ResourceNotFoundException("Academic session", str(missing_id))

    active_user_ids = set(
        (
            await db.execute(
                select(User.id).where(
                    User.school_id == school_id,
                    User.is_active.is_(True),
                    User.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    active_level_ids = set(
        (
            await db.execute(
                select(AcademicLevel.id).where(
                    AcademicLevel.school_id == school_id,
                    AcademicLevel.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    active_dept_ids = set(
        (
            await db.execute(
                select(Department.id).where(
                    Department.school_id == school_id,
                    Department.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    active_arm_ids = set(
        (
            await db.execute(
                select(ClassArm.id).where(
                    ClassArm.school_id == school_id,
                    ClassArm.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    class_groups_created = 0
    class_groups_reused = 0
    subject_offerings_created = 0
    subject_offerings_reused = 0
    class_subjects_created = 0
    class_subjects_reused = 0
    teacher_assignments_created = 0
    skipped_inactive_teachers = 0

    group_map: dict[UUID, ClassGroup] = {}
    target_groups_by_key: dict[tuple[UUID, UUID | None, UUID], ClassGroup] = {}

    if req.copy_class_groups or req.copy_class_subjects:
        source_groups = (
            (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.academic_session_id == source_session.id,
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_groups = (
            (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.academic_session_id == target_session.id,
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_groups_by_key = {
            (g.academic_level_id, g.department_id, g.class_arm_id): g for g in target_groups
        }

        teacher_mode = "NONE" if not req.copy_class_teachers else req.class_teacher_rollover_mode
        advancing_teacher_by_key: dict[tuple[UUID, UUID | None, UUID], UUID] = {}
        if teacher_mode == "ADVANCE_WITH_COHORT":
            ordered_levels = (
                (
                    await db.execute(
                        select(AcademicLevel)
                        .where(
                            AcademicLevel.school_id == school_id,
                            AcademicLevel.deleted_at.is_(None),
                        )
                        .order_by(AcademicLevel.level_order.asc())
                    )
                )
                .scalars()
                .all()
            )
            next_level_by_id = {
                ordered_levels[idx].id: ordered_levels[idx + 1].id
                for idx in range(len(ordered_levels) - 1)
            }
            for src_group in source_groups:
                if src_group.class_teacher_id is None:
                    continue
                if src_group.class_teacher_id not in active_user_ids:
                    skipped_inactive_teachers += 1
                    continue
                next_level_id = next_level_by_id.get(src_group.academic_level_id)
                if next_level_id is not None:
                    advancing_teacher_by_key[
                        (next_level_id, src_group.department_id, src_group.class_arm_id)
                    ] = src_group.class_teacher_id

        for src_group in source_groups:
            if (
                src_group.academic_level_id not in active_level_ids
                or src_group.class_arm_id not in active_arm_ids
                or (
                    src_group.department_id is not None
                    and src_group.department_id not in active_dept_ids
                )
            ):
                continue

            key = (
                src_group.academic_level_id,
                src_group.department_id,
                src_group.class_arm_id,
            )

            resolved_teacher_id: UUID | None = None
            if teacher_mode == "ADVANCE_WITH_COHORT":
                resolved_teacher_id = advancing_teacher_by_key.get(key)
            elif teacher_mode == "SAME_LEVEL" and src_group.class_teacher_id is not None:
                if src_group.class_teacher_id in active_user_ids:
                    resolved_teacher_id = src_group.class_teacher_id
                else:
                    skipped_inactive_teachers += 1

            existing_target = target_groups_by_key.get(key)
            if existing_target is not None:
                if existing_target.class_teacher_id is None and resolved_teacher_id is not None:
                    existing_target.class_teacher_id = resolved_teacher_id
                group_map[src_group.id] = existing_target
                class_groups_reused += 1
                continue

            if not req.copy_class_groups:
                continue

            new_group = ClassGroup(
                school_id=school_id,
                academic_session_id=target_session.id,
                academic_level_id=src_group.academic_level_id,
                department_id=src_group.department_id,
                class_arm_id=src_group.class_arm_id,
                class_teacher_id=resolved_teacher_id,
                display_name=src_group.display_name,
            )
            db.add(new_group)
            target_groups_by_key[key] = new_group
            group_map[src_group.id] = new_group
            class_groups_created += 1

        await db.flush()

    offering_map: dict[UUID, SubjectOffering] = {}
    if req.copy_subject_offerings or req.copy_class_subjects:
        active_subject_ids = set(
            (
                await db.execute(
                    select(Subject.id).where(
                        Subject.school_id == school_id,
                        Subject.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        source_offerings = (
            (
                await db.execute(
                    select(SubjectOffering).where(
                        SubjectOffering.school_id == school_id,
                        SubjectOffering.academic_session_id == source_session.id,
                        SubjectOffering.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_offerings = (
            (
                await db.execute(
                    select(SubjectOffering).where(
                        SubjectOffering.school_id == school_id,
                        SubjectOffering.academic_session_id == target_session.id,
                        SubjectOffering.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_offerings_by_key = {
            (o.subject_id, o.academic_level_id, o.department_id): o for o in target_offerings
        }

        for src_off in source_offerings:
            if (
                src_off.subject_id not in active_subject_ids
                or src_off.academic_level_id not in active_level_ids
                or (
                    src_off.department_id is not None
                    and src_off.department_id not in active_dept_ids
                )
            ):
                continue

            key = (src_off.subject_id, src_off.academic_level_id, src_off.department_id)
            existing_off = target_offerings_by_key.get(key)
            if existing_off is not None:
                offering_map[src_off.id] = existing_off
                subject_offerings_reused += 1
                continue

            if not req.copy_subject_offerings:
                continue

            new_off = SubjectOffering(
                school_id=school_id,
                subject_id=src_off.subject_id,
                academic_session_id=target_session.id,
                academic_level_id=src_off.academic_level_id,
                department_id=src_off.department_id,
            )
            db.add(new_off)
            target_offerings_by_key[key] = new_off
            offering_map[src_off.id] = new_off
            subject_offerings_created += 1

        await db.flush()

    if req.copy_class_subjects and group_map and offering_map:
        source_cs_list = (
            (
                await db.execute(
                    select(ClassSubject).where(
                        ClassSubject.school_id == school_id,
                        ClassSubject.class_group_id.in_(list(group_map.keys())),
                        ClassSubject.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_group_ids = [g.id for g in target_groups_by_key.values()]
        target_cs_list = (
            (
                await db.execute(
                    select(ClassSubject).where(
                        ClassSubject.school_id == school_id,
                        ClassSubject.class_group_id.in_(target_group_ids),
                        ClassSubject.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        target_cs_by_key = {
            (cs.subject_offering_id, cs.class_group_id): cs for cs in target_cs_list
        }
        cs_map: dict[UUID, ClassSubject] = {}

        for src_cs in source_cs_list:
            tgt_group = group_map.get(src_cs.class_group_id)
            tgt_off = offering_map.get(src_cs.subject_offering_id)
            if tgt_group is None or tgt_off is None:
                continue

            key = (tgt_off.id, tgt_group.id)
            existing_cs = target_cs_by_key.get(key)
            if existing_cs is not None:
                cs_map[src_cs.id] = existing_cs
                class_subjects_reused += 1
                continue

            new_cs = ClassSubject(
                school_id=school_id,
                subject_offering_id=tgt_off.id,
                class_group_id=tgt_group.id,
            )
            db.add(new_cs)
            target_cs_by_key[key] = new_cs
            cs_map[src_cs.id] = new_cs
            class_subjects_created += 1

        await db.flush()
        for cs in cs_map.values():
            await seed_assessment_definitions_for_class_subject(db, school_id, cs)

        if req.copy_subject_teachers and cs_map:
            src_assignments = (
                (
                    await db.execute(
                        select(TeacherAssignment).where(
                            TeacherAssignment.school_id == school_id,
                            TeacherAssignment.class_subject_id.in_(list(cs_map.keys())),
                            TeacherAssignment.is_active.is_(True),
                            TeacherAssignment.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            tgt_cs_ids = [cs.id for cs in cs_map.values()]
            existing_tgt_assignments = (
                (
                    await db.execute(
                        select(TeacherAssignment).where(
                            TeacherAssignment.school_id == school_id,
                            TeacherAssignment.class_subject_id.in_(tgt_cs_ids),
                            TeacherAssignment.is_active.is_(True),
                            TeacherAssignment.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            existing_pairs = {
                (ta.class_subject_id, ta.teacher_id) for ta in existing_tgt_assignments
            }

            for src_ta in src_assignments:
                tgt_cs = cs_map.get(src_ta.class_subject_id)
                if tgt_cs is None:
                    continue
                if src_ta.teacher_id not in active_user_ids:
                    skipped_inactive_teachers += 1
                    continue
                pair = (tgt_cs.id, src_ta.teacher_id)
                if pair in existing_pairs:
                    continue

                db.add(
                    TeacherAssignment(
                        school_id=school_id,
                        teacher_id=src_ta.teacher_id,
                        class_subject_id=tgt_cs.id,
                        assigned_by_id=actor_user_id,
                        is_active=True,
                        start_date=target_session.start_date,
                    )
                )
                existing_pairs.add(pair)
                teacher_assignments_created += 1

    message = _format_rollover_summary(
        source_session.name,
        target_session.name,
        class_groups_created=class_groups_created,
        subject_offerings_created=subject_offerings_created,
        class_subjects_created=class_subjects_created,
        teacher_assignments_created=teacher_assignments_created,
        skipped_inactive_teachers=skipped_inactive_teachers,
    )

    record_audit_log(
        db,
        audit,
        action="SESSION_ROLLOVER",
        resource_type="AcademicSession",
        resource_id=target_session.id,
        diff_payload={
            "source_session_id": str(source_session.id),
            "source_session_name": source_session.name,
            "target_session_name": target_session.name,
            "class_groups_created": class_groups_created,
            "class_groups_reused": class_groups_reused,
            "subject_offerings_created": subject_offerings_created,
            "subject_offerings_reused": subject_offerings_reused,
            "class_subjects_created": class_subjects_created,
            "class_subjects_reused": class_subjects_reused,
            "teacher_assignments_created": teacher_assignments_created,
            "skipped_inactive_teachers": skipped_inactive_teachers,
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "We couldn't finish copying classes and subjects into this session. Please review "
            "your existing setup and try again."
        ),
        code="SESSION_ROLLOVER_CONFLICT",
    )

    return SessionRolloverResponse(
        source_session_id=source_session.id,
        target_session_id=target_session.id,
        source_session_name=source_session.name,
        target_session_name=target_session.name,
        class_groups_created=class_groups_created,
        class_groups_reused=class_groups_reused,
        subject_offerings_created=subject_offerings_created,
        subject_offerings_reused=subject_offerings_reused,
        class_subjects_created=class_subjects_created,
        class_subjects_reused=class_subjects_reused,
        teacher_assignments_created=teacher_assignments_created,
        skipped_inactive_teachers=skipped_inactive_teachers,
        message=message,
    )


async def _load_elective_class_subjects_by_subject(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
) -> dict[UUID, UUID]:
    from app.modules.subjects.models import ClassSubject, Subject, SubjectOffering

    rows = (
        await db.execute(
            select(SubjectOffering.subject_id, ClassSubject.id)
            .join(ClassSubject, ClassSubject.subject_offering_id == SubjectOffering.id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                ClassSubject.school_id == school_id,
                ClassSubject.class_group_id == class_group_id,
                ClassSubject.deleted_at.is_(None),
                SubjectOffering.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
                Subject.is_elective.is_(True),
            )
        )
    ).all()
    return {subject_id: class_subject_id for subject_id, class_subject_id in rows}


async def get_promotable_class_group(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID,
    current_user: Any,
) -> ClassGroup:
    """Fetches a class group and checks the caller may promote it, without doing
    any of the heavier promotion work. Used both to fail fast (404/403) before a
    promotion job is queued, and to resolve the class group for job-status polling.
    """
    class_group = await _get_class_group(db, school_id, class_group_id)
    await require_scoped_permission(
        db,
        current_user,
        "students:enroll",
        academic_level_id=class_group.academic_level_id,
        department_id=class_group.department_id,
        class_group_id=class_group.id,
    )
    return class_group


async def promote_class_group(
    db: AsyncSession,
    school_id: UUID,
    source_class_group_id: UUID,
    req: ClassGroupPromoteRequest,
    current_user: Any,
    audit: AuditContext,
) -> ClassGroupPromoteResponse:
    from app.modules.subjects.models import (
        ClassSubject,
        StudentSubjectRegistration,
        Subject,
        SubjectOffering,
    )
    from app.modules.subjects.services import get_compulsory_class_subjects

    source_group = await _get_class_group(db, school_id, source_class_group_id)
    await require_scoped_permission(
        db,
        current_user,
        "students:enroll",
        academic_level_id=source_group.academic_level_id,
        department_id=source_group.department_id,
        class_group_id=source_group.id,
    )

    target_session = await _get_session(db, school_id, req.target_session_id)
    if target_session.id == source_group.academic_session_id:
        raise ValidationException(
            "Students can only be promoted into a different academic session. Please select the "
            "next session."
        )

    if req.target_class_group_id is not None:
        target_group = await _get_class_group(db, school_id, req.target_class_group_id)
        if target_group.academic_session_id != target_session.id:
            raise ValidationException(
                "The selected destination class arm does not belong to the chosen target session."
            )
    else:
        source_level = await _get_level(db, school_id, source_group.academic_level_id)
        next_level = (
            await db.execute(
                select(AcademicLevel)
                .where(
                    AcademicLevel.school_id == school_id,
                    AcademicLevel.level_order > source_level.level_order,
                    AcademicLevel.deleted_at.is_(None),
                )
                .order_by(AcademicLevel.level_order.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if next_level is None:
            raise ValidationException(
                f"{source_group.display_name} is already at the highest class level. Graduating "
                "classes cannot be auto-promoted to a higher level; please choose a specific "
                "destination class arm or update graduating students individually."
            )

        target_group = (
            await db.execute(
                select(ClassGroup).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.academic_session_id == target_session.id,
                    ClassGroup.academic_level_id == next_level.id,
                    ClassGroup.department_id == source_group.department_id,
                    ClassGroup.class_arm_id == source_group.class_arm_id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if target_group is None:
            raise ValidationException(
                f"We couldn't find a matching destination class arm in {target_session.name} for "
                f"{source_group.display_name}. Please run Session Rollover or create the next "
                "class arm first."
            )

    active_enrollments = (
        (
            await db.execute(
                select(StudentEnrollment).where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.class_group_id == source_group.id,
                    StudentEnrollment.enrollment_status == "ENROLLED",
                    StudentEnrollment.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not active_enrollments:
        raise ValidationException(
            f"There are no active enrolled students in {source_group.display_name} to promote."
        )

    repeating_ids = set(req.repeating_student_enrollment_ids)
    repeating_student_ids = set(req.repeating_student_ids)
    repeat_target_group: ClassGroup | None = None
    if repeating_ids or repeating_student_ids:
        repeat_target_group = (
            await db.execute(
                select(ClassGroup).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.academic_session_id == target_session.id,
                    ClassGroup.academic_level_id == source_group.academic_level_id,
                    ClassGroup.department_id == source_group.department_id,
                    ClassGroup.class_arm_id == source_group.class_arm_id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if repeat_target_group is None:
            raise ValidationException(
                f"We couldn't find a matching {source_group.display_name} class arm in "
                f"{target_session.name} for repeating students. Please run Session Rollover first."
            )

    student_ids = [e.student_id for e in active_enrollments]
    already_enrolled_student_ids = set(
        (
            await db.execute(
                select(StudentEnrollment.student_id).where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.academic_session_id == target_session.id,
                    StudentEnrollment.student_id.in_(student_ids),
                    StudentEnrollment.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    target_compulsory_subjects = await get_compulsory_class_subjects(db, target_group.id)
    repeat_compulsory_subjects = (
        await get_compulsory_class_subjects(db, repeat_target_group.id)
        if repeat_target_group is not None
        else []
    )

    target_electives_by_subject: dict[UUID, UUID] = {}
    repeat_electives_by_subject: dict[UUID, UUID] = {}
    source_electives_by_enrollment: dict[UUID, list[tuple[UUID, str]]] = {}

    if req.carry_forward_electives:
        target_electives_by_subject = await _load_elective_class_subjects_by_subject(
            db, school_id, target_group.id
        )
        if repeat_target_group is not None:
            repeat_electives_by_subject = await _load_elective_class_subjects_by_subject(
                db, school_id, repeat_target_group.id
            )
        enrollment_ids = [e.id for e in active_enrollments]
        reg_rows = (
            await db.execute(
                select(
                    StudentSubjectRegistration.student_enrollment_id,
                    SubjectOffering.subject_id,
                    StudentSubjectRegistration.subject_category,
                )
                .join(ClassSubject, ClassSubject.id == StudentSubjectRegistration.class_subject_id)
                .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                .join(Subject, Subject.id == SubjectOffering.subject_id)
                .where(
                    StudentSubjectRegistration.school_id == school_id,
                    StudentSubjectRegistration.student_enrollment_id.in_(enrollment_ids),
                    StudentSubjectRegistration.is_active.is_(True),
                    Subject.is_elective.is_(True),
                )
            )
        ).all()
        for enroll_id, subject_id, category in reg_rows:
            source_electives_by_enrollment.setdefault(enroll_id, []).append((subject_id, category))

    promoted_count = 0
    repeated_count = 0
    skipped_already_enrolled = 0
    compulsory_registrations_created = 0
    electives_carried_forward = 0

    pending: list[tuple[StudentEnrollment, StudentEnrollment, bool]] = []
    for enrollment in active_enrollments:
        if enrollment.student_id in already_enrolled_student_ids:
            skipped_already_enrolled += 1
            continue

        is_repeating = (
            enrollment.id in repeating_ids or enrollment.student_id in repeating_student_ids
        )
        if is_repeating:
            assert repeat_target_group is not None
            dest_group = repeat_target_group
            enrollment.enrollment_status = "REPEATING"
            enrollment.promoted_to_class_group_id = dest_group.id
            repeated_count += 1
        else:
            dest_group = target_group
            enrollment.enrollment_status = "PROMOTED"
            enrollment.promoted_to_class_group_id = dest_group.id
            promoted_count += 1

        next_enrollment = StudentEnrollment(
            school_id=school_id,
            student_id=enrollment.student_id,
            academic_session_id=target_session.id,
            class_group_id=dest_group.id,
            enrollment_status="ENROLLED",
        )
        db.add(next_enrollment)
        pending.append((enrollment, next_enrollment, is_repeating))

    if pending:
        # One round trip to materialize every next_enrollment.id, instead of a
        # flush per student.
        await db.flush()

    for enrollment, next_enrollment, is_repeating in pending:
        dest_electives = (
            repeat_electives_by_subject if is_repeating else target_electives_by_subject
        )
        dest_compulsory_subjects = (
            repeat_compulsory_subjects if is_repeating else target_compulsory_subjects
        )

        for class_subject, offering in dest_compulsory_subjects:
            category = "COMPULSORY_CORE" if offering.department_id is None else "DEPARTMENT_CORE"
            db.add(
                StudentSubjectRegistration(
                    school_id=school_id,
                    student_enrollment_id=next_enrollment.id,
                    class_subject_id=class_subject.id,
                    subject_category=category,
                )
            )
            compulsory_registrations_created += 1

        if req.carry_forward_electives and dest_electives:
            for subject_id, subject_category in source_electives_by_enrollment.get(
                enrollment.id, []
            ):
                target_cs_id = dest_electives.get(subject_id)
                if target_cs_id is None:
                    continue
                db.add(
                    StudentSubjectRegistration(
                        school_id=school_id,
                        student_enrollment_id=next_enrollment.id,
                        class_subject_id=target_cs_id,
                        subject_category=subject_category,
                    )
                )
                electives_carried_forward += 1

    if pending:
        await db.flush()

    record_audit_log(
        db,
        audit,
        action="CLASS_GROUP_PROMOTED",
        resource_type="ClassGroup",
        resource_id=source_group.id,
        diff_payload={
            "target_session_id": str(target_session.id),
            "target_class_group_id": str(target_group.id),
            "promoted_count": promoted_count,
            "repeated_count": repeated_count,
            "skipped_already_enrolled": skipped_already_enrolled,
            "compulsory_registrations_created": compulsory_registrations_created,
            "electives_carried_forward": electives_carried_forward,
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "We couldn't complete promoting this class arm because one or more students already "
            "have an enrollment in the target session."
        ),
        code="CLASS_GROUP_PROMOTION_CONFLICT",
    )

    message = (
        f"Promoted {promoted_count} student(s) from {source_group.display_name} to "
        f"{target_group.display_name} ({target_session.name})"
    )
    if repeated_count:
        message += f", retained {repeated_count} repeating student(s)"
    if electives_carried_forward:
        message += f", and carried forward {electives_carried_forward} elective registration(s)"
    message += "."

    return ClassGroupPromoteResponse(
        source_class_group_id=source_group.id,
        target_class_group_id=target_group.id,
        target_class_group_name=target_group.display_name,
        promoted_count=promoted_count,
        repeated_count=repeated_count,
        skipped_already_enrolled=skipped_already_enrolled,
        compulsory_registrations_created=compulsory_registrations_created,
        electives_carried_forward=electives_carried_forward,
        message=message,
    )
