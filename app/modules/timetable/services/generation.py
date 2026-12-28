"""Timetable solver context, relaxation suggestions, and generation."""

from datetime import time
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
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
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
    TeacherAssignment,
)
from app.modules.timetable.engine import (
    ClassSubjectSpec,
    PinnedEntrySpec,
    RoomSpec,
    SlotSpec,
    SyncGroupSpec,
    TeacherConstraintSpec,
    TimetableSolveResult,
    solve_timetable,
)
from app.modules.timetable.models import (
    BellSchedule,
    Room,
    SubjectSchedulingRule,
    TeacherAvailability,
    Timetable,
    TimetableEntry,
    TimetableEntryTeacher,
    TimetableSlot,
    TimetableSyncGroup,
    TimetableSyncGroupItem,
)
from app.modules.timetable.schemas import (
    ApplyRelaxationRequest,
    AvailabilityType,
    BellScheduleSlotsReplaceRequest,
    RelaxationSuggestion,
    SlotType,
    SubjectSchedulingRuleUpsertRequest,
    SyncGroupCreateRequest,
    SyncGroupUpdateRequest,
    SyncType,
    TimetableSlotCreate,
)
from app.modules.timetable.services.helpers import (
    _effective_rule_values,
    _get_bell_schedule_or_404,
    _get_timetable_or_404,
    _manual_review_reason,
    _now_utc,
    _resolve_class_subject_context,
    _resolve_rule_for_class_subject,
)
from app.modules.timetable.services.resources import (
    create_sync_group,
    replace_bell_schedule_slots,
    update_sync_group,
    upsert_scheduling_rule,
)


