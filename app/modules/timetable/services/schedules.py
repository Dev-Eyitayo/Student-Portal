"""Timetable CRUD, manual entry moves, publishing, and cloning."""

from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicTerm,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import User
from app.modules.timetable.engine import (
    SolvedEntry,
    validate_manual_move,
)
from app.modules.timetable.models import (
    Timetable,
    TimetableEntry,
    TimetableEntryTeacher,
    TimetableSlot,
)
from app.modules.timetable.schemas import (
    TimetableCreateRequest,
    TimetableEntryMoveValidateRequest,
    TimetableEntryMoveValidateResponse,
    TimetableEntryUpdateRequest,
    TimetableResponse,
)
from app.modules.timetable.services.generation import _load_solver_context
from app.modules.timetable.services.helpers import (
    _get_timetable_or_404,
    _now_utc,
)


async def list_timetables(
    db: AsyncSession, school_id: UUID, academic_term_id: UUID | None = None
) -> list[TimetableResponse]:
    stmt = select(Timetable).where(Timetable.school_id == school_id, Timetable.deleted_at.is_(None))
    if academic_term_id is not None:
        stmt = stmt.where(Timetable.academic_term_id == academic_term_id)
    rows = (await db.execute(stmt.order_by(Timetable.created_at.desc()))).scalars().all()
    return [TimetableResponse.model_validate(r) for r in rows]


async def create_timetable(
    db: AsyncSession, school_id: UUID, req: TimetableCreateRequest, audit: AuditContext
) -> TimetableResponse:
    term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == req.academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if term is None:
        raise ResourceNotFoundException("academic term", req.academic_term_id)

    tt = Timetable(
        school_id=school_id,
        academic_term_id=req.academic_term_id,
        name=req.name.strip(),
        status="DRAFT",
        generation_status="IDLE",
        version=1,
    )
    db.add(tt)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="TIMETABLE_CREATED",
        resource_type="Timetable",
        resource_id=tt.id,
        diff_payload={"name": tt.name, "academic_term_id": str(tt.academic_term_id)},
    )
    await db.commit()
    return TimetableResponse.model_validate(tt)


async def get_timetable(db: AsyncSession, school_id: UUID, timetable_id: UUID) -> TimetableResponse:
    return TimetableResponse.model_validate(
        await _get_timetable_or_404(db, school_id, timetable_id)
    )


async def delete_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, audit: AuditContext
) -> None:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    if tt.status == "PUBLISHED":
        raise ConflictException(
            message="Published timetables cannot be deleted. Archive or clone it into a new draft instead.",
            code="TIMETABLE_PUBLISHED_LOCKED",
        )
    tt.deleted_at = _now_utc()
    record_audit_log(
        db,
        audit,
        action="TIMETABLE_DELETED",
        resource_type="Timetable",
        resource_id=tt.id,
        diff_payload={"name": tt.name},
    )
    await db.commit()



