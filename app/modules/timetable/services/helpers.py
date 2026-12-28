"""Shared helpers and serializers for Timetable services."""

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ResourceNotFoundException,
)
from app.modules.academic_structure.models import (
    ClassGroup,
)
from app.modules.subjects.models import (
    ClassSubject,
    Subject,
    SubjectOffering,
)
from app.modules.timetable.models import (
    BellSchedule,
    SubjectSchedulingRule,
    Timetable,
    TimetableSyncGroup,
)
from app.modules.timetable.schemas import (
    BellScheduleResponse,
    SyncGroupResponse,
    TimetableSlotResponse,
)


def _now_utc() -> datetime:
    return datetime.now(UTC)


async def _get_bell_schedule_or_404(
    db: AsyncSession, school_id: UUID, schedule_id: UUID
) -> BellSchedule:
    schedule = (
        await db.execute(
            select(BellSchedule)
            .options(selectinload(BellSchedule.slots))
            .where(
                BellSchedule.id == schedule_id,
                BellSchedule.school_id == school_id,
                BellSchedule.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if schedule is None:
        raise ResourceNotFoundException("bell schedule", schedule_id)
    return schedule


def _serialize_bell_schedule(schedule: BellSchedule) -> BellScheduleResponse:
    active_slots = sorted(
        [s for s in schedule.slots if s.deleted_at is None],
        key=lambda s: (s.day_of_week, s.period_order),
    )
    return BellScheduleResponse(
        id=schedule.id,
        school_id=schedule.school_id,
        academic_session_id=schedule.academic_session_id,
        level_category=schedule.level_category,
        academic_level_id=schedule.academic_level_id,
        name=schedule.name,
        is_active=schedule.is_active,
        slots=[TimetableSlotResponse.model_validate(s) for s in active_slots],
    )



def _serialize_sync_group(sg: TimetableSyncGroup) -> SyncGroupResponse:
    return SyncGroupResponse(
        id=sg.id,
        school_id=sg.school_id,
        academic_session_id=sg.academic_session_id,
        name=sg.name,
        sync_type=sg.sync_type,
        class_subject_ids=[item.class_subject_id for item in sg.items if item.deleted_at is None],
    )



async def _get_timetable_or_404(db: AsyncSession, school_id: UUID, timetable_id: UUID) -> Timetable:
    row = (
        await db.execute(
            select(Timetable).where(
                Timetable.id == timetable_id,
                Timetable.school_id == school_id,
                Timetable.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ResourceNotFoundException("timetable", timetable_id)
    return row



def _resolve_rule_for_class_subject(
    rules: list[SubjectSchedulingRule],
    *,
    level_id: UUID,
    department_id: UUID | None,
    subject_id: UUID,
) -> SubjectSchedulingRule | None:
    exact = next(
        (
            r
            for r in rules
            if r.subject_id == subject_id
            and r.academic_level_id == level_id
            and r.department_id == department_id
        ),
        None,
    )
    if exact:
        return exact
    level_only = next(
        (
            r
            for r in rules
            if r.subject_id == subject_id
            and r.academic_level_id == level_id
            and r.department_id is None
        ),
        None,
    )
    if level_only:
        return level_only
    return next(
        (
            r
            for r in rules
            if r.subject_id == subject_id
            and r.academic_level_id is None
            and r.department_id is None
        ),
        None,
    )



_MANUAL_REVIEW_EXPLANATIONS = {
    "TEACHER_BOOKED": (
        "This teacher is double-booked across two different subjects, not two arms of the "
        "same one -- relaxing this automatically risks a real clash. Reassign one of the two "
        "classes to another qualified teacher."
    ),
    "DISJOINT_ELECTIVE_CONFLICT": (
        "These are two electives the same students are registered for -- forcing them into "
        "the same slot would create a real clash in those students' own timetables. Combine "
        "them under Simultaneous Electives if they can share a room, or adjust registrations."
    ),
    "NO_ADJACENT_DOUBLE_SLOT": (
        "There's no free back-to-back pair of periods for this double period. Add an extra "
        "period to the bell schedule or free up an adjacent slot manually."
    ),
    "NO_MATCHING_SLOT_OTHER_SCHEDULE": (
        "The paired class arm uses a different bell schedule with no matching period -- align "
        "both schedules' period times first."
    ),
    "INVALID_DOUBLE_PERIOD_RULE": (
        "This subject's own rule asks for more double periods than its total weekly periods "
        "allow -- fix the rule directly in Subjects & Double Periods."
    ),
    "INVALID_MAX_PER_DAY": (
        "This subject requires double periods but its daily cap is below 2 -- fix the rule "
        "directly in Subjects & Double Periods."
    ),
    "MISSING_BELL_SCHEDULE": "Create a bell schedule for this category first.",
}




def _manual_review_reason(code: str | None) -> str:
    return _MANUAL_REVIEW_EXPLANATIONS.get(
        code or "",
        "This needs a manual decision -- there's no change we can make automatically "
        "without risking a different conflict.",
    )


async def _resolve_class_subject_context(
    db: AsyncSession, school_id: UUID, class_subject_id: UUID
) -> tuple[ClassSubject, SubjectOffering, Subject, ClassGroup] | None:
    cs = (
        await db.execute(
            select(ClassSubject).where(
                ClassSubject.id == class_subject_id,
                ClassSubject.school_id == school_id,
                ClassSubject.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if cs is None:
        return None
    off = (
        await db.execute(
            select(SubjectOffering).where(SubjectOffering.id == cs.subject_offering_id)
        )
    ).scalar_one_or_none()
    cg = (
        await db.execute(select(ClassGroup).where(ClassGroup.id == cs.class_group_id))
    ).scalar_one_or_none()
    if off is None or cg is None:
        return None
    subj = (
        await db.execute(select(Subject).where(Subject.id == off.subject_id))
    ).scalar_one_or_none()
    if subj is None:
        return None
    return cs, off, subj, cg


def _effective_rule_values(rule: SubjectSchedulingRule | None, subj: Subject) -> dict[str, Any]:
    # Mirrors the same defaults `_load_solver_context` feeds the solver, so a
    # relaxation always starts from exactly what the last generation actually used.
    default_periods = 4 if subj.code in ("ENG", "MTH") else 2
    default_doubles = 1 if subj.code in ("ENG", "MTH", "PHY", "CHM", "BIO") else 0
    return {
        "periods_per_week": rule.periods_per_week if rule else default_periods,
        "double_periods_per_week": rule.double_periods_per_week if rule else default_doubles,
        "allow_double_period_split": rule.allow_double_period_split if rule else False,
        "max_periods_per_day": rule.max_periods_per_day if rule else 2,
        "prefer_morning": (
            rule.prefer_morning if rule else subj.code in ("ENG", "MTH", "PHY", "CHM", "BIO")
        ),
        "preferred_room_id": rule.preferred_room_id if rule else None,
        "room_only_for_double_periods": rule.room_only_for_double_periods if rule else True,
    }


