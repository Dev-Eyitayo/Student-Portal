"""Manual payments, FIFO allocation, voiding/reversals, receipts, and student ledgers."""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time, timedelta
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
from app.core.storage import storage_service
from app.modules.academic_structure.models import (
    AcademicTerm,
    ClassGroup,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.finances.gateways import (
    quantize_money,
)
from app.modules.finances.models import (
    FeePayment,
    PaymentAllocation,
    StudentFeeInvoice,
    StudentFeeItem,
    StudentFinanceAccount,
    StudentLedgerEntry,
)
from app.modules.finances.schemas import (
    ManualPaymentCreateRequest,
    PaymentReceiptResponse,
    ReceiptAllocationLine,
    StudentFinanceLedgerResponse,
)
from app.modules.finances.services.helpers import (
    _get_or_create_finance_settings,
    _get_or_create_student_account_locked,
    _next_sequence,
    _now_utc,
    _recalculate_invoice_totals,
)
from app.modules.finances.services.invoicing import _build_invoice_response
from app.modules.identity.models import School, User
from app.modules.students.models import Student, StudentEnrollment


def _allocate_items_on_invoice(
    inv: StudentFeeInvoice,
    alloc_amt: Decimal,
    target_item_ids: set[UUID] | None,
) -> None:
    """Distributes an invoice allocation across ACTIVE line items, smallest remaining balance first."""
    active_items = [
        it
        for it in inv.items
        if it.status == "ACTIVE"
        and it.deleted_at is None
        and quantize_money(it.amount - it.paid_amount) > Decimal("0.00")
    ]
    if not active_items or alloc_amt <= Decimal("0.00"):
        return

    def _sort_key(it: StudentFeeItem) -> tuple[int, Decimal, datetime, UUID]:
        is_selected = 0 if (target_item_ids and it.id in target_item_ids) else 1
        item_balance = quantize_money(it.amount - it.paid_amount)
        return (is_selected, item_balance, it.created_at, it.id)

    active_items.sort(key=_sort_key)
    left = alloc_amt
    for it in active_items:
        if left <= Decimal("0.00"):
            break
        item_balance = quantize_money(it.amount - it.paid_amount)
        if item_balance <= Decimal("0.00"):
            continue
        pay_item = min(left, item_balance)
        it.paid_amount = quantize_money(it.paid_amount + pay_item)
        left = quantize_money(left - pay_item)


async def _allocate_payment_fifo(
    db: AsyncSession,
    *,
    school_id: UUID,
    payment: FeePayment,
    target_invoice_id: UUID | None,
    target_item_ids: list[UUID] | None = None,
    actor_id: UUID | None,
    paid_at: datetime,
    grace_days: int,
    enable_deadline: bool,
) -> None:
    acct = await _get_or_create_student_account_locked(db, school_id, payment.student_id)
    open_stmt = (
        select(StudentFeeInvoice)
        .options(
            selectinload(StudentFeeInvoice.items),
            selectinload(StudentFeeInvoice.adjustments),
        )
        .where(
            StudentFeeInvoice.school_id == school_id,
            StudentFeeInvoice.student_id == payment.student_id,
            StudentFeeInvoice.deleted_at.is_(None),
            StudentFeeInvoice.status.in_(("ISSUED", "PARTIALLY_PAID")),
        )
        .order_by(StudentFeeInvoice.created_at.asc(), StudentFeeInvoice.id.asc())
        .with_for_update()
    )
    open_invoices = list((await db.execute(open_stmt)).scalars().all())

    if target_invoice_id is not None:
        open_invoices.sort(key=lambda inv: 0 if inv.id == target_invoice_id else 1)

    # Backdated manual payment before deadline+grace auto-waives unwaived late penalties
    paid_date = paid_at.date()
    if enable_deadline:
        for inv in open_invoices:
            if inv.due_date is not None and paid_date <= (
                inv.due_date + timedelta(days=grace_days)
            ):
                changed = False
                for adj in inv.adjustments:
                    if adj.adjustment_type == "LATE_PENALTY" and not adj.is_waived:
                        adj.is_waived = True
                        adj.waived_at = _now_utc()
                        adj.waived_by_id = actor_id
                        adj.waiver_reason = "Auto-waived: payment dated on or before deadline"
                        changed = True
                        db.add(
                            StudentLedgerEntry(
                                school_id=school_id,
                                student_id=payment.student_id,
                                academic_term_id=inv.academic_term_id,
                                entry_type="PENALTY_WAIVED",
                                reference_type="StudentFeeAdjustment",
                                reference_id=adj.id,
                                debit_amount=Decimal("0.00"),
                                credit_amount=abs(adj.signed_amount),
                                description=f"Auto-waived penalty (paid on {paid_date})",
                                created_by_id=actor_id,
                            )
                        )
                if changed:
                    _recalculate_invoice_totals(inv)

    remaining = quantize_money(payment.tuition_allocated_amount)
    for inv in open_invoices:
        if remaining <= Decimal("0.00"):
            break
        if inv.balance_due <= Decimal("0.00"):
            continue
        alloc_amt = min(remaining, inv.balance_due)
        db.add(
            PaymentAllocation(
                school_id=school_id,
                fee_payment_id=payment.id,
                invoice_id=inv.id,
                allocated_amount=alloc_amt,
                status="ACTIVE",
            )
        )
        inv.amount_paid = quantize_money(inv.amount_paid + alloc_amt)
        _allocate_items_on_invoice(
            inv,
            alloc_amt,
            set(target_item_ids) if target_item_ids else None,
        )
        _recalculate_invoice_totals(inv)
        remaining = quantize_money(remaining - alloc_amt)

    allocated_total = quantize_money(payment.tuition_allocated_amount - remaining)
    if allocated_total > Decimal("0.00"):
        db.add(
            StudentLedgerEntry(
                school_id=school_id,
                student_id=payment.student_id,
                academic_term_id=open_invoices[0].academic_term_id if open_invoices else None,
                entry_type="PAYMENT_RECEIVED",
                reference_type="FeePayment",
                reference_id=payment.id,
                debit_amount=Decimal("0.00"),
                credit_amount=allocated_total,
                description=f"Payment {payment.receipt_number} via {payment.channel}",
                created_by_id=actor_id,
            )
        )

    if remaining > Decimal("0.00"):
        acct.credit_balance = quantize_money(acct.credit_balance + remaining)
        db.add(
            StudentLedgerEntry(
                school_id=school_id,
                student_id=payment.student_id,
                academic_term_id=None,
                entry_type="CREDIT_ADDED",
                reference_type="FeePayment",
                reference_id=payment.id,
                debit_amount=Decimal("0.00"),
                credit_amount=remaining,
                description=f"Overpayment credit from {payment.receipt_number}",
                created_by_id=actor_id,
            )
        )


async def record_manual_payment(
    db: AsyncSession, school_id: UUID, req: ManualPaymentCreateRequest, audit: AuditContext
) -> FeePayment:
    student = await db.scalar(
        select(Student).where(
            Student.id == req.student_id,
            Student.school_id == school_id,
            Student.deleted_at.is_(None),
        )
    )
    if student is None:
        raise ResourceNotFoundException("Student", str(req.student_id))

    if req.idempotency_key:
        dup = await db.scalar(
            select(FeePayment).where(
                FeePayment.school_id == school_id,
                FeePayment.idempotency_key == req.idempotency_key,
                FeePayment.deleted_at.is_(None),
            )
        )
        if dup is not None:
            return dup

    paid_at = req.paid_at or _now_utc()
    if paid_at.tzinfo is None:
        paid_at = paid_at.replace(tzinfo=UTC)
    if paid_at > _now_utc() + timedelta(minutes=5):
        raise ValidationException("Payment date cannot be in the future.")

    settings_row = await _get_or_create_finance_settings(db, school_id)
    amount = quantize_money(req.amount)
    rcp_seq = await _next_sequence(db, school_id, "receipt")
    receipt_number = f"RCP-{rcp_seq:05d}"

    payment = FeePayment(
        school_id=school_id,
        student_id=student.id,
        receipt_number=receipt_number,
        channel=req.channel,
        gateway_provider=None,
        status="SUCCEEDED",
        gross_amount=amount,
        platform_fee_amount=Decimal("0.00"),
        net_school_amount=amount,
        tuition_allocated_amount=amount,
        currency="NGN",
        bank_reference=req.bank_reference,
        notes=req.notes,
        idempotency_key=req.idempotency_key,
        paid_at=paid_at,
        recorded_by_id=audit.actor_id,
    )
    db.add(payment)
    await db.flush()

    await _allocate_payment_fifo(
        db,
        school_id=school_id,
        payment=payment,
        target_invoice_id=req.target_invoice_id,
        actor_id=audit.actor_id,
        paid_at=paid_at,
        grace_days=settings_row.default_grace_period_days,
        enable_deadline=settings_row.enable_deadline,
    )
    record_audit_log(
        db,
        audit,
        action="MANUAL_PAYMENT_RECORDED",
        resource_type="FeePayment",
        resource_id=payment.id,
        diff_payload={
            "receipt_number": receipt_number,
            "amount": str(amount),
            "channel": req.channel,
        },
    )
    await db.commit()
    await db.refresh(payment)
    return payment


async def void_payment(
    db: AsyncSession,
    school_id: UUID,
    payment_id: UUID,
    reason: str,
    audit: AuditContext,
) -> FeePayment:
    payment = (
        await db.execute(
            select(FeePayment)
            .options(selectinload(FeePayment.allocations))
            .where(
                FeePayment.id == payment_id,
                FeePayment.school_id == school_id,
                FeePayment.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if payment is None:
        raise ResourceNotFoundException("Payment", str(payment_id))
    if payment.status != "SUCCEEDED":
        raise ValidationException(
            "Only completed payments can be cancelled. Please check the payment status and try again."
        )

    acct = await _get_or_create_student_account_locked(db, school_id, payment.student_id)
    active_allocs = [a for a in payment.allocations if a.status == "ACTIVE"]
    allocated_sum = sum((a.allocated_amount for a in active_allocs), Decimal("0.00"))
    excess_credit = max(
        Decimal("0.00"), quantize_money(payment.tuition_allocated_amount - allocated_sum)
    )
    if excess_credit > Decimal("0.00"):
        acct.credit_balance = max(
            Decimal("0.00"), quantize_money(acct.credit_balance - excess_credit)
        )

    inv_ids = sorted({a.invoice_id for a in active_allocs})
    if inv_ids:
        invoices = {
            inv.id: inv
            for inv in (
                await db.execute(
                    select(StudentFeeInvoice)
                    .options(
                        selectinload(StudentFeeInvoice.items),
                        selectinload(StudentFeeInvoice.adjustments),
                    )
                    .where(StudentFeeInvoice.id.in_(inv_ids))
                    .order_by(StudentFeeInvoice.created_at.asc(), StudentFeeInvoice.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        }
        for alloc in active_allocs:
            alloc.status = "REVERSED"
            inv = invoices.get(alloc.invoice_id)
            if inv is not None:
                inv.amount_paid = max(
                    Decimal("0.00"), quantize_money(inv.amount_paid - alloc.allocated_amount)
                )
                # Reverse item-level paid_amount so future allocations stay accurate
                rev_left = quantize_money(alloc.allocated_amount)
                paid_items = sorted(
                    [
                        it
                        for it in inv.items
                        if it.status == "ACTIVE"
                        and it.deleted_at is None
                        and it.paid_amount > Decimal("0.00")
                    ],
                    key=lambda it: (it.paid_amount, it.created_at),
                    reverse=True,
                )
                for it in paid_items:
                    if rev_left <= Decimal("0.00"):
                        break
                    dec = min(rev_left, it.paid_amount)
                    it.paid_amount = quantize_money(it.paid_amount - dec)
                    rev_left = quantize_money(rev_left - dec)
                _recalculate_invoice_totals(inv)

    payment.status = "REVERSED"
    payment.reversed_at = _now_utc()
    payment.reversed_by_id = audit.actor_id
    payment.reversal_reason = reason.strip()

    db.add(
        StudentLedgerEntry(
            school_id=school_id,
            student_id=payment.student_id,
            academic_term_id=None,
            entry_type="PAYMENT_REVERSED",
            reference_type="FeePayment",
            reference_id=payment.id,
            debit_amount=payment.tuition_allocated_amount,
            credit_amount=Decimal("0.00"),
            description=f"Voided {payment.receipt_number}: {reason.strip()}",
            created_by_id=audit.actor_id,
        )
    )
    record_audit_log(
        db,
        audit,
        action="PAYMENT_VOIDED",
        resource_type="FeePayment",
        resource_id=payment.id,
        diff_payload={"reason": reason.strip(), "amount": str(payment.tuition_allocated_amount)},
    )
    await db.commit()
    await db.refresh(payment)
    return payment


def _build_payments_stmt(
    school_id: UUID,
    *,
    channel: str | None = None,
    status_filter: str | None = None,
    student_id: UUID | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    scope: PermissionScope | None = None,
):
    stmt = (
        select(FeePayment, Student, User)
        .join(Student, FeePayment.student_id == Student.id)
        .outerjoin(User, FeePayment.recorded_by_id == User.id)
        .where(FeePayment.school_id == school_id, FeePayment.deleted_at.is_(None))
        .order_by(FeePayment.paid_at.desc(), FeePayment.created_at.desc())
    )
    if channel and channel != "ALL":
        stmt = stmt.where(FeePayment.channel == channel)
    if status_filter and status_filter != "ALL":
        stmt = stmt.where(FeePayment.status == status_filter)
    if student_id is not None:
        stmt = stmt.where(FeePayment.student_id == student_id)
    if date_from is not None:
        stmt = stmt.where(FeePayment.paid_at >= datetime.combine(date_from, time.min, tzinfo=UTC))
    if date_to is not None:
        stmt = stmt.where(
            FeePayment.paid_at < datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=UTC)
        )
    if search and search.strip():
        q = f"%{search.strip()}%"
        stmt = stmt.where(
            (Student.first_name.ilike(q))
            | (Student.last_name.ilike(q))
            | (Student.admission_number.ilike(q))
            | (FeePayment.receipt_number.ilike(q))
            | (FeePayment.bank_reference.ilike(q))
            | (FeePayment.gateway_reference.ilike(q))
        )
    if scope is not None and not scope.unscoped:
        scoped_students = (
            select(StudentEnrollment.student_id)
            .join(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.deleted_at.is_(None),
                build_scope_filter(
                    scope,
                    department_column=ClassGroup.department_id,
                    academic_level_column=ClassGroup.academic_level_id,
                    class_group_column=ClassGroup.id,
                ),
            )
        )
        stmt = stmt.where(FeePayment.student_id.in_(scoped_students))
    return stmt


def _serialize_payment_rows(rows: list[Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": p.id,
            "school_id": p.school_id,
            "student_id": p.student_id,
            "student_name": f"{s.first_name} {s.last_name}".strip(),
            "admission_number": s.admission_number,
            "class_group_name": None,
            "receipt_number": p.receipt_number,
            "channel": p.channel,
            "gateway_provider": p.gateway_provider,
            "status": p.status,
            "gross_amount": p.gross_amount,
            "platform_fee_amount": p.platform_fee_amount,
            "net_school_amount": p.net_school_amount,
            "tuition_allocated_amount": p.tuition_allocated_amount,
            "currency": p.currency,
            "gateway_reference": p.gateway_reference,
            "bank_reference": p.bank_reference,
            "notes": p.notes,
            "paid_at": p.paid_at,
            "recorded_by_name": f"{u.first_name} {u.last_name}".strip() if u else "Online Checkout",
            "reversed_at": p.reversed_at,
            "reversal_reason": p.reversal_reason,
        }
        for p, s, u in rows
    ]


async def list_payments(
    db: AsyncSession,
    school_id: UUID,
    *,
    channel: str | None = None,
    status_filter: str | None = None,
    student_id: UUID | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict[str, Any]]:
    stmt = _build_payments_stmt(
        school_id,
        channel=channel,
        status_filter=status_filter,
        student_id=student_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
    )
    rows = (await db.execute(stmt)).all()
    return _serialize_payment_rows(list(rows))


async def list_payments_paginated(
    db: AsyncSession,
    school_id: UUID,
    *,
    channel: str | None = None,
    status_filter: str | None = None,
    student_id: UUID | None = None,
    search: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    scope: PermissionScope | None = None,
    page: int = 1,
    page_size: int = 25,
) -> tuple[list[dict[str, Any]], PageMeta]:
    stmt = _build_payments_stmt(
        school_id,
        channel=channel,
        status_filter=status_filter,
        student_id=student_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
        scope=scope,
    )
    total = int(
        (
            await db.execute(select(func.count()).select_from(stmt.order_by(None).subquery()))
        ).scalar_one()
    )
    paged_stmt = stmt.offset((page - 1) * page_size).limit(page_size)
    rows = (await db.execute(paged_stmt)).all()
    return _serialize_payment_rows(list(rows)), PageMeta.build(
        page=page, page_size=page_size, total=total
    )


async def get_payment_receipt(
    db: AsyncSession, school_id: UUID, payment_id: UUID
) -> PaymentReceiptResponse:
    row = (
        await db.execute(
            select(FeePayment, Student, School, User)
            .join(Student, FeePayment.student_id == Student.id)
            .join(School, FeePayment.school_id == School.id)
            .outerjoin(User, FeePayment.recorded_by_id == User.id)
            .options(selectinload(FeePayment.allocations))
            .where(
                FeePayment.id == payment_id,
                FeePayment.school_id == school_id,
                FeePayment.deleted_at.is_(None),
            )
        )
    ).one_or_none()
    if row is None:
        raise ResourceNotFoundException("Payment receipt", str(payment_id))

    payment, student, school, user = row
    if not payment.receipt_number:
        raise ValidationException(
            "A receipt is only available after the payment is confirmed. Please wait for the payment to complete or record a confirmed payment first."
        )

    alloc_lines: list[ReceiptAllocationLine] = []
    inv_ids = [a.invoice_id for a in payment.allocations if a.status == "ACTIVE"]
    if inv_ids:
        inv_rows = (
            await db.execute(
                select(StudentFeeInvoice, AcademicTerm)
                .join(AcademicTerm, StudentFeeInvoice.academic_term_id == AcademicTerm.id)
                .where(StudentFeeInvoice.id.in_(inv_ids))
            )
        ).all()
        inv_map = {inv.id: (inv, term.name) for inv, term in inv_rows}
        for a in payment.allocations:
            if a.status != "ACTIVE":
                continue
            inv_pair = inv_map.get(a.invoice_id)
            if inv_pair:
                inv, tname = inv_pair
                alloc_lines.append(
                    ReceiptAllocationLine(
                        invoice_number=inv.invoice_number,
                        term_name=tname,
                        allocated_amount=a.allocated_amount,
                        remaining_balance=inv.balance_due,
                    )
                )

    total_outstanding = (
        await db.scalar(
            select(func.coalesce(func.sum(StudentFeeInvoice.balance_due), Decimal("0.00"))).where(
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.student_id == student.id,
                StudentFeeInvoice.status != "VOID",
                StudentFeeInvoice.deleted_at.is_(None),
            )
        )
    ) or Decimal("0.00")

    acct = await db.scalar(
        select(StudentFinanceAccount).where(
            StudentFinanceAccount.school_id == school_id,
            StudentFinanceAccount.student_id == student.id,
            StudentFinanceAccount.deleted_at.is_(None),
        )
    )
    digest = (
        hashlib.sha256(
            f"{school.id}:{payment.id}:{payment.receipt_number}:{payment.gross_amount}".encode()
        )
        .hexdigest()[:16]
        .upper()
    )

    return PaymentReceiptResponse(
        payment_id=payment.id,
        receipt_number=payment.receipt_number,
        school_name=school.name,
        school_logo_url=storage_service.public_url(school.logo_storage_path),
        school_address=school.address,
        student_name=f"{student.first_name} {student.last_name}".strip(),
        admission_number=student.admission_number,
        channel=payment.channel,
        gateway_provider=payment.gateway_provider,
        reference=payment.bank_reference or payment.gateway_reference,
        gross_amount=payment.gross_amount,
        platform_fee_amount=payment.platform_fee_amount,
        tuition_allocated_amount=payment.tuition_allocated_amount,
        currency=payment.currency,
        paid_at=payment.paid_at,
        recorded_by_name=f"{user.first_name} {user.last_name}".strip()
        if user
        else "Online Checkout",
        allocations=alloc_lines,
        total_outstanding_balance=quantize_money(Decimal(total_outstanding)),
        credit_balance=acct.credit_balance if acct else Decimal("0.00"),
        verification_digest=digest,
    )


async def get_student_finance_ledger(
    db: AsyncSession, school_id: UUID, student_id: UUID
) -> StudentFinanceLedgerResponse:
    student = await db.scalar(
        select(Student).where(
            Student.id == student_id,
            Student.school_id == school_id,
            Student.deleted_at.is_(None),
        )
    )
    if student is None:
        raise ResourceNotFoundException("Student", str(student_id))

    settings_row = await _get_or_create_finance_settings(db, school_id)
    inv_rows = (
        await db.execute(
            select(StudentFeeInvoice, AcademicTerm)
            .join(AcademicTerm, StudentFeeInvoice.academic_term_id == AcademicTerm.id)
            .options(
                selectinload(StudentFeeInvoice.items),
                selectinload(StudentFeeInvoice.adjustments),
            )
            .where(
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.student_id == student_id,
                StudentFeeInvoice.status != "VOID",
                StudentFeeInvoice.deleted_at.is_(None),
            )
            .order_by(StudentFeeInvoice.created_at.desc())
        )
    ).all()

    today = _now_utc().date()
    invoices = [
        _build_invoice_response(
            inv,
            student=student,
            term_name=term.name,
            today=today,
            grace_days=settings_row.default_grace_period_days,
            enable_deadline=settings_row.enable_deadline,
        )
        for inv, term in inv_rows
    ]
    payments = await list_payments(db, school_id, student_id=student_id)
    entries = (
        (
            await db.execute(
                select(StudentLedgerEntry)
                .where(
                    StudentLedgerEntry.school_id == school_id,
                    StudentLedgerEntry.student_id == student_id,
                    StudentLedgerEntry.deleted_at.is_(None),
                )
                .order_by(StudentLedgerEntry.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    acct = await db.scalar(
        select(StudentFinanceAccount).where(
            StudentFinanceAccount.school_id == school_id,
            StudentFinanceAccount.student_id == student_id,
            StudentFinanceAccount.deleted_at.is_(None),
        )
    )
    total_billed = quantize_money(sum((i.total_due for i in invoices), Decimal("0.00")))
    total_paid = quantize_money(sum((i.amount_paid for i in invoices), Decimal("0.00")))
    total_outstanding = quantize_money(sum((i.balance_due for i in invoices), Decimal("0.00")))

    return StudentFinanceLedgerResponse(
        student_id=student.id,
        student_name=f"{student.first_name} {student.last_name}".strip(),
        admission_number=student.admission_number,
        credit_balance=acct.credit_balance if acct else Decimal("0.00"),
        total_billed=total_billed,
        total_paid=total_paid,
        total_outstanding=total_outstanding,
        invoices=invoices,
        payments=payments,
        ledger_entries=list(entries),
    )
