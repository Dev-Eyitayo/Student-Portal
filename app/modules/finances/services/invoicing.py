"""Term invoicing, anytime fee billing, invoice adjustments, and penalty waivers."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import PermissionScope, build_scope_filter
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.finances.gateways import (
    quantize_money,
)
from app.modules.finances.models import (
    FeeSchedule,
    StudentFeeAdjustment,
    StudentFeeInvoice,
    StudentFeeItem,
    StudentLedgerEntry,
)
from app.modules.finances.schemas import (
    AnytimeFeeCreateRequest,
    FeeItemCreateRequest,
    FeeScheduleCreateRequest,
    FeeScheduleImpactResponse,
    InvoiceAdjustmentCreateRequest,
    InvoiceItemCreateRequest,
    StudentFeeInvoiceResponse,
)
from app.modules.finances.services.helpers import (
    _SCOPE_PRECEDENCE,
    _apply_available_credit_to_invoice,
    _ensure_default_categories,
    _get_or_create_finance_settings,
    _get_or_create_student_account_locked,
    _next_sequence,
    _now_utc,
    _recalculate_invoice_totals,
)
from app.modules.finances.services.setup import create_fee_item, create_fee_schedule
from app.modules.students.models import Student, StudentEnrollment


async def _matching_enrollments_for_schedule(
    db: AsyncSession,
    school_id: UUID,
    sched: FeeSchedule,
    session_id: UUID,
    student_ids: list[UUID] | None = None,
) -> list[tuple[StudentEnrollment, ClassGroup, AcademicLevel]]:
    stmt = (
        select(StudentEnrollment, ClassGroup, AcademicLevel)
        .join(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
        .join(AcademicLevel, ClassGroup.academic_level_id == AcademicLevel.id)
        .join(Student, StudentEnrollment.student_id == Student.id)
        .where(
            StudentEnrollment.school_id == school_id,
            StudentEnrollment.academic_session_id == session_id,
            StudentEnrollment.deleted_at.is_(None),
            StudentEnrollment.enrollment_status.in_(("ENROLLED", "PROMOTED", "REPEATING")),
            Student.status == "ACTIVE",
            Student.deleted_at.is_(None),
        )
    )
    if student_ids:
        stmt = stmt.where(StudentEnrollment.student_id.in_(student_ids))
    if sched.target_scope == "LEVEL_CATEGORY":
        stmt = stmt.where(AcademicLevel.category == sched.target_level_category)
    elif sched.target_scope == "ACADEMIC_LEVEL":
        stmt = stmt.where(ClassGroup.academic_level_id == sched.academic_level_id)
    elif sched.target_scope == "DEPARTMENT":
        stmt = stmt.where(ClassGroup.department_id == sched.department_id)
        if sched.academic_level_id is not None:
            stmt = stmt.where(ClassGroup.academic_level_id == sched.academic_level_id)
    elif sched.target_scope == "CLASS_GROUP":
        stmt = stmt.where(ClassGroup.id == sched.class_group_id)

    return list((await db.execute(stmt)).all())


async def preview_fee_schedule_impact(
    db: AsyncSession,
    school_id: UUID,
    fee_schedule_id: UUID,
    student_ids: list[UUID] | None = None,
) -> FeeScheduleImpactResponse:
    sched = await db.scalar(
        select(FeeSchedule).where(
            FeeSchedule.id == fee_schedule_id,
            FeeSchedule.school_id == school_id,
            FeeSchedule.deleted_at.is_(None),
        )
    )
    if sched is None:
        raise ResourceNotFoundException("Fee schedule", str(fee_schedule_id))
    if not sched.is_active:
        raise ValidationException("This fee schedule is inactive and cannot be billed.")
    term = await db.scalar(select(AcademicTerm).where(AcademicTerm.id == sched.academic_term_id))
    if term is None:
        raise ResourceNotFoundException("Academic term", str(sched.academic_term_id))

    matches = await _matching_enrollments_for_schedule(
        db, school_id, sched, term.academic_session_id, student_ids
    )
    matched_student_ids = [enr.student_id for enr, _, _ in matches]
    if not matched_student_ids:
        return FeeScheduleImpactResponse(
            fee_schedule_id=sched.id,
            affected_student_count=0,
            existing_invoice_count=0,
            unbilled_student_count=0,
            reopen_paid_count=0,
        )

    existing_invoices = (
        (
            await db.execute(
                select(StudentFeeInvoice).where(
                    StudentFeeInvoice.school_id == school_id,
                    StudentFeeInvoice.academic_term_id == sched.academic_term_id,
                    StudentFeeInvoice.student_id.in_(matched_student_ids),
                    StudentFeeInvoice.status != "VOID",
                    StudentFeeInvoice.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    inv_by_student = {inv.student_id: inv for inv in existing_invoices}
    reopen_paid = sum(1 for inv in existing_invoices if inv.status == "PAID")
    return FeeScheduleImpactResponse(
        fee_schedule_id=sched.id,
        affected_student_count=len(matched_student_ids),
        existing_invoice_count=len(existing_invoices),
        unbilled_student_count=len(matched_student_ids) - len(inv_by_student),
        reopen_paid_count=reopen_paid,
    )


async def apply_fee_schedule_to_students(
    db: AsyncSession,
    school_id: UUID,
    fee_schedule_id: UUID,
    student_ids: list[UUID] | None,
    audit: AuditContext,
) -> dict[str, int]:
    sched = await db.scalar(
        select(FeeSchedule)
        .options(selectinload(FeeSchedule.fee_item))
        .where(
            FeeSchedule.id == fee_schedule_id,
            FeeSchedule.school_id == school_id,
            FeeSchedule.deleted_at.is_(None),
        )
    )
    if sched is None:
        raise ResourceNotFoundException("Fee schedule", str(fee_schedule_id))
    if not sched.is_active:
        raise ValidationException("This fee schedule is inactive and cannot be billed.")
    term = await db.scalar(select(AcademicTerm).where(AcademicTerm.id == sched.academic_term_id))
    if term is None:
        raise ResourceNotFoundException("Academic term", str(sched.academic_term_id))

    settings_row = await _get_or_create_finance_settings(db, school_id)
    effective_due_date = sched.due_date or (
        settings_row.default_due_date if settings_row.enable_deadline else None
    )
    matches = await _matching_enrollments_for_schedule(
        db, school_id, sched, term.academic_session_id, student_ids
    )

    billed_count = 0
    skipped_count = 0
    created_invoices = 0

    for enr, _, _ in matches:
        acct = await _get_or_create_student_account_locked(db, school_id, enr.student_id)
        inv = (
            await db.execute(
                select(StudentFeeInvoice)
                .options(
                    selectinload(StudentFeeInvoice.items),
                    selectinload(StudentFeeInvoice.adjustments),
                )
                .where(
                    StudentFeeInvoice.school_id == school_id,
                    StudentFeeInvoice.student_id == enr.student_id,
                    StudentFeeInvoice.academic_term_id == sched.academic_term_id,
                    StudentFeeInvoice.status != "VOID",
                    StudentFeeInvoice.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

        if inv is None:
            seq = await _next_sequence(db, school_id, "invoice")
            inv = StudentFeeInvoice(
                school_id=school_id,
                student_id=enr.student_id,
                student_enrollment_id=enr.id,
                academic_term_id=sched.academic_term_id,
                invoice_number=f"INV-{seq:05d}",
                status="ISSUED",
                due_date=effective_due_date,
                issued_at=_now_utc(),
                items=[],
                adjustments=[],
            )
            db.add(inv)
            await db.flush()
            created_invoices += 1

        already_has = any(
            (it.fee_schedule_id == sched.id or it.fee_item_id == sched.fee_item_id)
            and it.status == "ACTIVE"
            and it.deleted_at is None
            for it in inv.items
        )
        if already_has:
            skipped_count += 1
            continue

        item_row = StudentFeeItem(
            school_id=school_id,
            invoice_id=inv.id,
            fee_item_id=sched.fee_item_id,
            fee_schedule_id=sched.id,
            description=sched.fee_item.name if sched.fee_item else "Fee",
            quantity=1,
            unit_amount=sched.amount,
            amount=sched.amount,
            is_optional=sched.fee_item.is_optional if sched.fee_item else False,
            source="SCHEDULE",
            status="ACTIVE",
        )
        db.add(item_row)
        inv.items.append(item_row)
        if inv.due_date is None and effective_due_date is not None:
            inv.due_date = effective_due_date
        _recalculate_invoice_totals(inv)

        db.add(
            StudentLedgerEntry(
                school_id=school_id,
                student_id=enr.student_id,
                academic_term_id=sched.academic_term_id,
                entry_type="ITEM_ADDED",
                reference_type="StudentFeeInvoice",
                reference_id=inv.id,
                debit_amount=sched.amount,
                credit_amount=Decimal("0.00"),
                description=f"Billed {item_row.description} ({inv.invoice_number})",
                created_by_id=audit.actor_id,
            )
        )
        await _apply_available_credit_to_invoice(db, school_id, acct, inv, audit.actor_id)
        billed_count += 1

    record_audit_log(
        db,
        audit,
        action="FEE_SCHEDULE_APPLIED",
        resource_type="FeeSchedule",
        resource_id=sched.id,
        diff_payload={
            "billed": billed_count,
            "skipped": skipped_count,
            "created_invoices": created_invoices,
        },
    )
    await db.commit()
    return {
        "billed": billed_count,
        "skipped": skipped_count,
        "created_invoices": created_invoices,
    }


async def create_anytime_fee(
    db: AsyncSession, school_id: UUID, req: AnytimeFeeCreateRequest, audit: AuditContext
) -> dict[str, Any]:
    cats = await _ensure_default_categories(db, school_id)
    cat_id = req.fee_category_id or (
        next(
            (c.id for c in cats if c.code == ("OPTIONAL" if req.is_optional else "LEVIES")),
            cats[0].id,
        )
    )
    item_dict = await create_fee_item(
        db,
        school_id,
        FeeItemCreateRequest(
            fee_category_id=cat_id,
            name=req.name,
            default_amount=req.amount,
            is_optional=req.is_optional,
            is_recurring=req.is_recurring,
        ),
        audit,
    )
    sched = await create_fee_schedule(
        db,
        school_id,
        FeeScheduleCreateRequest(
            academic_term_id=req.academic_term_id,
            fee_item_id=item_dict["id"],
            target_scope=req.target_scope,
            target_level_category=req.target_level_category,
            academic_level_id=req.academic_level_id,
            department_id=req.department_id,
            class_group_id=req.class_group_id,
            amount=req.amount,
            due_date=req.due_date,
        ),
        audit,
    )
    apply_result: dict[str, int] | None = None
    if req.apply_immediately:
        apply_result = await apply_fee_schedule_to_students(
            db, school_id, sched.id, req.student_ids, audit
        )
    return {
        "fee_item_id": str(item_dict["id"]),
        "fee_schedule_id": str(sched.id),
        "applied": apply_result,
    }


def _resolve_schedules_for_class_group(
    schedules: list[FeeSchedule], cg: ClassGroup, level: AcademicLevel
) -> list[FeeSchedule]:
    """Resolve mandatory (non-optional) schedules using deterministic specificity precedence."""
    best_by_item: dict[UUID, tuple[int, FeeSchedule]] = {}
    for s in schedules:
        if not s.is_active or s.deleted_at is not None:
            continue
        if s.fee_item and s.fee_item.is_optional:
            continue
        matched = False
        if s.target_scope == "SCHOOL_WIDE":
            matched = True
        elif s.target_scope == "LEVEL_CATEGORY":
            matched = s.target_level_category == level.category
        elif s.target_scope == "ACADEMIC_LEVEL":
            matched = s.academic_level_id == cg.academic_level_id
        elif s.target_scope == "DEPARTMENT":
            matched = s.department_id == cg.department_id and (
                s.academic_level_id is None or s.academic_level_id == cg.academic_level_id
            )
        elif s.target_scope == "CLASS_GROUP":
            matched = s.class_group_id == cg.id
        if not matched:
            continue

        prio = _SCOPE_PRECEDENCE[s.target_scope]
        prev = best_by_item.get(s.fee_item_id)
        if prev is None or prio > prev[0]:
            best_by_item[s.fee_item_id] = (prio, s)

    return [sched for _, sched in best_by_item.values() if sched.amount > Decimal("0.00")]


async def bulk_generate_term_invoices(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID,
    audit: AuditContext,
    *,
    academic_level_id: UUID | None = None,
    class_group_id: UUID | None = None,
) -> dict[str, int]:
    term = await db.scalar(
        select(AcademicTerm).where(
            AcademicTerm.id == academic_term_id,
            AcademicTerm.school_id == school_id,
            AcademicTerm.deleted_at.is_(None),
        )
    )
    if term is None:
        raise ResourceNotFoundException("Academic term", str(academic_term_id))

    settings_row = await _get_or_create_finance_settings(db, school_id)
    schedules = (
        (
            await db.execute(
                select(FeeSchedule)
                .options(selectinload(FeeSchedule.fee_item))
                .where(
                    FeeSchedule.school_id == school_id,
                    FeeSchedule.academic_term_id == academic_term_id,
                    FeeSchedule.deleted_at.is_(None),
                    FeeSchedule.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )

    enr_stmt = (
        select(StudentEnrollment, ClassGroup, AcademicLevel)
        .join(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
        .join(AcademicLevel, ClassGroup.academic_level_id == AcademicLevel.id)
        .join(Student, StudentEnrollment.student_id == Student.id)
        .where(
            StudentEnrollment.school_id == school_id,
            StudentEnrollment.academic_session_id == term.academic_session_id,
            StudentEnrollment.deleted_at.is_(None),
            StudentEnrollment.enrollment_status.in_(("ENROLLED", "PROMOTED", "REPEATING")),
            Student.status == "ACTIVE",
            Student.deleted_at.is_(None),
        )
    )
    if academic_level_id is not None:
        enr_stmt = enr_stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if class_group_id is not None:
        enr_stmt = enr_stmt.where(ClassGroup.id == class_group_id)

    enrollments = (await db.execute(enr_stmt)).all()
    created = 0
    updated = 0

    for enr, cg, level in enrollments:
        resolved = _resolve_schedules_for_class_group(list(schedules), cg, level)
        if not resolved:
            continue

        acct = await _get_or_create_student_account_locked(db, school_id, enr.student_id)
        inv = (
            await db.execute(
                select(StudentFeeInvoice)
                .options(
                    selectinload(StudentFeeInvoice.items),
                    selectinload(StudentFeeInvoice.adjustments),
                )
                .where(
                    StudentFeeInvoice.school_id == school_id,
                    StudentFeeInvoice.student_id == enr.student_id,
                    StudentFeeInvoice.academic_term_id == academic_term_id,
                    StudentFeeInvoice.status != "VOID",
                    StudentFeeInvoice.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()

        default_due = settings_row.default_due_date if settings_row.enable_deadline else None
        sched_due = next((s.due_date for s in resolved if s.due_date is not None), default_due)

        if inv is None:
            seq = await _next_sequence(db, school_id, "invoice")
            inv = StudentFeeInvoice(
                school_id=school_id,
                student_id=enr.student_id,
                student_enrollment_id=enr.id,
                academic_term_id=academic_term_id,
                invoice_number=f"INV-{seq:05d}",
                status="ISSUED",
                due_date=sched_due,
                issued_at=_now_utc(),
                items=[],
                adjustments=[],
            )
            db.add(inv)
            await db.flush()
            created += 1
        else:
            updated += 1

        existing_item_ids = {
            it.fee_item_id
            for it in inv.items
            if it.status == "ACTIVE" and it.deleted_at is None and it.fee_item_id is not None
        }
        added_total = Decimal("0.00")
        for s in resolved:
            if s.fee_item_id in existing_item_ids:
                continue
            row = StudentFeeItem(
                school_id=school_id,
                invoice_id=inv.id,
                fee_item_id=s.fee_item_id,
                fee_schedule_id=s.id,
                description=s.fee_item.name if s.fee_item else "Tuition",
                quantity=1,
                unit_amount=s.amount,
                amount=s.amount,
                is_optional=False,
                source="SCHEDULE",
                status="ACTIVE",
            )
            db.add(row)
            inv.items.append(row)
            added_total = quantize_money(added_total + s.amount)

        if added_total > Decimal("0.00"):
            _recalculate_invoice_totals(inv)
            db.add(
                StudentLedgerEntry(
                    school_id=school_id,
                    student_id=enr.student_id,
                    academic_term_id=academic_term_id,
                    entry_type="INVOICE_ISSUED",
                    reference_type="StudentFeeInvoice",
                    reference_id=inv.id,
                    debit_amount=added_total,
                    credit_amount=Decimal("0.00"),
                    description=f"Issued term bill ({inv.invoice_number})",
                    created_by_id=audit.actor_id,
                )
            )
            await _apply_available_credit_to_invoice(db, school_id, acct, inv, audit.actor_id)

    record_audit_log(
        db,
        audit,
        action="BULK_INVOICES_GENERATED",
        resource_type="AcademicTerm",
        resource_id=academic_term_id,
        diff_payload={"created": created, "updated": updated},
    )
    await db.commit()
    return {"created": created, "updated": updated}


# ---------------------------------------------------------------------------
# Invoice Queries, Line Items, Adjustments & Waivers
# ---------------------------------------------------------------------------


def _build_invoice_response(
    inv: StudentFeeInvoice,
    *,
    student: Student | None = None,
    class_name: str | None = None,
    term_name: str | None = None,
    today: date | None = None,
    grace_days: int = 0,
    enable_deadline: bool = False,
) -> StudentFeeInvoiceResponse:
    now_d = today or _now_utc().date()
    is_overdue = bool(
        enable_deadline
        and inv.due_date is not None
        and inv.balance_due > Decimal("0.00")
        and inv.status != "VOID"
        and now_d > (inv.due_date + timedelta(days=grace_days))
    )
    return StudentFeeInvoiceResponse(
        id=inv.id,
        school_id=inv.school_id,
        student_id=inv.student_id,
        student_name=(f"{student.first_name} {student.last_name}".strip() if student else None),
        admission_number=student.admission_number if student else None,
        class_group_name=class_name,
        academic_term_id=inv.academic_term_id,
        term_name=term_name,
        invoice_number=inv.invoice_number,
        status=inv.status,
        subtotal_amount=inv.subtotal_amount,
        adjustment_total=inv.adjustment_total,
        credit_applied=inv.credit_applied,
        total_due=inv.total_due,
        amount_paid=inv.amount_paid,
        balance_due=inv.balance_due,
        due_date=inv.due_date,
        suppress_late_penalties=inv.suppress_late_penalties,
        is_overdue=is_overdue,
        items=[it for it in inv.items if it.deleted_at is None],
        adjustments=[adj for adj in inv.adjustments if adj.deleted_at is None],
    )


def _build_invoices_stmt(
    school_id: UUID,
    *,
    academic_term_id: UUID | None = None,
    class_group_id: UUID | None = None,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    status_filter: str | None = None,
    search: str | None = None,
    scope: PermissionScope | None = None,
):
    stmt = (
        select(StudentFeeInvoice, Student, ClassGroup, AcademicTerm)
        .join(Student, StudentFeeInvoice.student_id == Student.id)
        .outerjoin(
            StudentEnrollment, StudentFeeInvoice.student_enrollment_id == StudentEnrollment.id
        )
        .outerjoin(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
        .join(AcademicTerm, StudentFeeInvoice.academic_term_id == AcademicTerm.id)
        .options(
            selectinload(StudentFeeInvoice.items),
            selectinload(StudentFeeInvoice.adjustments),
        )
        .where(
            StudentFeeInvoice.school_id == school_id,
            StudentFeeInvoice.deleted_at.is_(None),
            StudentFeeInvoice.status != "VOID",
        )
        .order_by(Student.last_name, Student.first_name)
    )
    if academic_term_id is not None:
        stmt = stmt.where(StudentFeeInvoice.academic_term_id == academic_term_id)
    if class_group_id is not None:
        stmt = stmt.where(ClassGroup.id == class_group_id)
    if academic_level_id is not None:
        stmt = stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if department_id is not None:
        stmt = stmt.where(ClassGroup.department_id == department_id)
    if status_filter and status_filter != "ALL":
        if status_filter in {"OWING", "UNPAID_OR_PARTIAL"}:
            stmt = stmt.where(StudentFeeInvoice.balance_due > Decimal("0.00"))
        else:
            stmt = stmt.where(StudentFeeInvoice.status == status_filter)
    if search and search.strip():
        q = f"%{search.strip()}%"
        stmt = stmt.where(
            (Student.first_name.ilike(q))
            | (Student.last_name.ilike(q))
            | (Student.admission_number.ilike(q))
            | (StudentFeeInvoice.invoice_number.ilike(q))
        )
    if scope is not None and not scope.unscoped:
        stmt = stmt.where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )
    return stmt


def _serialize_invoice_rows(
    rows: list[Any],
    *,
    today: date,
    grace_days: int,
    enable_deadline: bool,
) -> list[StudentFeeInvoiceResponse]:
    return [
        _build_invoice_response(
            inv,
            student=stu,
            class_name=cg.display_name if cg else None,
            term_name=term.name,
            today=today,
            grace_days=grace_days,
            enable_deadline=enable_deadline,
        )
        for inv, stu, cg, term in rows
    ]


async def list_invoices(
    db: AsyncSession,
    school_id: UUID,
    *,
    academic_term_id: UUID | None = None,
    class_group_id: UUID | None = None,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    status_filter: str | None = None,
    search: str | None = None,
) -> list[StudentFeeInvoiceResponse]:
    settings_row = await _get_or_create_finance_settings(db, school_id)
    stmt = _build_invoices_stmt(
        school_id,
        academic_term_id=academic_term_id,
        class_group_id=class_group_id,
        academic_level_id=academic_level_id,
        department_id=department_id,
        status_filter=status_filter,
        search=search,
    )
    rows = (await db.execute(stmt)).all()
    return _serialize_invoice_rows(
        list(rows),
        today=_now_utc().date(),
        grace_days=settings_row.default_grace_period_days,
        enable_deadline=settings_row.enable_deadline,
    )


async def list_invoices_paginated(
    db: AsyncSession,
    school_id: UUID,
    *,
    academic_term_id: UUID | None = None,
    class_group_id: UUID | None = None,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    status_filter: str | None = None,
    search: str | None = None,
    scope: PermissionScope | None = None,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[StudentFeeInvoiceResponse], PageMeta]:
    settings_row = await _get_or_create_finance_settings(db, school_id)
    stmt = _build_invoices_stmt(
        school_id,
        academic_term_id=academic_term_id,
        class_group_id=class_group_id,
        academic_level_id=academic_level_id,
        department_id=department_id,
        status_filter=status_filter,
        search=search,
        scope=scope,
    )
    total = int(
        (
            await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))
        ).scalar_one()
    )
    paged_stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(paged_stmt)).all()
    items = _serialize_invoice_rows(
        list(rows),
        today=_now_utc().date(),
        grace_days=settings_row.default_grace_period_days,
        enable_deadline=settings_row.enable_deadline,
    )
    return items, PageMeta.build(page=page, page_size=page_size, total=total)


async def add_invoice_item(
    db: AsyncSession,
    school_id: UUID,
    invoice_id: UUID,
    req: InvoiceItemCreateRequest,
    audit: AuditContext,
) -> StudentFeeInvoiceResponse:
    inv = (
        await db.execute(
            select(StudentFeeInvoice)
            .options(
                selectinload(StudentFeeInvoice.items),
                selectinload(StudentFeeInvoice.adjustments),
            )
            .where(
                StudentFeeInvoice.id == invoice_id,
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if inv is None or inv.status == "VOID":
        raise ResourceNotFoundException("Invoice", str(invoice_id))

    acct = await _get_or_create_student_account_locked(db, school_id, inv.student_id)
    unit = quantize_money(req.unit_amount)
    amount = quantize_money(unit * Decimal(req.quantity))
    item = StudentFeeItem(
        school_id=school_id,
        invoice_id=inv.id,
        fee_item_id=req.fee_item_id,
        description=req.description.strip(),
        quantity=req.quantity,
        unit_amount=unit,
        amount=amount,
        is_optional=True,
        source="MANUAL",
        status="ACTIVE",
    )
    db.add(item)
    inv.items.append(item)
    _recalculate_invoice_totals(inv)
    db.add(
        StudentLedgerEntry(
            school_id=school_id,
            student_id=inv.student_id,
            academic_term_id=inv.academic_term_id,
            entry_type="ITEM_ADDED",
            reference_type="StudentFeeInvoice",
            reference_id=inv.id,
            debit_amount=amount,
            credit_amount=Decimal("0.00"),
            description=f"Added '{item.description}' to {inv.invoice_number}",
            created_by_id=audit.actor_id,
        )
    )
    await _apply_available_credit_to_invoice(db, school_id, acct, inv, audit.actor_id)
    record_audit_log(
        db,
        audit,
        action="INVOICE_ITEM_ADDED",
        resource_type="StudentFeeInvoice",
        resource_id=inv.id,
        diff_payload={"description": item.description, "amount": str(amount)},
    )
    await db.commit()
    await db.refresh(inv)
    return _build_invoice_response(inv)


async def add_invoice_adjustment(
    db: AsyncSession,
    school_id: UUID,
    invoice_id: UUID,
    req: InvoiceAdjustmentCreateRequest,
    audit: AuditContext,
) -> StudentFeeInvoiceResponse:
    inv = (
        await db.execute(
            select(StudentFeeInvoice)
            .options(
                selectinload(StudentFeeInvoice.items),
                selectinload(StudentFeeInvoice.adjustments),
            )
            .where(
                StudentFeeInvoice.id == invoice_id,
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if inv is None or inv.status == "VOID":
        raise ResourceNotFoundException("Invoice", str(invoice_id))

    amt = quantize_money(req.amount)
    signed = amt if req.adjustment_type == "SURCHARGE" else -amt
    adj = StudentFeeAdjustment(
        school_id=school_id,
        invoice_id=inv.id,
        fee_item_id=req.fee_item_id,
        adjustment_type=req.adjustment_type,
        signed_amount=signed,
        reason=req.reason.strip(),
        approved_by_id=audit.actor_id,
    )
    db.add(adj)
    inv.adjustments.append(adj)
    _recalculate_invoice_totals(inv)

    db.add(
        StudentLedgerEntry(
            school_id=school_id,
            student_id=inv.student_id,
            academic_term_id=inv.academic_term_id,
            entry_type="ADJUSTMENT_APPLIED",
            reference_type="StudentFeeInvoice",
            reference_id=inv.id,
            debit_amount=amt if signed > 0 else Decimal("0.00"),
            credit_amount=amt if signed < 0 else Decimal("0.00"),
            description=f"{req.adjustment_type.title()}: {req.reason.strip()}",
            created_by_id=audit.actor_id,
        )
    )
    record_audit_log(
        db,
        audit,
        action="INVOICE_ADJUSTMENT_ADDED",
        resource_type="StudentFeeInvoice",
        resource_id=inv.id,
        diff_payload={"type": req.adjustment_type, "signed_amount": str(signed)},
    )
    await db.commit()
    await db.refresh(inv)
    return _build_invoice_response(inv)


async def waive_penalty_adjustment(
    db: AsyncSession,
    school_id: UUID,
    adjustment_id: UUID,
    reason: str,
    suppress_future_penalties: bool,
    audit: AuditContext,
) -> StudentFeeInvoiceResponse:
    adj = await db.scalar(
        select(StudentFeeAdjustment).where(
            StudentFeeAdjustment.id == adjustment_id,
            StudentFeeAdjustment.school_id == school_id,
            StudentFeeAdjustment.deleted_at.is_(None),
        )
    )
    if adj is None:
        raise ResourceNotFoundException("Fee adjustment", str(adjustment_id))
    if adj.adjustment_type != "LATE_PENALTY":
        raise ValidationException("Only late payment penalties can be waived with this action.")
    if adj.is_waived:
        raise ValidationException("This penalty has already been waived.")

    inv = (
        await db.execute(
            select(StudentFeeInvoice)
            .options(
                selectinload(StudentFeeInvoice.items),
                selectinload(StudentFeeInvoice.adjustments),
            )
            .where(
                StudentFeeInvoice.id == adj.invoice_id,
                StudentFeeInvoice.school_id == school_id,
            )
            .with_for_update()
        )
    ).scalar_one()

    adj.is_waived = True
    adj.waived_at = _now_utc()
    adj.waived_by_id = audit.actor_id
    adj.waiver_reason = reason.strip()
    if suppress_future_penalties:
        inv.suppress_late_penalties = True
    _recalculate_invoice_totals(inv)

    db.add(
        StudentLedgerEntry(
            school_id=school_id,
            student_id=inv.student_id,
            academic_term_id=inv.academic_term_id,
            entry_type="PENALTY_WAIVED",
            reference_type="StudentFeeAdjustment",
            reference_id=adj.id,
            debit_amount=Decimal("0.00"),
            credit_amount=abs(adj.signed_amount),
            description=f"Waived penalty on {inv.invoice_number}: {reason.strip()}",
            created_by_id=audit.actor_id,
        )
    )
    record_audit_log(
        db,
        audit,
        action="LATE_PENALTY_WAIVED",
        resource_type="StudentFeeAdjustment",
        resource_id=adj.id,
        diff_payload={"reason": reason.strip(), "suppress_future": suppress_future_penalties},
    )
    await db.commit()
    await db.refresh(inv)
    return _build_invoice_response(inv)


# ---------------------------------------------------------------------------
# Payments, Allocation, Void/Reversal & Receipts
# ---------------------------------------------------------------------------
