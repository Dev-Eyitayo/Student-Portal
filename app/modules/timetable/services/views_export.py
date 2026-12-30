"""Timetable grid views, natural-language assistant, and exports."""

import re
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
)
from app.modules.identity.models import User
from app.modules.subjects.models import (
    ClassSubject,
    Subject,
    SubjectOffering,
)
from app.modules.timetable.models import (
    BellSchedule,
    Room,
    Timetable,
    TimetableEntry,
    TimetableSlot,
)
from app.modules.timetable.schemas import (
    AssistantActionPreview,
    TimetableEntryView,
    TimetableGridResponse,
    TimetableMasterGridResponse,
    TimetableResponse,
    TimetableSlotResponse,
)
from app.modules.timetable.services.helpers import _get_timetable_or_404


async def _build_entry_views(
    db: AsyncSession,
    school_id: UUID,
    tt: Timetable,
    *,
    class_group_id: UUID | None = None,
    teacher_id: UUID | None = None,
) -> tuple[list[TimetableSlotResponse], list[TimetableEntryView], list[dict[str, Any]]]:
    term = (
        await db.execute(select(AcademicTerm).where(AcademicTerm.id == tt.academic_term_id))
    ).scalar_one()

    stmt = (
        select(TimetableEntry)
        .options(selectinload(TimetableEntry.entry_teachers))
        .where(
            TimetableEntry.timetable_id == tt.id,
            TimetableEntry.school_id == school_id,
            TimetableEntry.deleted_at.is_(None),
        )
    )
    if class_group_id is not None:
        stmt = stmt.where(TimetableEntry.class_group_id == class_group_id)
    if teacher_id is not None:
        stmt = stmt.where(TimetableEntry.teacher_id == teacher_id)

    entries = (await db.execute(stmt)).scalars().all()
    if (class_group_id is not None or teacher_id is not None) and not entries:
        cgs = {}
        levels = {}
        cs_map = {}
        off_map = {}
        subj_map = {}
        users = {}
        rooms = {}
    elif class_group_id is not None or teacher_id is not None:
        entry_cg_ids = list({e.class_group_id for e in entries})
        entry_cs_ids = list({e.class_subject_id for e in entries})
        entry_room_ids = list({e.room_id for e in entries if e.room_id is not None})
        entry_user_ids = list(
            {e.teacher_id for e in entries}
            | {et.teacher_id for e in entries for et in e.entry_teachers}
        )
        cgs = {
            cg.id: cg
            for cg in (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.id.in_(entry_cg_ids),
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        }
        entry_level_ids = list({cg.academic_level_id for cg in cgs.values()})
        levels = (
            {
                lvl.id: lvl
                for lvl in (
                    await db.execute(
                        select(AcademicLevel).where(
                            AcademicLevel.school_id == school_id,
                            AcademicLevel.id.in_(entry_level_ids),
                            AcademicLevel.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            if entry_level_ids
            else {}
        )
        cs_map = {
            cs.id: cs
            for cs in (
                await db.execute(
                    select(ClassSubject).where(
                        ClassSubject.school_id == school_id,
                        ClassSubject.id.in_(entry_cs_ids),
                        ClassSubject.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        }
        entry_off_ids = list({cs.subject_offering_id for cs in cs_map.values()})
        off_map = (
            {
                o.id: o
                for o in (
                    await db.execute(
                        select(SubjectOffering).where(
                            SubjectOffering.school_id == school_id,
                            SubjectOffering.id.in_(entry_off_ids),
                            SubjectOffering.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            if entry_off_ids
            else {}
        )
        entry_subj_ids = list({o.subject_id for o in off_map.values()})
        subj_map = (
            {
                s.id: s
                for s in (
                    await db.execute(
                        select(Subject).where(
                            Subject.school_id == school_id,
                            Subject.id.in_(entry_subj_ids),
                            Subject.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            if entry_subj_ids
            else {}
        )
        users = (
            {
                u.id: u
                for u in (
                    await db.execute(
                        select(User).where(
                            User.school_id == school_id,
                            User.id.in_(entry_user_ids),
                            User.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            if entry_user_ids
            else {}
        )
        rooms = (
            {
                r.id: r
                for r in (
                    await db.execute(
                        select(Room).where(
                            Room.school_id == school_id,
                            Room.id.in_(entry_room_ids),
                            Room.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            }
            if entry_room_ids
            else {}
        )
    else:
        cgs = {
            cg.id: cg
            for cg in (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.academic_session_id == term.academic_session_id,
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        }
        levels = {
            lvl.id: lvl
            for lvl in (
                await db.execute(
                    select(AcademicLevel).where(
                        AcademicLevel.school_id == school_id, AcademicLevel.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        }
        cs_map = {
            cs.id: cs
            for cs in (
                await db.execute(
                    select(ClassSubject).where(
                        ClassSubject.school_id == school_id, ClassSubject.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        }
        off_map = {
            o.id: o
            for o in (
                await db.execute(
                    select(SubjectOffering).where(
                        SubjectOffering.school_id == school_id, SubjectOffering.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        }
        subj_map = {
            s.id: s
            for s in (
                await db.execute(
                    select(Subject).where(
                        Subject.school_id == school_id, Subject.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        }
        users = {
            u.id: u
            for u in (
                await db.execute(
                    select(User).where(User.school_id == school_id, User.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        }
        rooms = {
            r.id: r
            for r in (
                await db.execute(
                    select(Room).where(Room.school_id == school_id, Room.deleted_at.is_(None))
                )
            )
            .scalars()
            .all()
        }
    # A single class arm follows exactly one bell schedule: the academic-level
    # override if one exists, else the category-wide default (same precedence
    # used when solving). Without this, two different schedules' independently
    # numbered periods (e.g. a JSS default plus an SS2 override) get merged
    # into one grid, producing duplicate/overlapping "Period 1", "Period 2"...
    # columns. Teacher and master views legitimately span multiple schedules,
    # so this filter only applies when a single class_group_id is requested.
    resolved_bell_schedule_id: UUID | None = None
    bell_schedule_filter_active = False
    if class_group_id is not None:
        bell_schedule_filter_active = True
        cg = cgs.get(class_group_id)
        if cg is None:
            cg = (
                await db.execute(
                    select(ClassGroup).where(
                        ClassGroup.school_id == school_id,
                        ClassGroup.id == class_group_id,
                        ClassGroup.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
        lvl = levels.get(cg.academic_level_id) if cg else None
        if lvl is None and cg is not None:
            lvl = (
                await db.execute(
                    select(AcademicLevel).where(
                        AcademicLevel.school_id == school_id,
                        AcademicLevel.id == cg.academic_level_id,
                        AcademicLevel.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
        if lvl is not None:
            bell_schedules = (
                (
                    await db.execute(
                        select(BellSchedule).where(
                            BellSchedule.school_id == school_id,
                            BellSchedule.academic_session_id == term.academic_session_id,
                            BellSchedule.is_active.is_(True),
                            BellSchedule.deleted_at.is_(None),
                        )
                    )
                )
                .scalars()
                .all()
            )
            schedule_by_level = {
                s.academic_level_id: s for s in bell_schedules if s.academic_level_id is not None
            }
            schedule_by_cat = {
                s.level_category: s for s in bell_schedules if s.academic_level_id is None
            }
            resolved = schedule_by_level.get(lvl.id) or schedule_by_cat.get(lvl.category)
            if resolved is not None:
                resolved_bell_schedule_id = resolved.id

    if bell_schedule_filter_active and resolved_bell_schedule_id is None:
        slots: list[TimetableSlot] = []
    else:
        slot_stmt = (
            select(TimetableSlot)
            .join(BellSchedule, BellSchedule.id == TimetableSlot.bell_schedule_id)
            .where(
                TimetableSlot.school_id == school_id,
                TimetableSlot.deleted_at.is_(None),
                BellSchedule.academic_session_id == term.academic_session_id,
                BellSchedule.deleted_at.is_(None),
            )
        )
        if resolved_bell_schedule_id is not None:
            slot_stmt = slot_stmt.where(TimetableSlot.bell_schedule_id == resolved_bell_schedule_id)
        slots = (
            (
                await db.execute(
                    slot_stmt.order_by(TimetableSlot.day_of_week, TimetableSlot.period_order)
                )
            )
            .scalars()
            .all()
        )
    slots_by_id = {s.id: s for s in slots}

    views: list[TimetableEntryView] = []
    for e in entries:
        cg = cgs.get(e.class_group_id)
        cs = cs_map.get(e.class_subject_id)
        off = off_map.get(cs.subject_offering_id) if cs else None
        subj = subj_map.get(off.subject_id) if off else None
        lvl = levels.get(cg.academic_level_id) if cg else None
        slot = slots_by_id.get(e.timetable_slot_id)
        if cg is None or subj is None or slot is None or lvl is None:
            continue
        tids = [et.teacher_id for et in e.entry_teachers if et.deleted_at is None]
        if not tids and e.teacher_id:
            tids = [e.teacher_id]
        t_names = [
            f"{users[tid].first_name} {users[tid].last_name}" for tid in tids if tid in users
        ]
        room = rooms.get(e.room_id) if e.room_id else None
        views.append(
            TimetableEntryView(
                id=e.id,
                class_group_id=cg.id,
                class_group_name=cg.display_name,
                level_category=lvl.category,
                class_subject_id=e.class_subject_id,
                subject_id=subj.id,
                subject_code=subj.code,
                subject_name=subj.name,
                teacher_id=e.teacher_id,
                teacher_name=t_names[0] if t_names else None,
                teacher_names=t_names,
                timetable_slot_id=slot.id,
                day_of_week=slot.day_of_week,
                period_order=slot.period_order,
                slot_label=slot.label,
                start_time=slot.start_time,
                end_time=slot.end_time,
                room_id=e.room_id,
                room_name=room.name if room else None,
                sync_group_id=e.sync_group_id,
                is_double_period_part=e.is_double_period_part,
                double_period_pair_id=e.double_period_pair_id,
                is_pinned=e.is_pinned,
            )
        )

    cg_summaries = [
        {
            "id": str(cg.id),
            "display_name": cg.display_name,
            "level_category": levels[cg.academic_level_id].category
            if cg.academic_level_id in levels
            else "SECONDARY",
        }
        for cg in sorted(cgs.values(), key=lambda x: x.display_name)
    ]
    return [TimetableSlotResponse.model_validate(s) for s in slots], views, cg_summaries


async def get_class_group_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, class_group_id: UUID
) -> TimetableGridResponse:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    slots, entries, _ = await _build_entry_views(db, school_id, tt, class_group_id=class_group_id)
    return TimetableGridResponse(
        timetable=TimetableResponse.model_validate(tt),
        slots=slots,
        entries=entries,
    )


async def get_teacher_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID, teacher_id: UUID
) -> TimetableGridResponse:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    slots, entries, _ = await _build_entry_views(db, school_id, tt, teacher_id=teacher_id)
    return TimetableGridResponse(
        timetable=TimetableResponse.model_validate(tt),
        slots=slots,
        entries=entries,
    )


async def get_master_timetable(
    db: AsyncSession, school_id: UUID, timetable_id: UUID
) -> TimetableMasterGridResponse:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    slots, entries, cg_summaries = await _build_entry_views(db, school_id, tt)
    return TimetableMasterGridResponse(
        timetable=TimetableResponse.model_validate(tt),
        class_groups=cg_summaries,
        slots=slots,
        entries=entries,
    )


# ---------------------------------------------------------------------------
# $0 Natural Language Constraint Assistant (Deterministic Intent Parser)
# ---------------------------------------------------------------------------

_DAY_MAP = {
    "monday": 1,
    "mon": 1,
    "tuesday": 2,
    "tue": 2,
    "wednesday": 3,
    "wed": 3,
    "thursday": 4,
    "thu": 4,
    "friday": 5,
    "fri": 5,
    "saturday": 6,
    "sat": 6,
}


async def parse_natural_language_constraint(
    db: AsyncSession, school_id: UUID, academic_session_id: UUID, prompt: str
) -> AssistantActionPreview:
    lower = prompt.strip().lower()

    # 1. Morning preference for subject(s)
    if "morning" in lower and (
        "put" in lower or "prefer" in lower or "schedule" in lower or "before break" in lower
    ):
        subjects = (
            (
                await db.execute(
                    select(Subject).where(
                        Subject.school_id == school_id, Subject.deleted_at.is_(None)
                    )
                )
            )
            .scalars()
            .all()
        )
        matched_subjs = [
            s
            for s in subjects
            if s.name.lower() in lower or s.code.lower() in re.findall(r"\b[a-z]{2,5}\b", lower)
        ]
        if matched_subjs:
            subj = matched_subjs[0]
            return AssistantActionPreview(
                action_type="UPSERT_SUBJECT_RULE",
                summary=f"Prefer morning slots for {subj.name} ({subj.code}).",
                confidence="HIGH",
                payload={
                    "academic_session_id": str(academic_session_id),
                    "subject_id": str(subj.id),
                    "prefer_morning": True,
                    "periods_per_week": 4 if subj.code in ("ENG", "MTH") else 2,
                    "double_periods_per_week": 1 if subj.code in ("ENG", "MTH") else 0,
                },
            )

    # 2. Teacher unavailable on a day / max periods per day
    users = (
        (
            await db.execute(
                select(User).where(
                    User.school_id == school_id, User.is_active.is_(True), User.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    matched_teacher = next(
        (u for u in users if u.first_name.lower() in lower or u.last_name.lower() in lower),
        None,
    )
    if matched_teacher is not None:
        matched_day = next(
            (num for name, num in _DAY_MAP.items() if re.search(rf"\b{name}\b", lower)), None
        )
        max_match = re.search(r"(?:max|maximum|more than|at most)\s+(\d+)\s+period", lower)
        if matched_day is not None and (
            "not" in lower
            or "shouldn't" in lower
            or "unavailable" in lower
            or "off" in lower
            or "can't" in lower
        ):
            day_label = next(
                k.capitalize() for k, v in _DAY_MAP.items() if v == matched_day and len(k) > 3
            )
            return AssistantActionPreview(
                action_type="CREATE_TEACHER_AVAILABILITY",
                summary=(
                    f"Mark {matched_teacher.first_name} {matched_teacher.last_name} "
                    f"as unavailable on {day_label}s."
                ),
                confidence="HIGH",
                payload={
                    "academic_session_id": str(academic_session_id),
                    "teacher_id": str(matched_teacher.id),
                    "day_of_week": matched_day,
                    "availability_type": "UNAVAILABLE",
                },
            )
        if max_match:
            cap = int(max_match.group(1))
            return AssistantActionPreview(
                action_type="CREATE_TEACHER_AVAILABILITY",
                summary=(
                    f"Cap {matched_teacher.first_name} {matched_teacher.last_name} "
                    f"to at most {cap} periods per day."
                ),
                confidence="HIGH",
                payload={
                    "academic_session_id": str(academic_session_id),
                    "teacher_id": str(matched_teacher.id),
                    "availability_type": "LOAD_CAP",
                    "max_periods_per_day": cap,
                },
            )

    return AssistantActionPreview(
        action_type="UNSUPPORTED",
        summary=(
            "I couldn't confidently match a teacher, subject, or day in that request. "
            "Try e.g. 'Mr. Ade shouldn't teach on Friday', 'Mrs. Bello max 4 periods per day', "
            "or 'Put Mathematics in the morning'."
        ),
        confidence="LOW",
        warnings=["Use the Rules or Teacher Availability tabs for custom configurations."],
    )


async def export_timetable(
    db: AsyncSession,
    school_id: UUID,
    timetable_id: UUID,
    *,
    export_format: str,
    scope: str,
    class_group_id: UUID | None = None,
    teacher_id: UUID | None = None,
    level_category: str | None = None,
) -> tuple[bytes, str, str]:
    """Generate a server-side XLSX, PDF, or DOCX timetable export."""
    from app.modules.identity.models import School
    from app.modules.timetable.export import (
        build_timetable_docx,
        build_timetable_pdf,
        build_timetable_xlsx,
    )

    fmt = export_format.lower()
    if fmt not in {"xlsx", "pdf", "docx"}:
        raise ValidationException("Unsupported export format. Choose xlsx, pdf, or docx.")

    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    school = await db.scalar(select(School).where(School.id == school_id))
    school_name = school.name if school else "School"
    subtitle = f"{tt.name} ({tt.status.replace('_', ' ').title()})"

    if scope == "class_group":
        if not class_group_id:
            raise ValidationException("Please select a class arm to export.")
        cg = await db.scalar(
            select(ClassGroup).where(
                ClassGroup.id == class_group_id,
                ClassGroup.school_id == school_id,
                ClassGroup.deleted_at.is_(None),
            )
        )
        if not cg:
            raise ResourceNotFoundException("Class arm", str(class_group_id))
        slots, entries, _ = await _build_entry_views(
            db, school_id, tt, class_group_id=class_group_id
        )
        title = f"{cg.display_name} Timetable"
        class_groups: list[dict[str, Any]] | None = None
    elif scope == "teacher":
        if not teacher_id:
            raise ValidationException("Teacher ID is required for teacher timetable export.")
        teacher = await db.scalar(
            select(User).where(
                User.id == teacher_id,
                User.school_id == school_id,
                User.deleted_at.is_(None),
            )
        )
        if not teacher:
            raise ResourceNotFoundException("Staff member", str(teacher_id))
        teacher_label = f"{teacher.first_name} {teacher.last_name}".strip()
        slots, entries, _ = await _build_entry_views(db, school_id, tt, teacher_id=teacher_id)
        title = f"{teacher_label} Schedule"
        class_groups = None
    elif scope == "master":
        slots, entries, cg_summaries = await _build_entry_views(db, school_id, tt)
        if level_category and level_category != "ALL":
            cg_summaries = [g for g in cg_summaries if g.get("level_category") == level_category]
            allowed_ids = {str(g["id"]) for g in cg_summaries}
            entries = [e for e in entries if str(e.class_group_id) in allowed_ids]
            entry_slot_ids = {str(e.timetable_slot_id) for e in entries}
            matching_schedule_ids = {
                s.bell_schedule_id for s in slots if str(s.id) in entry_slot_ids
            }
            if matching_schedule_ids:
                slots = [s for s in slots if s.bell_schedule_id in matching_schedule_ids]
        title = "Master Timetable"
        class_groups = cg_summaries
    else:
        raise ValidationException("Invalid export scope. Choose master, class_group, or teacher.")

    import asyncio

    builders = {
        "xlsx": build_timetable_xlsx,
        "pdf": build_timetable_pdf,
        "docx": build_timetable_docx,
    }
    file_bytes = await asyncio.to_thread(
        builders[fmt],
        school_name=school_name,
        title=title,
        subtitle=subtitle,
        slots=slots,
        entries=entries,
        scope=scope,
        class_groups=class_groups,
    )
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "timetable"
    filename = f"{slug}.{fmt}"
    media_types = {
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
    return file_bytes, filename, media_types[fmt]
