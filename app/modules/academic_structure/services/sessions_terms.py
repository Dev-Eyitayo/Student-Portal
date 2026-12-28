"""Academic session and term CRUD & lifecycle services."""

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicSession,
    AcademicTerm,
)
from app.modules.academic_structure.schemas import (
    SessionCreateRequest,
    SessionUpdateRequest,
    TermCreateRequest,
    TermUpdateRequest,
)
from app.modules.academic_structure.services.helpers import (
    _commit_or_conflict,
    _ensure_session_name_available,
    _ensure_term_fields_available,
    _get_session,
    _get_term,
    _unset_current_sessions,
    _unset_current_terms,
    _validate_session_term_coverage,
    _validate_term_dates,
)
from app.modules.assessments.services import (
    seed_assessment_definitions_for_term,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.pagination import paginate
from app.modules.common.schemas import PageMeta
from app.modules.students.models import StudentEnrollment

CLASS_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}

async def list_sessions(
    db: AsyncSession,
    school_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[AcademicSession], PageMeta]:
    stmt = select(AcademicSession).where(AcademicSession.school_id == school_id)
    if not include_retired:
        stmt = stmt.where(AcademicSession.deleted_at.is_(None))
    stmt = stmt.order_by(AcademicSession.start_date.desc(), AcademicSession.name.asc())
    return await paginate(db, stmt, page=page, page_size=page_size)


