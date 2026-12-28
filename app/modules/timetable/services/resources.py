"""Bell schedules, rooms, scheduling rules, sync groups, and teacher availability."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicSession,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.timetable.models import (
    BellSchedule,
    Room,
    SubjectSchedulingRule,
    TeacherAvailability,
    TimetableEntry,
    TimetableSlot,
    TimetableSyncGroup,
    TimetableSyncGroupItem,
)
from app.modules.timetable.schemas import (
    BellScheduleCreateRequest,
    BellScheduleResponse,
    BellScheduleSlotsReplaceRequest,
    BellScheduleUpdateRequest,
    RoomCreateRequest,
    RoomResponse,
    RoomUpdateRequest,
    SubjectSchedulingRuleResponse,
    SubjectSchedulingRuleUpsertRequest,
    SyncGroupCreateRequest,
    SyncGroupResponse,
    SyncGroupUpdateRequest,
    TeacherAvailabilityResponse,
    TeacherAvailabilityUpsertRequest,
)
from app.modules.timetable.services.helpers import (
    _get_bell_schedule_or_404,
    _now_utc,
    _serialize_bell_schedule,
    _serialize_sync_group,
)


async def list_bell_schedules(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID | None = None
) -> list[BellScheduleResponse]:
    stmt = (
        select(BellSchedule)
        .options(selectinload(BellSchedule.slots))
        .where(BellSchedule.school_id == school_id, BellSchedule.deleted_at.is_(None))
    )
    if academic_session_id is not None:
        stmt = stmt.where(BellSchedule.academic_session_id == academic_session_id)
    stmt = stmt.order_by(BellSchedule.level_category, BellSchedule.name)
    rows = (await db.execute(stmt)).scalars().all()
    return [_serialize_bell_schedule(row) for row in rows]


async def create_bell_schedule(
    db: AsyncSession,
    school_id: UUID,
    req: BellScheduleCreateRequest,
    audit: AuditContext,
) -> BellScheduleResponse:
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

    dup_stmt = select(BellSchedule).where(
        BellSchedule.school_id == school_id,
        BellSchedule.academic_session_id == req.academic_session_id,
        BellSchedule.deleted_at.is_(None),
    )
    if req.academic_level_id is not None:
        dup_stmt = dup_stmt.where(BellSchedule.academic_level_id == req.academic_level_id)
    else:
        dup_stmt = dup_stmt.where(
            BellSchedule.level_category == req.level_category.value,
            BellSchedule.academic_level_id.is_(None),
        )
    if (await db.execute(dup_stmt)).scalar_one_or_none() is not None:
        raise ConflictException(
            message="A bell schedule already exists for this session and level/category.",
            code="BELL_SCHEDULE_DUPLICATE",
        )

    schedule = BellSchedule(
        school_id=school_id,
        academic_session_id=req.academic_session_id,
        level_category=req.level_category.value,
        academic_level_id=req.academic_level_id,
        name=req.name.strip(),
        is_active=True,
    )
    db.add(schedule)
    await db.flush()

    for slot_in in req.slots:
        db.add(
            TimetableSlot(
                school_id=school_id,
                bell_schedule_id=schedule.id,
                day_of_week=slot_in.day_of_week,
                period_order=slot_in.period_order,
                label=slot_in.label.strip(),
                start_time=slot_in.start_time,
                end_time=slot_in.end_time,
                slot_type=slot_in.slot_type.value,
            )
        )

    record_audit_log(
        db,
        audit,
        action="BELL_SCHEDULE_CREATED",
        resource_type="BellSchedule",
        resource_id=schedule.id,
        diff_payload={"name": schedule.name, "level_category": schedule.level_category},
    )
    await db.commit()
    return _serialize_bell_schedule(await _get_bell_schedule_or_404(db, school_id, schedule.id))


async def get_bell_schedule(
    db: AsyncSession, school_id: UUID, schedule_id: UUID
) -> BellScheduleResponse:
    return _serialize_bell_schedule(await _get_bell_schedule_or_404(db, school_id, schedule_id))


async def update_bell_schedule(
    db: AsyncSession,
    school_id: UUID,
    schedule_id: UUID,
    req: BellScheduleUpdateRequest,
    audit: AuditContext,
) -> BellScheduleResponse:
    schedule = await _get_bell_schedule_or_404(db, school_id, schedule_id)
    if req.name is not None:
        schedule.name = req.name.strip()
    if req.is_active is not None:
        schedule.is_active = req.is_active
    record_audit_log(
        db,
        audit,
        action="BELL_SCHEDULE_UPDATED",
        resource_type="BellSchedule",
        resource_id=schedule.id,
        diff_payload={"name": schedule.name, "is_active": schedule.is_active},
    )
    await db.commit()
    return _serialize_bell_schedule(await _get_bell_schedule_or_404(db, school_id, schedule.id))


async def delete_bell_schedule(
    db: AsyncSession, school_id: UUID, schedule_id: UUID, audit: AuditContext
) -> None:
    schedule = await _get_bell_schedule_or_404(db, school_id, schedule_id)
    in_use = (
        await db.execute(
            select(TimetableEntry.id)
            .join(TimetableSlot, TimetableSlot.id == TimetableEntry.timetable_slot_id)
            .where(
                TimetableSlot.bell_schedule_id == schedule.id,
                TimetableEntry.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if in_use is not None:
        raise ConflictException(
            message="This bell schedule is already referenced by timetable entries and cannot be deleted.",
            code="BELL_SCHEDULE_IN_USE",
        )
    now = _now_utc()
    schedule.deleted_at = now
    for s in schedule.slots:
        if s.deleted_at is None:
            s.deleted_at = now
    record_audit_log(
        db,
        audit,
        action="BELL_SCHEDULE_DELETED",
        resource_type="BellSchedule",
        resource_id=schedule.id,
        diff_payload={"name": schedule.name},
    )
    await db.commit()


async def replace_bell_schedule_slots(
    db: AsyncSession,
    school_id: UUID,
    schedule_id: UUID,
    req: BellScheduleSlotsReplaceRequest,
    audit: AuditContext,
) -> BellScheduleResponse:
    schedule = await _get_bell_schedule_or_404(db, school_id, schedule_id)
    now = _now_utc()
    for existing in schedule.slots:
        if existing.deleted_at is None:
            existing.deleted_at = now
    await db.flush()

    for slot_in in req.slots:
        db.add(
            TimetableSlot(
                school_id=school_id,
                bell_schedule_id=schedule.id,
                day_of_week=slot_in.day_of_week,
                period_order=slot_in.period_order,
                label=slot_in.label.strip(),
                start_time=slot_in.start_time,
                end_time=slot_in.end_time,
                slot_type=slot_in.slot_type.value,
            )
        )

    record_audit_log(
        db,
        audit,
        action="BELL_SCHEDULE_SLOTS_REPLACED",
        resource_type="BellSchedule",
        resource_id=schedule.id,
        diff_payload={"slot_count": len(req.slots)},
    )
    await db.commit()
    return _serialize_bell_schedule(await _get_bell_schedule_or_404(db, school_id, schedule.id))


# ---------------------------------------------------------------------------
# Rooms (Opt-in shared bottleneck facilities)
# ---------------------------------------------------------------------------


async def list_rooms(db: AsyncSession, school_id: UUID) -> list[RoomResponse]:
    rows = (
        (
            await db.execute(
                select(Room)
                .where(Room.school_id == school_id, Room.deleted_at.is_(None))
                .order_by(Room.name)
            )
        )
        .scalars()
        .all()
    )
    return [RoomResponse.model_validate(r) for r in rows]


async def create_room(
    db: AsyncSession, school_id: UUID, req: RoomCreateRequest, audit: AuditContext
) -> RoomResponse:
    code_upper = req.code.strip().upper()
    existing = (
        await db.execute(
            select(Room).where(
                Room.school_id == school_id, Room.code == code_upper, Room.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictException(
            message=f"A facility with code '{code_upper}' already exists.",
            code="ROOM_CODE_DUPLICATE",
        )
    room = Room(
        school_id=school_id,
        name=req.name.strip(),
        code=code_upper,
        room_type=req.room_type.value,
        capacity=req.capacity,
    )
    db.add(room)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ROOM_CREATED",
        resource_type="Room",
        resource_id=room.id,
        diff_payload={"code": room.code, "name": room.name},
    )
    await db.commit()
    return RoomResponse.model_validate(room)


async def update_room(
    db: AsyncSession,
    school_id: UUID,
    room_id: UUID,
    req: RoomUpdateRequest,
    audit: AuditContext,
) -> RoomResponse:
    room = (
        await db.execute(
            select(Room).where(
                Room.id == room_id, Room.school_id == school_id, Room.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if room is None:
        raise ResourceNotFoundException("facility", room_id)
    if req.name is not None:
        room.name = req.name.strip()
    if req.code is not None:
        room.code = req.code.strip().upper()
    if req.room_type is not None:
        room.room_type = req.room_type.value
    if req.capacity is not None:
        room.capacity = req.capacity
    record_audit_log(
        db,
        audit,
        action="ROOM_UPDATED",
        resource_type="Room",
        resource_id=room.id,
        diff_payload={"code": room.code, "name": room.name},
    )
    await db.commit()
    return RoomResponse.model_validate(room)


async def delete_room(
    db: AsyncSession, school_id: UUID, room_id: UUID, audit: AuditContext
) -> None:
    room = (
        await db.execute(
            select(Room).where(
                Room.id == room_id, Room.school_id == school_id, Room.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if room is None:
        raise ResourceNotFoundException("facility", room_id)
    room.deleted_at = _now_utc()
    record_audit_log(
        db,
        audit,
        action="ROOM_DELETED",
        resource_type="Room",
        resource_id=room.id,
        diff_payload={"code": room.code},
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Subject Scheduling Rules
# ---------------------------------------------------------------------------


async def list_scheduling_rules(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID | None = None
) -> list[SubjectSchedulingRuleResponse]:
    stmt = select(SubjectSchedulingRule).where(
        SubjectSchedulingRule.school_id == school_id,
        SubjectSchedulingRule.deleted_at.is_(None),
    )
    if academic_session_id is not None:
        stmt = stmt.where(SubjectSchedulingRule.academic_session_id == academic_session_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [SubjectSchedulingRuleResponse.model_validate(r) for r in rows]


async def upsert_scheduling_rule(
    db: AsyncSession,
    school_id: UUID,
    req: SubjectSchedulingRuleUpsertRequest,
    audit: AuditContext,
) -> SubjectSchedulingRuleResponse:
    if req.department_id is not None and req.academic_level_id is None:
        raise ValidationException(
            "Please select an academic level when specifying a department-level rule."
        )
    stmt = select(SubjectSchedulingRule).where(
        SubjectSchedulingRule.school_id == school_id,
        SubjectSchedulingRule.academic_session_id == req.academic_session_id,
        SubjectSchedulingRule.subject_id == req.subject_id,
        SubjectSchedulingRule.deleted_at.is_(None),
    )
    if req.academic_level_id is None:
        stmt = stmt.where(SubjectSchedulingRule.academic_level_id.is_(None))
    else:
        stmt = stmt.where(SubjectSchedulingRule.academic_level_id == req.academic_level_id)
    if req.department_id is None:
        stmt = stmt.where(SubjectSchedulingRule.department_id.is_(None))
    else:
        stmt = stmt.where(SubjectSchedulingRule.department_id == req.department_id)

    rule = (await db.execute(stmt)).scalar_one_or_none()
    if rule is None:
        rule = SubjectSchedulingRule(
            school_id=school_id,
            academic_session_id=req.academic_session_id,
            academic_level_id=req.academic_level_id,
            department_id=req.department_id,
            subject_id=req.subject_id,
        )
        db.add(rule)

    rule.periods_per_week = req.periods_per_week
    rule.double_periods_per_week = req.double_periods_per_week
    rule.allow_double_period_split = req.allow_double_period_split
    rule.max_periods_per_day = req.max_periods_per_day
    rule.prefer_morning = req.prefer_morning
    rule.preferred_room_id = req.preferred_room_id
    rule.room_only_for_double_periods = req.room_only_for_double_periods
    await db.flush()

    record_audit_log(
        db,
        audit,
        action="SCHEDULING_RULE_UPSERTED",
        resource_type="SubjectSchedulingRule",
        resource_id=rule.id,
        diff_payload={
            "subject_id": str(rule.subject_id),
            "periods_per_week": rule.periods_per_week,
            "double_periods_per_week": rule.double_periods_per_week,
        },
    )
    await db.commit()
    return SubjectSchedulingRuleResponse.model_validate(rule)


async def delete_scheduling_rule(
    db: AsyncSession, school_id: UUID, rule_id: UUID, audit: AuditContext
) -> None:
    rule = (
        await db.execute(
            select(SubjectSchedulingRule).where(
                SubjectSchedulingRule.id == rule_id,
                SubjectSchedulingRule.school_id == school_id,
                SubjectSchedulingRule.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if rule is None:
        raise ResourceNotFoundException("scheduling rule", rule_id)
    rule.deleted_at = _now_utc()
    record_audit_log(
        db,
        audit,
        action="SCHEDULING_RULE_DELETED",
        resource_type="SubjectSchedulingRule",
        resource_id=rule.id,
        diff_payload={},
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Sync Groups (JOINT_CLASS / PARALLEL_SPLIT)
# ---------------------------------------------------------------------------



async def list_sync_groups(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID | None = None
) -> list[SyncGroupResponse]:
    stmt = (
        select(TimetableSyncGroup)
        .options(selectinload(TimetableSyncGroup.items))
        .where(
            TimetableSyncGroup.school_id == school_id,
            TimetableSyncGroup.deleted_at.is_(None),
        )
    )
    if academic_session_id is not None:
        stmt = stmt.where(TimetableSyncGroup.academic_session_id == academic_session_id)
    rows = (await db.execute(stmt.order_by(TimetableSyncGroup.name))).scalars().all()
    return [_serialize_sync_group(r) for r in rows]


async def create_sync_group(
    db: AsyncSession, school_id: UUID, req: SyncGroupCreateRequest, audit: AuditContext
) -> SyncGroupResponse:
    sg = TimetableSyncGroup(
        school_id=school_id,
        academic_session_id=req.academic_session_id,
        name=req.name.strip(),
        sync_type=req.sync_type.value,
    )
    db.add(sg)
    await db.flush()
    for csid in dict.fromkeys(req.class_subject_ids):
        db.add(
            TimetableSyncGroupItem(school_id=school_id, sync_group_id=sg.id, class_subject_id=csid)
        )
    record_audit_log(
        db,
        audit,
        action="SYNC_GROUP_CREATED",
        resource_type="TimetableSyncGroup",
        resource_id=sg.id,
        diff_payload={"name": sg.name, "sync_type": sg.sync_type},
    )
    await db.commit()
    refreshed = (
        await db.execute(
            select(TimetableSyncGroup)
            .options(selectinload(TimetableSyncGroup.items))
            .where(TimetableSyncGroup.id == sg.id)
        )
    ).scalar_one()
    return _serialize_sync_group(refreshed)


async def update_sync_group(
    db: AsyncSession,
    school_id: UUID,
    sync_group_id: UUID,
    req: SyncGroupUpdateRequest,
    audit: AuditContext,
) -> SyncGroupResponse:
    sg = (
        await db.execute(
            select(TimetableSyncGroup)
            .options(selectinload(TimetableSyncGroup.items))
            .where(
                TimetableSyncGroup.id == sync_group_id,
                TimetableSyncGroup.school_id == school_id,
                TimetableSyncGroup.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if sg is None:
        raise ResourceNotFoundException("sync group", sync_group_id)
    if req.name is not None:
        sg.name = req.name.strip()
    if req.class_subject_ids is not None:
        now = _now_utc()
        for item in sg.items:
            if item.deleted_at is None:
                item.deleted_at = now
        await db.flush()
        for csid in dict.fromkeys(req.class_subject_ids):
            db.add(
                TimetableSyncGroupItem(
                    school_id=school_id, sync_group_id=sg.id, class_subject_id=csid
                )
            )
    record_audit_log(
        db,
        audit,
        action="SYNC_GROUP_UPDATED",
        resource_type="TimetableSyncGroup",
        resource_id=sg.id,
        diff_payload={"name": sg.name},
    )
    await db.commit()
    refreshed = (
        await db.execute(
            select(TimetableSyncGroup)
            .options(selectinload(TimetableSyncGroup.items))
            .where(TimetableSyncGroup.id == sg.id)
        )
    ).scalar_one()
    return _serialize_sync_group(refreshed)


async def delete_sync_group(
    db: AsyncSession, school_id: UUID, sync_group_id: UUID, audit: AuditContext
) -> None:
    sg = (
        await db.execute(
            select(TimetableSyncGroup)
            .options(selectinload(TimetableSyncGroup.items))
            .where(
                TimetableSyncGroup.id == sync_group_id,
                TimetableSyncGroup.school_id == school_id,
                TimetableSyncGroup.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if sg is None:
        raise ResourceNotFoundException("sync group", sync_group_id)
    now = _now_utc()
    sg.deleted_at = now
    for item in sg.items:
        if item.deleted_at is None:
            item.deleted_at = now
    record_audit_log(
        db,
        audit,
        action="SYNC_GROUP_DELETED",
        resource_type="TimetableSyncGroup",
        resource_id=sg.id,
        diff_payload={"name": sg.name},
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Teacher Availabilities
# ---------------------------------------------------------------------------


async def list_teacher_availabilities(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID | None = None
) -> list[TeacherAvailabilityResponse]:
    stmt = select(TeacherAvailability).where(
        TeacherAvailability.school_id == school_id,
        TeacherAvailability.deleted_at.is_(None),
    )
    if academic_session_id is not None:
        stmt = stmt.where(TeacherAvailability.academic_session_id == academic_session_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [TeacherAvailabilityResponse.model_validate(r) for r in rows]


async def upsert_teacher_availability(
    db: AsyncSession,
    school_id: UUID,
    req: TeacherAvailabilityUpsertRequest,
    audit: AuditContext,
) -> TeacherAvailabilityResponse:
    avail = TeacherAvailability(
        school_id=school_id,
        academic_session_id=req.academic_session_id,
        teacher_id=req.teacher_id,
        day_of_week=req.day_of_week,
        start_time=req.start_time,
        end_time=req.end_time,
        availability_type=req.availability_type.value,
        max_periods_per_day=req.max_periods_per_day,
        max_periods_per_week=req.max_periods_per_week,
        max_consecutive_periods=req.max_consecutive_periods,
        min_gap_minutes_between_categories=req.min_gap_minutes_between_categories,
    )
    db.add(avail)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="TEACHER_AVAILABILITY_CREATED",
        resource_type="TeacherAvailability",
        resource_id=avail.id,
        diff_payload={"teacher_id": str(avail.teacher_id), "type": avail.availability_type},
    )
    await db.commit()
    return TeacherAvailabilityResponse.model_validate(avail)


async def delete_teacher_availability(
    db: AsyncSession, school_id: UUID, availability_id: UUID, audit: AuditContext
) -> None:
    row = (
        await db.execute(
            select(TeacherAvailability).where(
                TeacherAvailability.id == availability_id,
                TeacherAvailability.school_id == school_id,
                TeacherAvailability.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ResourceNotFoundException("teacher availability", availability_id)
    row.deleted_at = _now_utc()
    record_audit_log(
        db,
        audit,
        action="TEACHER_AVAILABILITY_DELETED",
        resource_type="TeacherAvailability",
        resource_id=row.id,
        diff_payload={},
    )
    await db.commit()


# ---------------------------------------------------------------------------
# Timetables (Schedules), Generation, Manual Edits, Publish, Clone & Views
# ---------------------------------------------------------------------------