async def validate_entry_move(
    db: AsyncSession,
    school_id: UUID,
    timetable_id: UUID,
    entry_id: UUID,
    req: TimetableEntryMoveValidateRequest,
) -> TimetableEntryMoveValidateResponse:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    entry = (
        await db.execute(
            select(TimetableEntry).where(
                TimetableEntry.id == entry_id,
                TimetableEntry.timetable_id == tt.id,
                TimetableEntry.school_id == school_id,
                TimetableEntry.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise ResourceNotFoundException("timetable entry", entry_id)

    ctx = await _load_solver_context(db, school_id, tt)
    slots_by_id = {s.id: s for s in ctx["slot_specs"]}
    cs_by_id = {cs.class_subject_id: cs for cs in ctx["cs_specs"]}
    target_slot = slots_by_id.get(req.target_slot_id)
    moving_cs = cs_by_id.get(entry.class_subject_id)
    if target_slot is None or moving_cs is None:
        raise ResourceNotFoundException("timetable slot", req.target_slot_id)

    target_second_slot = None
    if entry.double_period_pair_id is not None:
        target_second_slot = next(
            (
                s
                for s in ctx["slot_specs"]
                if s.bell_schedule_id == target_slot.bell_schedule_id
                and s.day_of_week == target_slot.day_of_week
                and s.period_order == target_slot.period_order + 1
            ),
            None,
        )

    other_entries = (
        (
            await db.execute(
                select(TimetableEntry)
                .options(selectinload(TimetableEntry.entry_teachers))
                .where(
                    TimetableEntry.timetable_id == tt.id,
                    TimetableEntry.school_id == school_id,
                    TimetableEntry.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    solved_existing = [
        SolvedEntry(
            class_group_id=e.class_group_id,
            class_subject_id=e.class_subject_id,
            teacher_ids=tuple(et.teacher_id for et in e.entry_teachers if et.deleted_at is None)
            or ((e.teacher_id,) if e.teacher_id else ()),
            timetable_slot_id=e.timetable_slot_id,
            room_id=e.room_id,
            sync_group_id=e.sync_group_id,
            is_double_period_part=e.is_double_period_part,
            double_period_pair_id=e.double_period_pair_id,
            is_pinned=e.is_pinned,
        )
        for e in other_entries
        if e.id != entry.id
        and (
            entry.double_period_pair_id is None
            or e.double_period_pair_id != entry.double_period_pair_id
        )
    ]

    diags = validate_manual_move(
        target_slot=target_slot,
        moving_cs=moving_cs,
        existing_entries=solved_existing,
        slots_by_id=slots_by_id,
        cs_by_id=cs_by_id,
        teacher_constraints=ctx["teacher_constraints"],
        sync_groups=ctx["sync_specs"],
        target_second_slot=target_second_slot,
        moving_room_id=req.target_room_id if req.target_room_id is not None else entry.room_id,
    )
    return TimetableEntryMoveValidateResponse(
        valid=len(diags) == 0,
        conflicts=[{"code": d.code, "message": d.message} for d in diags],
    )


async def update_timetable_entry(
    db: AsyncSession,
    school_id: UUID,
    timetable_id: UUID,
    entry_id: UUID,
    req: TimetableEntryUpdateRequest,
    audit: AuditContext,
) -> list[TimetableEntry]:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    if tt.status == "PUBLISHED":
        raise ConflictException(
            message="This timetable is already published. Clone it into a new draft to make changes.",
            code="TIMETABLE_PUBLISHED_LOCKED",
        )
    entry = (
        await db.execute(
            select(TimetableEntry).where(
                TimetableEntry.id == entry_id,
                TimetableEntry.timetable_id == tt.id,
                TimetableEntry.school_id == school_id,
                TimetableEntry.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise ResourceNotFoundException("timetable entry", entry_id)

    paired_entries = [entry]
    if entry.double_period_pair_id is not None:
        paired_entries = list(
            (
                await db.execute(
                    select(TimetableEntry).where(
                        TimetableEntry.timetable_id == tt.id,
                        TimetableEntry.double_period_pair_id == entry.double_period_pair_id,
                        TimetableEntry.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )

    if req.is_pinned is not None:
        for pe in paired_entries:
            pe.is_pinned = req.is_pinned
    if req.room_id is not None:
        for pe in paired_entries:
            pe.room_id = req.room_id

    if req.timetable_slot_id is not None and req.timetable_slot_id != entry.timetable_slot_id:
        validation = await validate_entry_move(
            db,
            school_id,
            timetable_id,
            entry_id,
            TimetableEntryMoveValidateRequest(
                target_slot_id=req.timetable_slot_id, target_room_id=req.room_id
            ),
        )
        if not validation.valid:
            raise ConflictException(
                message=validation.conflicts[0]["message"],
                code=validation.conflicts[0]["code"],
            )
        target_slot = (
            await db.execute(select(TimetableSlot).where(TimetableSlot.id == req.timetable_slot_id))
        ).scalar_one()
        if len(paired_entries) == 2:
            second_slot = (
                await db.execute(
                    select(TimetableSlot).where(
                        TimetableSlot.bell_schedule_id == target_slot.bell_schedule_id,
                        TimetableSlot.day_of_week == target_slot.day_of_week,
                        TimetableSlot.period_order == target_slot.period_order + 1,
                        TimetableSlot.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if second_slot is None:
                raise ConflictException(
                    message="Double periods require two consecutive teaching slots.",
                    code="DOUBLE_PERIOD_NO_SECOND_SLOT",
                )
            paired_entries[0].timetable_slot_id = target_slot.id
            paired_entries[1].timetable_slot_id = second_slot.id
        else:
            entry.timetable_slot_id = target_slot.id

    record_audit_log(
        db,
        audit,
        action="TIMETABLE_ENTRY_UPDATED",
        resource_type="TimetableEntry",
        resource_id=entry.id,
        diff_payload={"is_pinned": entry.is_pinned, "slot_id": str(entry.timetable_slot_id)},
    )
    await db.commit()
    return paired_entries


async def delete_timetable_entry(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, entry_id: UUID, audit: AuditContext
) -> None:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    if tt.status == "PUBLISHED":
        raise ConflictException(
            message="Published timetables cannot be modified.",
            code="TIMETABLE_PUBLISHED_LOCKED",
        )
    entry = (
        await db.execute(
            select(TimetableEntry).where(
                TimetableEntry.id == entry_id,
                TimetableEntry.timetable_id == tt.id,
                TimetableEntry.school_id == school_id,
                TimetableEntry.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if entry is None:
        raise ResourceNotFoundException("timetable entry", entry_id)
    now = _now_utc()
    if entry.double_period_pair_id is not None:
        await db.execute(
            update(TimetableEntry)
            .where(
                TimetableEntry.timetable_id == tt.id,
                TimetableEntry.double_period_pair_id == entry.double_period_pair_id,
            )
            .values(deleted_at=now)
        )
    else:
        entry.deleted_at = now
    record_audit_log(
        db,
        audit,
        action="TIMETABLE_ENTRY_DELETED",
        resource_type="TimetableEntry",
        resource_id=entry.id,
        diff_payload={},
    )
    await db.commit()


async def publish_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, actor: User, audit: AuditContext
) -> TimetableResponse:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    if tt.status == "PUBLISHED":
        return TimetableResponse.model_validate(tt)

    unassigned_count = len(
        (
            await db.execute(
                select(TimetableEntry.id).where(
                    TimetableEntry.timetable_id == tt.id,
                    TimetableEntry.teacher_id.is_(None),
                    TimetableEntry.deleted_at.is_(None),
                )
            )
        ).all()
    )
    if unassigned_count > 0:
        raise ValidationException(
            f"Cannot publish yet: {unassigned_count} timetable slot(s) still have no assigned teacher."
        )

    await db.execute(
        update(Timetable)
        .where(
            Timetable.school_id == school_id,
            Timetable.academic_term_id == tt.academic_term_id,
            Timetable.status == "PUBLISHED",
            Timetable.deleted_at.is_(None),
        )
        .values(status="ARCHIVED")
    )
    tt.status = "PUBLISHED"
    tt.published_at = _now_utc()
    tt.published_by_id = actor.id

    record_audit_log(
        db,
        audit,
        action="TIMETABLE_PUBLISHED",
        resource_type="Timetable",
        resource_id=tt.id,
        diff_payload={"version": tt.version},
    )
    await db.commit()
    return TimetableResponse.model_validate(tt)


async def clone_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, audit: AuditContext
) -> TimetableResponse:
    src = await _get_timetable_or_404(db, school_id, timetable_id)
    clone = Timetable(
        school_id=school_id,
        academic_term_id=src.academic_term_id,
        parent_timetable_id=src.id,
        version=src.version + 1,
        name=f"{src.name} (v{src.version + 1})",
        status="DRAFT",
        generation_status=src.generation_status,
        generation_summary=src.generation_summary,
    )
    db.add(clone)
    await db.flush()

    src_entries = (
        (
            await db.execute(
                select(TimetableEntry)
                .options(selectinload(TimetableEntry.entry_teachers))
                .where(
                    TimetableEntry.timetable_id == src.id,
                    TimetableEntry.school_id == school_id,
                    TimetableEntry.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    pair_remap: dict[UUID, UUID] = {}
    for se in src_entries:
        new_pair = None
        if se.double_period_pair_id is not None:
            new_pair = pair_remap.setdefault(se.double_period_pair_id, uuid4())
        ne = TimetableEntry(
            school_id=school_id,
            timetable_id=clone.id,
            class_group_id=se.class_group_id,
            class_subject_id=se.class_subject_id,
            teacher_id=se.teacher_id,
            timetable_slot_id=se.timetable_slot_id,
            room_id=se.room_id,
            sync_group_id=se.sync_group_id,
            is_double_period_part=se.is_double_period_part,
            double_period_pair_id=new_pair,
            is_pinned=se.is_pinned,
        )
        db.add(ne)
        await db.flush()
        for et in se.entry_teachers:
            if et.deleted_at is None:
                db.add(
                    TimetableEntryTeacher(
                        school_id=school_id, timetable_entry_id=ne.id, teacher_id=et.teacher_id
                    )
                )

    record_audit_log(
        db,
        audit,
        action="TIMETABLE_CLONED",
        resource_type="Timetable",
        resource_id=clone.id,
        diff_payload={"source_id": str(src.id), "version": clone.version},
    )
    await db.commit()
    return TimetableResponse.model_validate(clone)