def _build_default_nigerian_terms(
    school_id: UUID,
    session: AcademicSession,
    *,
    is_session_current: bool,
) -> list[AcademicTerm]:
    """Build standard Nigerian 3-term windows bounded strictly inside the session."""
    start = session.start_date
    end = session.end_date
    total_days = (end - start).days

    if start.month >= 8 and end.year > start.year and total_days >= 240:
        t1_start = start
        t1_end = min(date(start.year, 12, 18), end - timedelta(days=4))
        t2_start = max(date(end.year, 1, 8), t1_end + timedelta(days=1))
        t2_end = min(date(end.year, 4, 4), end - timedelta(days=2))
        t3_start = max(date(end.year, 4, 24), t2_end + timedelta(days=1))
        t3_end = end
        windows = [
            ("First Term", 1, t1_start, t1_end),
            ("Second Term", 2, t2_start, t2_end),
            ("Third Term", 3, t3_start, t3_end),
        ]
    else:
        span = max(total_days // 3, 1)
        t1_start = start
        t1_end = min(start + timedelta(days=span), end - timedelta(days=4))
        t2_start = t1_end + timedelta(days=1)
        t2_end = min(t2_start + timedelta(days=span), end - timedelta(days=2))
        t3_start = t2_end + timedelta(days=1)
        t3_end = end
        windows = [
            ("First Term", 1, t1_start, t1_end),
            ("Second Term", 2, t2_start, t2_end),
            ("Third Term", 3, t3_start, t3_end),
        ]

    today = datetime.now(UTC).date()
    active_order: int | None = None
    if is_session_current:
        if today < windows[1][2]:
            active_order = 1
        elif today < windows[2][2]:
            active_order = 2
        else:
            active_order = 3

    return [
        AcademicTerm(
            school_id=school_id,
            academic_session_id=session.id,
            name=name,
            term_order=order,
            start_date=t_start,
            end_date=t_end,
            is_current=(active_order == order),
        )
        for name, order, t_start, t_end in windows
    ]


async def create_session(
    db: AsyncSession,
    school_id: UUID,
    req: SessionCreateRequest,
    audit: AuditContext,
) -> AcademicSession:
    name = req.name.strip()
    await _ensure_session_name_available(db, school_id, name)
    if req.is_current:
        await _unset_current_sessions(db, school_id)

    session = AcademicSession(
        school_id=school_id,
        name=name,
        start_date=req.start_date,
        end_date=req.end_date,
        is_current=req.is_current,
    )
    db.add(session)
    await db.flush()

    auto_terms_created = 0
    if req.auto_create_terms:
        if req.is_current:
            await _unset_current_terms(db, school_id)
        for term in _build_default_nigerian_terms(
            school_id,
            session,
            is_session_current=req.is_current,
        ):
            db.add(term)
            auto_terms_created += 1
        await db.flush()

    record_audit_log(
        db,
        audit,
        action="ACADEMIC_SESSION_CREATED",
        resource_type="AcademicSession",
        resource_id=session.id,
        diff_payload={
            "after": {
                "name": name,
                "is_current": req.is_current,
                "auto_terms_created": auto_terms_created,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="An academic session with this name already exists. Please choose another name.",
        code="SESSION_NAME_TAKEN",
    )
    await db.refresh(session)
    return session


async def get_session(db: AsyncSession, school_id: UUID, session_id: UUID) -> AcademicSession:
    return await _get_session(db, school_id, session_id)


async def update_session(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    req: SessionUpdateRequest,
    audit: AuditContext,
) -> AcademicSession:
    session = await _get_session(db, school_id, session_id)
    changes = req.model_dump(exclude_unset=True)

    if "name" in changes and req.name is not None:
        name = req.name.strip()
        await _ensure_session_name_available(db, school_id, name, exclude_id=session.id)
        session.name = name

    new_start = req.start_date if req.start_date is not None else session.start_date
    new_end = req.end_date if req.end_date is not None else session.end_date
    if req.start_date is not None or req.end_date is not None:
        await _validate_session_term_coverage(db, session, new_start, new_end)
        session.start_date = new_start
        session.end_date = new_end

    if req.is_current is True:
        await _unset_current_sessions(db, school_id, exclude_id=session.id)
        session.is_current = True
    elif req.is_current is False:
        session.is_current = False

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_SESSION_UPDATED",
        resource_type="AcademicSession",
        resource_id=session.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This academic session could not be saved because its details conflict with another session.",
        code="SESSION_CONFLICT",
    )
    await db.refresh(session)
    return session


async def retire_session(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    audit: AuditContext,
) -> AcademicSession:
    session = await _get_session(db, school_id, session_id)
    if session.is_current:
        raise ValidationException(
            "This is the current academic session, so it cannot be retired yet. Please mark "
            "another session as current first."
        )

    active_enrollments = await db.execute(
        select(StudentEnrollment.id).where(
            StudentEnrollment.academic_session_id == session.id,
            StudentEnrollment.deleted_at.is_(None),
            StudentEnrollment.enrollment_status == "ENROLLED",
        )
    )
    if active_enrollments.scalars().first():
        raise ValidationException(
            "This session still has enrolled students, so it cannot be retired. Please move "
            "those students to another session first."
        )

    session.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_SESSION_RETIRED",
        resource_type="AcademicSession",
        resource_id=session.id,
        diff_payload={"deleted_at": session.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This academic session could not be retired. Please try again.",
        code="SESSION_RETIRE_CONFLICT",
    )
    await db.refresh(session)
    return session


async def _attach_term_status(db: AsyncSession, school_id: UUID, terms: list[AcademicTerm]) -> None:
    if not terms:
        return
    from app.modules.computation.models import TermReportCard

    term_ids = [t.id for t in terms]
    published_ids = set(
        (
            await db.execute(
                select(TermReportCard.academic_term_id)
                .where(
                    TermReportCard.school_id == school_id,
                    TermReportCard.academic_term_id.in_(term_ids),
                    TermReportCard.publication_status == "PUBLISHED",
                    TermReportCard.deleted_at.is_(None),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    for t in terms:
        if t.id in published_ids:
            t.status = "PUBLISHED"
        elif t.is_locked_for_scoring:
            t.status = "LOCKED"
        else:
            t.status = "DRAFT"


async def list_terms(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    *,
    page: int,
    page_size: int,
    include_retired: bool,
) -> tuple[list[AcademicTerm], PageMeta]:
    await _get_session(db, school_id, session_id, include_retired=True)
    stmt = select(AcademicTerm).where(
        AcademicTerm.school_id == school_id,
        AcademicTerm.academic_session_id == session_id,
    )
    if not include_retired:
        stmt = stmt.where(AcademicTerm.deleted_at.is_(None))
    stmt = stmt.order_by(AcademicTerm.term_order.asc())
    items, meta = await paginate(db, stmt, page=page, page_size=page_size)
    await _attach_term_status(db, school_id, items)
    return items, meta


async def create_term(
    db: AsyncSession,
    school_id: UUID,
    session_id: UUID,
    req: TermCreateRequest,
    audit: AuditContext,
) -> AcademicTerm:
    session = await _get_session(db, school_id, session_id)
    name = req.name.strip()
    _validate_term_dates(session, req.start_date, req.end_date)
    await _ensure_term_fields_available(
        db,
        session.id,
        name=name,
        term_order=req.term_order,
    )
    if req.is_current:
        await _unset_current_terms(db, school_id)

    term = AcademicTerm(
        school_id=school_id,
        academic_session_id=session.id,
        name=name,
        term_order=req.term_order,
        start_date=req.start_date,
        end_date=req.end_date,
        is_current=req.is_current,
        is_locked_for_scoring=req.is_locked_for_scoring,
    )
    db.add(term)
    await db.flush()
    await seed_assessment_definitions_for_term(db, school_id, term)
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_TERM_CREATED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={
            "after": {
                "name": name,
                "term_order": req.term_order,
                "is_current": req.is_current,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="A term with this name or position already exists in this session.",
        code="TERM_CONFLICT",
    )
    await db.refresh(term)
    return term


async def get_term(db: AsyncSession, school_id: UUID, term_id: UUID) -> AcademicTerm:
    term = await _get_term(db, school_id, term_id)
    await _attach_term_status(db, school_id, [term])
    return term


async def update_term(
    db: AsyncSession,
    school_id: UUID,
    term_id: UUID,
    req: TermUpdateRequest,
    audit: AuditContext,
) -> AcademicTerm:
    term = await _get_term(db, school_id, term_id)
    changes = req.model_dump(exclude_unset=True)
    if term.is_locked_for_scoring:
        if changes != {"is_locked_for_scoring": False}:
            raise ValidationException(
                "This term is locked for scoring, so its details cannot be changed. Submit only "
                "`is_locked_for_scoring: false` by itself to unlock it before making other changes."
            )
        term.is_locked_for_scoring = False
        await db.flush()
        record_audit_log(
            db,
            audit,
            action="ACADEMIC_TERM_UPDATED",
            resource_type="AcademicTerm",
            resource_id=term.id,
            diff_payload={"changes": changes},
        )
        await _commit_or_conflict(
            db,
            message="This term could not be saved because its details conflict with another term.",
            code="TERM_CONFLICT",
        )
        await db.refresh(term)
        return term

    session = await _get_session(db, school_id, term.academic_session_id, include_retired=True)

    new_start = req.start_date if req.start_date is not None else term.start_date
    new_end = req.end_date if req.end_date is not None else term.end_date
    _validate_term_dates(session, new_start, new_end)

    name = req.name.strip() if req.name is not None else term.name
    new_order = req.term_order if req.term_order is not None else term.term_order
    await _ensure_term_fields_available(
        db,
        session.id,
        name=name if req.name is not None else None,
        term_order=new_order if req.term_order is not None else None,
        exclude_id=term.id,
    )

    term.start_date = new_start
    term.end_date = new_end
    if req.name is not None:
        term.name = name
    if req.term_order is not None:
        term.term_order = new_order
    if req.is_locked_for_scoring is not None:
        term.is_locked_for_scoring = req.is_locked_for_scoring

    if req.is_current is True:
        await _unset_current_terms(db, school_id, exclude_id=term.id)
        term.is_current = True
    elif req.is_current is False:
        term.is_current = False

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_TERM_UPDATED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={"changes": changes},
    )
    await _commit_or_conflict(
        db,
        message="This term could not be saved because its details conflict with another term.",
        code="TERM_CONFLICT",
    )
    await db.refresh(term)
    return term


async def retire_term(
    db: AsyncSession,
    school_id: UUID,
    term_id: UUID,
    audit: AuditContext,
) -> AcademicTerm:
    term = await _get_term(db, school_id, term_id)
    if term.is_locked_for_scoring:
        raise ValidationException(
            "This term is locked for scoring, so it cannot be retired. Please unlock it first."
        )
    if term.is_current:
        raise ValidationException(
            "This is the current term, so it cannot be retired yet. Please mark another term "
            "as current first."
        )

    term.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="ACADEMIC_TERM_RETIRED",
        resource_type="AcademicTerm",
        resource_id=term.id,
        diff_payload={"deleted_at": term.deleted_at},
    )
    await _commit_or_conflict(
        db,
        message="This term could not be retired. Please try again.",
        code="TERM_RETIRE_CONFLICT",
    )
    await db.refresh(term)
    return term