async def _load_solver_context(db: AsyncSession, school_id: UUID, tt: Timetable) -> dict[str, Any]:
    term = (
        await db.execute(select(AcademicTerm).where(AcademicTerm.id == tt.academic_term_id))
    ).scalar_one()
    session_id = term.academic_session_id

    schedules = (
        (
            await db.execute(
                select(BellSchedule)
                .options(selectinload(BellSchedule.slots))
                .where(
                    BellSchedule.school_id == school_id,
                    BellSchedule.academic_session_id == session_id,
                    BellSchedule.is_active.is_(True),
                    BellSchedule.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    slot_specs: list[SlotSpec] = []
    schedule_by_level: dict[UUID, BellSchedule] = {}
    schedule_by_cat: dict[str, BellSchedule] = {}
    for sched in schedules:
        if sched.academic_level_id is not None:
            schedule_by_level[sched.academic_level_id] = sched
        else:
            schedule_by_cat[sched.level_category] = sched
        for s in sched.slots:
            if s.deleted_at is None:
                slot_specs.append(
                    SlotSpec(
                        id=s.id,
                        bell_schedule_id=s.bell_schedule_id,
                        day_of_week=s.day_of_week,
                        period_order=s.period_order,
                        label=s.label,
                        start_time=s.start_time,
                        end_time=s.end_time,
                        slot_type=s.slot_type,
                    )
                )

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
    class_groups = {
        cg.id: cg
        for cg in (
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
    }
    offerings = {
        off.id: off
        for off in (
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
    }
    subjects = {
        sub.id: sub
        for sub in (
            await db.execute(
                select(Subject).where(Subject.school_id == school_id, Subject.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    }
    rules = list(
        (
            await db.execute(
                select(SubjectSchedulingRule).where(
                    SubjectSchedulingRule.school_id == school_id,
                    SubjectSchedulingRule.academic_session_id == session_id,
                    SubjectSchedulingRule.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    rooms = {
        r.id: RoomSpec(id=r.id, name=r.name, code=r.code, capacity=r.capacity)
        for r in (
            await db.execute(
                select(Room).where(Room.school_id == school_id, Room.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    }
    class_subjects_rows = (
        (
            await db.execute(
                select(ClassSubject).where(
                    ClassSubject.school_id == school_id, ClassSubject.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )

    tas = (
        (
            await db.execute(
                select(TeacherAssignment).where(
                    TeacherAssignment.school_id == school_id,
                    TeacherAssignment.is_active.is_(True),
                    TeacherAssignment.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    teachers_by_cs: dict[UUID, list[UUID]] = {}
    for ta in tas:
        teachers_by_cs.setdefault(ta.class_subject_id, []).append(ta.teacher_id)

    enroll_counts_rows = (
        await db.execute(
            select(StudentEnrollment.class_group_id).where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.academic_session_id == session_id,
                StudentEnrollment.enrollment_status.in_(["ENROLLED", "REPEATING"]),
                StudentEnrollment.deleted_at.is_(None),
            )
        )
    ).all()
    cg_enroll_count: dict[UUID, int] = {}
    for (cg_id,) in enroll_counts_rows:
        cg_enroll_count[cg_id] = cg_enroll_count.get(cg_id, 0) + 1

    cs_specs: list[ClassSubjectSpec] = []
    missing_schedule_categories: set[str] = set()
    for cs in class_subjects_rows:
        cg = class_groups.get(cs.class_group_id)
        off = offerings.get(cs.subject_offering_id)
        if cg is None or off is None:
            continue
        lvl = levels.get(cg.academic_level_id)
        subj = subjects.get(off.subject_id)
        if lvl is None or subj is None:
            continue
        sched = schedule_by_level.get(lvl.id) or schedule_by_cat.get(lvl.category)
        if sched is None:
            missing_schedule_categories.add(lvl.category)
            continue
        rule = _resolve_rule_for_class_subject(
            rules,
            level_id=lvl.id,
            department_id=cg.department_id,
            subject_id=subj.id,
        )
        default_periods = 4 if subj.code in ("ENG", "MTH") else 2
        default_doubles = 1 if subj.code in ("ENG", "MTH", "PHY", "CHM", "BIO") else 0
        cs_specs.append(
            ClassSubjectSpec(
                class_subject_id=cs.id,
                class_group_id=cg.id,
                class_group_name=cg.display_name,
                level_category=lvl.category,
                bell_schedule_id=sched.id,
                subject_id=subj.id,
                subject_code=subj.code,
                subject_name=subj.name,
                teacher_ids=tuple(sorted(set(teachers_by_cs.get(cs.id, [])))),
                periods_per_week=rule.periods_per_week if rule else default_periods,
                double_periods_per_week=rule.double_periods_per_week if rule else default_doubles,
                allow_double_period_split=rule.allow_double_period_split if rule else False,
                max_periods_per_day=rule.max_periods_per_day if rule else 2,
                prefer_morning=(
                    rule.prefer_morning
                    if rule
                    else subj.code in ("ENG", "MTH", "PHY", "CHM", "BIO")
                ),
                preferred_room_id=rule.preferred_room_id if rule else None,
                room_only_for_double_periods=(rule.room_only_for_double_periods if rule else True),
                enrollment_count=cg_enroll_count.get(cg.id, 0),
            )
        )

    sync_rows = (
        (
            await db.execute(
                select(TimetableSyncGroup)
                .options(selectinload(TimetableSyncGroup.items))
                .where(
                    TimetableSyncGroup.school_id == school_id,
                    TimetableSyncGroup.academic_session_id == session_id,
                    TimetableSyncGroup.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    sync_specs = [
        SyncGroupSpec(
            id=sg.id,
            name=sg.name,
            sync_type=sg.sync_type,
            class_subject_ids=tuple(i.class_subject_id for i in sg.items if i.deleted_at is None),
        )
        for sg in sync_rows
    ]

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
    avail_rows = (
        (
            await db.execute(
                select(TeacherAvailability).where(
                    TeacherAvailability.school_id == school_id,
                    TeacherAvailability.academic_session_id == session_id,
                    TeacherAvailability.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )

    tc_builders: dict[UUID, dict[str, Any]] = {}
    for uid, u in users.items():
        tc_builders[uid] = {
            "name": f"{u.first_name} {u.last_name}",
            "unavail": [],
            "avoid": [],
            "max_day": None,
            "max_week": None,
            "max_consec": None,
            "gap": 0,
        }
    for av in avail_rows:
        b = tc_builders.setdefault(
            av.teacher_id,
            {
                "name": "Teacher",
                "unavail": [],
                "avoid": [],
                "max_day": None,
                "max_week": None,
                "max_consec": None,
                "gap": 0,
            },
        )
        if av.availability_type == "UNAVAILABLE":
            b["unavail"].append((av.day_of_week, av.start_time, av.end_time))
        elif av.availability_type == "AVOID":
            b["avoid"].append((av.day_of_week, av.start_time, av.end_time))
        if av.max_periods_per_day is not None:
            b["max_day"] = av.max_periods_per_day
        if av.max_periods_per_week is not None:
            b["max_week"] = av.max_periods_per_week
        if av.max_consecutive_periods is not None:
            b["max_consec"] = av.max_consecutive_periods
        b["gap"] = max(b["gap"], av.min_gap_minutes_between_categories)

    teacher_constraints = {
        uid: TeacherConstraintSpec(
            teacher_id=uid,
            teacher_name=b["name"],
            unavailable_windows=tuple(b["unavail"]),
            avoid_windows=tuple(b["avoid"]),
            max_periods_per_day=b["max_day"],
            max_periods_per_week=b["max_week"],
            max_consecutive_periods=b["max_consec"],
            min_gap_minutes_between_categories=b["gap"],
        )
        for uid, b in tc_builders.items()
    }

    # Elective student disjointness across mixed arms
    regs = (
        await db.execute(
            select(
                StudentSubjectRegistration.student_enrollment_id,
                StudentSubjectRegistration.class_subject_id,
            ).where(
                StudentSubjectRegistration.school_id == school_id,
                StudentSubjectRegistration.is_active.is_(True),
            )
        )
    ).all()
    cs_by_student: dict[UUID, list[UUID]] = {}
    for eid, csid in regs:
        cs_by_student.setdefault(eid, []).append(csid)
    disjoint_pairs: set[tuple[UUID, UUID]] = set()
    for cs_list in cs_by_student.values():
        if len(cs_list) > 1 and len(cs_list) <= 20:
            for i in range(len(cs_list)):
                for j in range(i + 1, len(cs_list)):
                    a, b = cs_list[i], cs_list[j]
                    if a != b:
                        disjoint_pairs.add((min(a, b), max(a, b)))

    return {
        "slot_specs": slot_specs,
        "cs_specs": cs_specs,
        "rooms": rooms,
        "sync_specs": sync_specs,
        "teacher_constraints": teacher_constraints,
        "disjoint_pairs": disjoint_pairs,
        "missing_schedule_categories": sorted(missing_schedule_categories),
    }


_CATEGORY_LABELS = {
    "PRIMARY": "Primary",
    "JUNIOR_SECONDARY": "Junior Secondary",
    "SENIOR_SECONDARY": "Senior Secondary",
}


# ---------------------------------------------------------------------------
# Relaxation suggestions: map a solver diagnostic's structured reason data
# back to one concrete, reversible rule change the admin can accept.
# ---------------------------------------------------------------------------

# Reasons are ranked by how many weekly slots they blocked, but the most
# *frequent* reason isn't always the best fix: "this class arm is busy most
# of the week" is just normal fullness and fixing it means reshaping the
# whole bell schedule, whereas "the same teacher already teaches this exact
# subject to another arm" is a precise, zero-side-effect merge. Prefer the
# surgical fixes first regardless of raw count.
_UNPLACED_FIX_PRIORITY = [
    "TEACHER_BOOKED",
    "ROOM_BOOKED",
    "MAX_PER_DAY",
    "TEACHER_MAX_PER_DAY",
    "TEACHER_UNAVAILABLE",
    "CLASS_ARM_BUSY",
]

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



async def _find_alternate_room(
    db: AsyncSession, school_id: UUID, current_room_id: str | None
) -> Room | None:
    if not current_room_id:
        return None
    current = (
        await db.execute(select(Room).where(Room.id == UUID(current_room_id)))
    ).scalar_one_or_none()
    if current is None:
        return None
    candidates = (
        (
            await db.execute(
                select(Room).where(
                    Room.school_id == school_id,
                    Room.room_type == current.room_type,
                    Room.id != current.id,
                    Room.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    if not candidates:
        return None
    usage = dict(
        (
            await db.execute(
                select(SubjectSchedulingRule.preferred_room_id, func.count())
                .where(
                    SubjectSchedulingRule.school_id == school_id,
                    SubjectSchedulingRule.preferred_room_id.isnot(None),
                    SubjectSchedulingRule.deleted_at.is_(None),
                )
                .group_by(SubjectSchedulingRule.preferred_room_id)
            )
        ).all()
    )
    candidates.sort(key=lambda r: usage.get(r.id, 0))
    return candidates[0]


async def _build_suggestion_for_reason(
    db: AsyncSession,
    school_id: UUID,
    idx: int,
    diagnostic_code: str,
    diagnostic_message: str,
    reason_code: str,
    data: dict[str, Any],
) -> RelaxationSuggestion | None:
    if reason_code == "TEACHER_BOOKED":
        this_id = data.get("class_subject_id")
        other_id = data.get("other_class_subject_id")
        if not this_id or not other_id:
            return None
        ctx = await _resolve_class_subject_context(db, school_id, UUID(this_id))
        other_ctx = await _resolve_class_subject_context(db, school_id, UUID(other_id))
        if ctx is None or other_ctx is None:
            return None
        _, _, subj, cg = ctx
        _, _, _, other_cg = other_ctx
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title=f"Combine into a shared {subj.name} session",
            description=(
                f"{cg.display_name} and {other_cg.display_name} will share the same teacher, "
                f"room and time slot for {subj.name} -- one joint session instead of two "
                "separate ones that can't both fit the same teacher's week."
            ),
            action_type="MERGE_SYNC_GROUP",
            action_payload={"class_subject_id": this_id, "other_class_subject_id": other_id},
        )

    if reason_code in ("ROOM_BOOKED", "ROOM_CAPACITY_EXCEEDED"):
        csid = data.get("class_subject_id")
        if not csid:
            return None
        ctx = await _resolve_class_subject_context(db, school_id, UUID(csid))
        if ctx is None:
            return None
        _, _, subj, cg = ctx
        alt = await _find_alternate_room(db, school_id, data.get("room_id"))
        if alt is None:
            return None
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title=f"Move {subj.name} to {alt.name}",
            description=(
                f"{cg.display_name}'s {subj.name} will use {alt.name} instead -- the same kind "
                "of room, with less competing demand."
            ),
            action_type="CHANGE_ROOM",
            action_payload={"class_subject_id": csid, "room_id": str(alt.id)},
        )

    if reason_code in ("CLASS_ARM_BUSY", "CLASS_CAPACITY_EXCEEDED"):
        bell_schedule_id = data.get("bell_schedule_id")
        if not bell_schedule_id:
            return None
        schedule = await _get_bell_schedule_or_404(db, school_id, UUID(bell_schedule_id))
        cg_name = ""
        class_group_id = data.get("class_group_id")
        if class_group_id:
            cg = (
                await db.execute(select(ClassGroup).where(ClassGroup.id == UUID(class_group_id)))
            ).scalar_one_or_none()
            cg_name = cg.display_name if cg else ""
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title="Add one more teaching period to the week",
            description=(
                f"{schedule.name}{f' ({cg_name})' if cg_name else ''} doesn't have a free period "
                "left this week. This adds one more teaching period (un-truncating Friday if "
                "it's the short day, otherwise appending to the lightest day)."
            ),
            action_type="ADD_BELL_CAPACITY",
            action_payload={"bell_schedule_id": bell_schedule_id},
        )

    if reason_code == "MAX_PER_DAY":
        csid = data.get("class_subject_id")
        if not csid:
            return None
        ctx = await _resolve_class_subject_context(db, school_id, UUID(csid))
        if ctx is None:
            return None
        _, _, subj, cg = ctx
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title=f"Allow one more {subj.name} period per day",
            description=f"Raises {subj.name}'s daily limit for {cg.display_name} by 1 period.",
            action_type="RAISE_SUBJECT_DAILY_CAP",
            action_payload={"class_subject_id": csid},
        )

    if reason_code in ("TEACHER_MAX_PER_DAY", "TEACHER_WEEKLY_LOAD_EXCEEDED"):
        tid = data.get("teacher_id")
        session_id = data.get("academic_session_id")
        if not tid or not session_id:
            return None
        teacher = (await db.execute(select(User).where(User.id == UUID(tid)))).scalar_one_or_none()
        tname = f"{teacher.first_name} {teacher.last_name}" if teacher else "This teacher"
        cap_type = "day" if reason_code == "TEACHER_MAX_PER_DAY" else "week"
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title=f"Raise {tname}'s {'daily' if cap_type == 'day' else 'weekly'} period limit",
            description=(
                f"Increases {tname}'s {'daily' if cap_type == 'day' else 'weekly'} teaching cap "
                "by the minimum needed to fit this class."
            ),
            action_type="RAISE_TEACHER_CAP",
            action_payload={
                "teacher_id": tid,
                "academic_session_id": session_id,
                "cap_type": cap_type,
                "needed_weekly_cap": data.get("needed_weekly_cap"),
            },
        )

    if reason_code == "TEACHER_UNAVAILABLE":
        tid = data.get("teacher_id")
        session_id = data.get("academic_session_id")
        if not tid or not session_id:
            return None
        teacher = (await db.execute(select(User).where(User.id == UUID(tid)))).scalar_one_or_none()
        tname = f"{teacher.first_name} {teacher.last_name}" if teacher else "This teacher"
        return RelaxationSuggestion(
            id=f"{idx}:{reason_code}",
            diagnostic_index=idx,
            diagnostic_code=diagnostic_code,
            diagnostic_message=diagnostic_message,
            auto_fixable=True,
            title=f"Soften {tname}'s unavailability to a preference",
            description=(
                f"{tname} will only be *avoided* at that time instead of being hard-blocked -- "
                "they may occasionally still be scheduled then if nothing else fits."
            ),
            action_type="SOFTEN_TEACHER_AVAILABILITY",
            action_payload={
                "teacher_id": tid,
                "academic_session_id": session_id,
                "day_of_week": data.get("day_of_week"),
            },
        )

    return None


async def build_relaxation_suggestions(
    db: AsyncSession, school_id: UUID, tt: Timetable
) -> list[RelaxationSuggestion]:
    term = (
        await db.execute(select(AcademicTerm).where(AcademicTerm.id == tt.academic_term_id))
    ).scalar_one()
    session_id = str(term.academic_session_id)

    summary = tt.generation_summary or {}
    diagnostics = summary.get("diagnostics") or []
    suggestions: list[RelaxationSuggestion] = []

    for idx, diag in enumerate(diagnostics):
        code = diag.get("code") or "UNKNOWN"
        message = diag.get("message", "")
        details = diag.get("details") or {}

        if code == "UNPLACED_PERIOD":
            reasons = details.get("reasons") or []
            reasons_by_code = {r.get("code"): r for r in reasons}
            picked_code: str | None = None
            picked_data: dict[str, Any] = {}
            for candidate_code in _UNPLACED_FIX_PRIORITY:
                reason = reasons_by_code.get(candidate_code)
                if reason is None:
                    continue
                rdata = dict(reason.get("data") or {})
                if candidate_code == "TEACHER_BOOKED" and not rdata.get("same_subject"):
                    continue
                rdata.setdefault("academic_session_id", session_id)
                picked_code, picked_data = candidate_code, rdata
                break
            suggestion = (
                await _build_suggestion_for_reason(
                    db, school_id, idx, code, message, picked_code, picked_data
                )
                if picked_code
                else None
            )
            if suggestion is None:
                fallback_code = reasons[0].get("code") if reasons else None
                suggestion = RelaxationSuggestion(
                    id=f"{idx}:none",
                    diagnostic_index=idx,
                    diagnostic_code=code,
                    diagnostic_message=message,
                    auto_fixable=False,
                    title="Needs your judgement",
                    description=_manual_review_reason(fallback_code),
                )
            suggestions.append(suggestion)
            continue

        if code in (
            "CLASS_CAPACITY_EXCEEDED",
            "ROOM_CAPACITY_EXCEEDED",
            "TEACHER_WEEKLY_LOAD_EXCEEDED",
        ):
            data = dict(details)
            data.setdefault("academic_session_id", session_id)
            suggestion = await _build_suggestion_for_reason(
                db, school_id, idx, code, message, code, data
            )
            if suggestion is None:
                suggestion = RelaxationSuggestion(
                    id=f"{idx}:none",
                    diagnostic_index=idx,
                    diagnostic_code=code,
                    diagnostic_message=message,
                    auto_fixable=False,
                    title="Needs your judgement",
                    description=_manual_review_reason(code),
                )
            suggestions.append(suggestion)
            continue

        suggestions.append(
            RelaxationSuggestion(
                id=f"{idx}:none",
                diagnostic_index=idx,
                diagnostic_code=code,
                diagnostic_message=message,
                auto_fixable=False,
                title="Needs your judgement",
                description=_manual_review_reason(code),
            )
        )

    def _canonical_fix_key(s: RelaxationSuggestion) -> tuple[Any, ...] | None:
        if not s.auto_fixable or not s.action_type:
            return None
        p = s.action_payload or {}
        if s.action_type == "ADD_BELL_CAPACITY":
            return (s.action_type, str(p.get("bell_schedule_id")))
        if s.action_type == "RAISE_TEACHER_CAP":
            return (s.action_type, str(p.get("teacher_id")), str(p.get("cap_type")))
        if s.action_type == "SOFTEN_TEACHER_AVAILABILITY":
            return (s.action_type, str(p.get("teacher_id")), str(p.get("day_of_week")))
        if s.action_type == "MERGE_SYNC_GROUP":
            pair = tuple(
                sorted([str(p.get("class_subject_id")), str(p.get("other_class_subject_id"))])
            )
            return (s.action_type, pair)
        if s.action_type in ("CHANGE_ROOM", "RAISE_SUBJECT_DAILY_CAP"):
            return (s.action_type, str(p.get("class_subject_id")))
        return (s.action_type, tuple(sorted((str(k), str(v)) for k, v in p.items())))

    deduped: list[RelaxationSuggestion] = []
    seen_fix_idx: dict[tuple[Any, ...], int] = {}
    for s in suggestions:
        headline = s.diagnostic_message.split("\n", 1)[0]
        if headline and headline not in s.affected_diagnostics:
            s.affected_diagnostics.append(headline)
        key = _canonical_fix_key(s)
        if key is not None and key in seen_fix_idx:
            existing = deduped[seen_fix_idx[key]]
            existing.affected_count += 1
            if headline and headline not in existing.affected_diagnostics:
                existing.affected_diagnostics.append(headline)
            continue
        if key is not None:
            seen_fix_idx[key] = len(deduped)
        deduped.append(s)

    return deduped


async def _add_bell_capacity(
    db: AsyncSession, school_id: UUID, schedule_id: UUID, audit: AuditContext
) -> None:
    schedule = await _get_bell_schedule_or_404(db, school_id, schedule_id)
    active_slots = [s for s in schedule.slots if s.deleted_at is None]
    by_day: dict[int, list[TimetableSlot]] = {}
    for s in active_slots:
        by_day.setdefault(s.day_of_week, []).append(s)
    for day_slots in by_day.values():
        day_slots.sort(key=lambda s: s.period_order)

    weekdays = [d for d in (1, 2, 3, 4, 5) if d in by_day]
    if not weekdays:
        return
    teaching_counts = {d: sum(1 for s in by_day[d] if s.slot_type == "TEACHING") for d in weekdays}
    other_counts = [teaching_counts[d] for d in weekdays if d != 5]
    if 5 in teaching_counts and other_counts and teaching_counts[5] < min(other_counts):
        target_day = 5
    else:
        target_day = min(weekdays, key=lambda d: teaching_counts.get(d, 0))

    day_slots = by_day[target_day]
    last = day_slots[-1]
    teaching_on_day = [s for s in day_slots if s.slot_type == "TEACHING"]
    period_len_minutes = 40
    if teaching_on_day:
        t0 = teaching_on_day[0]
        computed = (t0.end_time.hour * 60 + t0.end_time.minute) - (
            t0.start_time.hour * 60 + t0.start_time.minute
        )
        if computed > 0:
            period_len_minutes = computed

    new_start = last.end_time
    new_end_total = new_start.hour * 60 + new_start.minute + period_len_minutes
    new_end = time(hour=(new_end_total // 60) % 24, minute=new_end_total % 60)

    existing_slot_ins = [
        TimetableSlotCreate(
            day_of_week=s.day_of_week,
            period_order=s.period_order,
            label=s.label,
            start_time=s.start_time,
            end_time=s.end_time,
            slot_type=SlotType(s.slot_type),
        )
        for s in active_slots
    ]
    new_slot_in = TimetableSlotCreate(
        day_of_week=target_day,
        period_order=last.period_order + 1,
        label=f"Period {len(teaching_on_day) + 1}",
        start_time=new_start,
        end_time=new_end,
        slot_type=SlotType.TEACHING,
    )
    await replace_bell_schedule_slots(
        db,
        school_id,
        schedule_id,
        BellScheduleSlotsReplaceRequest(slots=[*existing_slot_ins, new_slot_in]),
        audit,
    )


async def apply_relaxation(
    db: AsyncSession, school_id: UUID, req: ApplyRelaxationRequest, audit: AuditContext
) -> dict[str, Any]:
    payload = req.action_payload

    if req.action_type == "MERGE_SYNC_GROUP":
        this_id = UUID(payload["class_subject_id"])
        other_id = UUID(payload["other_class_subject_id"])
        existing_items = (
            (
                await db.execute(
                    select(TimetableSyncGroupItem).where(
                        TimetableSyncGroupItem.school_id == school_id,
                        TimetableSyncGroupItem.class_subject_id.in_([this_id, other_id]),
                        TimetableSyncGroupItem.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        if existing_items:
            existing_item = existing_items[0]
            sg = (
                await db.execute(
                    select(TimetableSyncGroup)
                    .options(selectinload(TimetableSyncGroup.items))
                    .where(TimetableSyncGroup.id == existing_item.sync_group_id)
                )
            ).scalar_one()
            existing_ids = [i.class_subject_id for i in sg.items if i.deleted_at is None]
            if this_id in existing_ids and other_id in existing_ids:
                return {"applied": True, "already_applied": True}
            await update_sync_group(
                db,
                school_id,
                sg.id,
                SyncGroupUpdateRequest(
                    class_subject_ids=list(dict.fromkeys([*existing_ids, this_id, other_id]))
                ),
                audit,
            )
        else:
            ctx = await _resolve_class_subject_context(db, school_id, this_id)
            if ctx is None:
                raise ResourceNotFoundException("class subject", this_id)
            _, _, subj, cg = ctx
            await create_sync_group(
                db,
                school_id,
                SyncGroupCreateRequest(
                    academic_session_id=cg.academic_session_id,
                    name=f"{subj.name} (auto-merged)",
                    sync_type=SyncType.JOINT_CLASS,
                    class_subject_ids=[this_id, other_id],
                ),
                audit,
            )
        return {"applied": True}

    if req.action_type == "CHANGE_ROOM":
        csid = UUID(payload["class_subject_id"])
        room_id = UUID(payload["room_id"])
        ctx = await _resolve_class_subject_context(db, school_id, csid)
        if ctx is None:
            raise ResourceNotFoundException("class subject", csid)
        _, _, subj, cg = ctx
        rules = list(
            (
                await db.execute(
                    select(SubjectSchedulingRule).where(
                        SubjectSchedulingRule.school_id == school_id,
                        SubjectSchedulingRule.academic_session_id == cg.academic_session_id,
                        SubjectSchedulingRule.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        rule = _resolve_rule_for_class_subject(
            rules, level_id=cg.academic_level_id, department_id=cg.department_id, subject_id=subj.id
        )
        values = _effective_rule_values(rule, subj)
        values["preferred_room_id"] = room_id
        await upsert_scheduling_rule(
            db,
            school_id,
            SubjectSchedulingRuleUpsertRequest(
                academic_session_id=cg.academic_session_id,
                academic_level_id=rule.academic_level_id if rule else cg.academic_level_id,
                department_id=rule.department_id if rule else cg.department_id,
                subject_id=subj.id,
                **values,
            ),
            audit,
        )
        return {"applied": True}

    if req.action_type == "ADD_BELL_CAPACITY":
        await _add_bell_capacity(db, school_id, UUID(payload["bell_schedule_id"]), audit)
        return {"applied": True}

    if req.action_type == "RAISE_SUBJECT_DAILY_CAP":
        csid = UUID(payload["class_subject_id"])
        ctx = await _resolve_class_subject_context(db, school_id, csid)
        if ctx is None:
            raise ResourceNotFoundException("class subject", csid)
        _, _, subj, cg = ctx
        rules = list(
            (
                await db.execute(
                    select(SubjectSchedulingRule).where(
                        SubjectSchedulingRule.school_id == school_id,
                        SubjectSchedulingRule.academic_session_id == cg.academic_session_id,
                        SubjectSchedulingRule.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        rule = _resolve_rule_for_class_subject(
            rules, level_id=cg.academic_level_id, department_id=cg.department_id, subject_id=subj.id
        )
        values = _effective_rule_values(rule, subj)
        values["max_periods_per_day"] = min(6, values["max_periods_per_day"] + 1)
        await upsert_scheduling_rule(
            db,
            school_id,
            SubjectSchedulingRuleUpsertRequest(
                academic_session_id=cg.academic_session_id,
                academic_level_id=rule.academic_level_id if rule else cg.academic_level_id,
                department_id=rule.department_id if rule else cg.department_id,
                subject_id=subj.id,
                **values,
            ),
            audit,
        )
        return {"applied": True}

    if req.action_type == "RAISE_TEACHER_CAP":
        teacher_id = UUID(payload["teacher_id"])
        session_id = UUID(payload["academic_session_id"])
        cap_type = payload.get("cap_type", "day")
        needed_weekly_cap = payload.get("needed_weekly_cap")
        rows = (
            (
                await db.execute(
                    select(TeacherAvailability).where(
                        TeacherAvailability.school_id == school_id,
                        TeacherAvailability.academic_session_id == session_id,
                        TeacherAvailability.teacher_id == teacher_id,
                        TeacherAvailability.availability_type == "LOAD_CAP",
                        TeacherAvailability.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        existing = next(
            (
                r
                for r in rows
                if (r.max_periods_per_day if cap_type == "day" else r.max_periods_per_week)
                is not None
            ),
            None,
        )
        new_day = existing.max_periods_per_day if existing else None
        new_week = existing.max_periods_per_week if existing else None
        if cap_type == "day":
            new_day = (new_day or 0) + 1
        else:
            new_week = needed_weekly_cap if needed_weekly_cap is not None else (new_week or 0) + 1
        now = _now_utc()
        if existing is not None:
            existing.deleted_at = now
            await db.flush()
        db.add(
            TeacherAvailability(
                school_id=school_id,
                academic_session_id=session_id,
                teacher_id=teacher_id,
                day_of_week=existing.day_of_week if existing else None,
                start_time=existing.start_time if existing else None,
                end_time=existing.end_time if existing else None,
                availability_type=AvailabilityType.LOAD_CAP.value,
                max_periods_per_day=new_day,
                max_periods_per_week=new_week,
                max_consecutive_periods=existing.max_consecutive_periods if existing else None,
                min_gap_minutes_between_categories=(
                    existing.min_gap_minutes_between_categories if existing else 0
                ),
            )
        )
        record_audit_log(
            db,
            audit,
            action="TEACHER_AVAILABILITY_RELAXED",
            resource_type="TeacherAvailability",
            resource_id=teacher_id,
            diff_payload={"cap_type": cap_type},
        )
        await db.commit()
        return {"applied": True}

    if req.action_type == "SOFTEN_TEACHER_AVAILABILITY":
        teacher_id = UUID(payload["teacher_id"])
        session_id = UUID(payload["academic_session_id"])
        day_of_week = payload.get("day_of_week")
        rows = (
            (
                await db.execute(
                    select(TeacherAvailability).where(
                        TeacherAvailability.school_id == school_id,
                        TeacherAvailability.academic_session_id == session_id,
                        TeacherAvailability.teacher_id == teacher_id,
                        TeacherAvailability.availability_type == "UNAVAILABLE",
                        TeacherAvailability.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        match = next(
            (r for r in rows if r.day_of_week is None or r.day_of_week == day_of_week), None
        )
        if match is None:
            already_avoid = await db.scalar(
                select(TeacherAvailability).where(
                    TeacherAvailability.school_id == school_id,
                    TeacherAvailability.academic_session_id == session_id,
                    TeacherAvailability.teacher_id == teacher_id,
                    TeacherAvailability.availability_type == AvailabilityType.AVOID.value,
                    TeacherAvailability.deleted_at.is_(None),
                )
            )
            if already_avoid is not None:
                return {"applied": True, "already_applied": True}
            raise ResourceNotFoundException("teacher availability window", teacher_id)
        now = _now_utc()
        match.deleted_at = now
        await db.flush()
        db.add(
            TeacherAvailability(
                school_id=school_id,
                academic_session_id=session_id,
                teacher_id=teacher_id,
                day_of_week=match.day_of_week,
                start_time=match.start_time,
                end_time=match.end_time,
                availability_type=AvailabilityType.AVOID.value,
                max_periods_per_day=None,
                max_periods_per_week=None,
                max_consecutive_periods=None,
                min_gap_minutes_between_categories=match.min_gap_minutes_between_categories,
            )
        )
        record_audit_log(
            db,
            audit,
            action="TEACHER_AVAILABILITY_SOFTENED",
            resource_type="TeacherAvailability",
            resource_id=teacher_id,
            diff_payload={},
        )
        await db.commit()
        return {"applied": True}

    raise ValidationException(f"Unsupported relaxation action: {req.action_type}")


async def run_timetable_generation(
    db: AsyncSession, school_id: UUID, timetable_id: UUID
) -> dict[str, Any]:
    tt = await _get_timetable_or_404(db, school_id, timetable_id)
    tt.generation_status = "RUNNING"
    await db.flush()

    ctx = await _load_solver_context(db, school_id, tt)
    if ctx["missing_schedule_categories"]:
        cats = ", ".join(
            _CATEGORY_LABELS.get(c, c.replace("_", " ").title())
            for c in ctx["missing_schedule_categories"]
        )
        tt.generation_status = "FAILED"
        tt.generation_summary = {
            "success": False,
            "diagnostics": [
                {
                    "code": "MISSING_BELL_SCHEDULE",
                    "message": f"Please create a bell schedule first for: {cats}.",
                }
            ],
        }
        await db.commit()
        return tt.generation_summary

    existing_pinned = (
        (
            await db.execute(
                select(TimetableEntry).where(
                    TimetableEntry.school_id == school_id,
                    TimetableEntry.timetable_id == tt.id,
                    TimetableEntry.is_pinned.is_(True),
                    TimetableEntry.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    pinned_specs = [
        PinnedEntrySpec(
            class_group_id=e.class_group_id,
            class_subject_id=e.class_subject_id,
            timetable_slot_id=e.timetable_slot_id,
            room_id=e.room_id,
            double_period_pair_id=e.double_period_pair_id,
        )
        for e in existing_pinned
    ]

    result: TimetableSolveResult = solve_timetable(
        slots=ctx["slot_specs"],
        class_subjects=ctx["cs_specs"],
        rooms=ctx["rooms"],
        sync_groups=ctx["sync_specs"],
        teacher_constraints=ctx["teacher_constraints"],
        pinned_entries=pinned_specs,
        disjoint_class_subject_pairs=ctx["disjoint_pairs"],
    )

    # Soft-delete unpinned previous entries for this draft
    now = _now_utc()
    await db.execute(
        update(TimetableEntry)
        .where(
            TimetableEntry.school_id == school_id,
            TimetableEntry.timetable_id == tt.id,
            TimetableEntry.is_pinned.is_(False),
            TimetableEntry.deleted_at.is_(None),
        )
        .values(deleted_at=now)
    )
    await db.flush()

    for solved in result.entries:
        if solved.is_pinned:
            continue
        entry = TimetableEntry(
            school_id=school_id,
            timetable_id=tt.id,
            class_group_id=solved.class_group_id,
            class_subject_id=solved.class_subject_id,
            teacher_id=solved.teacher_ids[0] if solved.teacher_ids else None,
            timetable_slot_id=solved.timetable_slot_id,
            room_id=solved.room_id,
            sync_group_id=solved.sync_group_id,
            is_double_period_part=solved.is_double_period_part,
            double_period_pair_id=solved.double_period_pair_id,
            is_pinned=False,
        )
        db.add(entry)
        await db.flush()
        for tid in solved.teacher_ids:
            db.add(
                TimetableEntryTeacher(
                    school_id=school_id, timetable_entry_id=entry.id, teacher_id=tid
                )
            )

    tt.generation_status = (
        "COMPLETED" if result.success else ("PARTIAL" if result.entries else "FAILED")
    )
    tt.generation_summary = {
        "success": result.success,
        "entries_placed": len(result.entries),
        "unplaced_count": result.unplaced_count,
        "soft_score": result.soft_score,
        "diagnostics": [
            {"code": d.code, "message": d.message, "details": d.details} for d in result.diagnostics
        ],
    }
    await db.commit()
    return tt.generation_summary


