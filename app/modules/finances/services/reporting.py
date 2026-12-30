"""Finance summaries, CSV exports, and scheduled overdue penalty application."""

from __future__ import annotations

import csv
from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from uuid import UUID

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.permissions import PermissionScope, build_scope_filter
from app.modules.academic_structure.models import ClassGroup
from app.modules.finances.gateways import (
    quantize_money,
)
from app.modules.finances.models import (
    FeePayment,
    PaymentAllocation,
    StudentFeeAdjustment,
    StudentFeeInvoice,
    StudentLedgerEntry,
)
from app.modules.finances.schemas import (
    FinanceSummaryResponse,
)
from app.modules.finances.services.helpers import (
    _get_or_create_finance_settings,
    _now_utc,
    _recalculate_invoice_totals,
)
from app.modules.finances.services.invoicing import list_invoices
from app.modules.finances.services.payments import list_payments
from app.modules.students.models import Student, StudentEnrollment


async def get_finance_summary(
    db: AsyncSession,
    school_id: UUID,
    academic_term_id: UUID | None = None,
    *,
    class_group_id: UUID | None = None,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    status_filter: str | None = None,
    search: str | None = None,
    scope: PermissionScope | None = None,
) -> FinanceSummaryResponse:
    settings_row = await _get_or_create_finance_settings(db, school_id)
    now_d = _now_utc().date()
    overdue_cutoff = now_d - timedelta(days=settings_row.default_grace_period_days)

    overdue_expr = (
        func.count(
            case(
                (
                    (StudentFeeInvoice.due_date.is_not(None))
                    & (StudentFeeInvoice.balance_due > Decimal("0.00"))
                    & (StudentFeeInvoice.due_date < overdue_cutoff),
                    1,
                ),
                else_=None,
            )
        )
        if settings_row.enable_deadline
        else func.count(case((StudentFeeInvoice.id.is_(None), 1), else_=None))
    )

    inv_stmt = (
        select(StudentFeeInvoice.id)
        .join(Student, StudentFeeInvoice.student_id == Student.id)
        .outerjoin(
            StudentEnrollment, StudentFeeInvoice.student_enrollment_id == StudentEnrollment.id
        )
        .outerjoin(ClassGroup, StudentEnrollment.class_group_id == ClassGroup.id)
        .where(
            StudentFeeInvoice.school_id == school_id,
            StudentFeeInvoice.deleted_at.is_(None),
            StudentFeeInvoice.status != "VOID",
        )
    )
    if academic_term_id is not None:
        inv_stmt = inv_stmt.where(StudentFeeInvoice.academic_term_id == academic_term_id)
    if class_group_id is not None:
        inv_stmt = inv_stmt.where(ClassGroup.id == class_group_id)
    if academic_level_id is not None:
        inv_stmt = inv_stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if department_id is not None:
        inv_stmt = inv_stmt.where(ClassGroup.department_id == department_id)
    if status_filter and status_filter != "ALL":
        if status_filter in {"OWING", "UNPAID_OR_PARTIAL"}:
            inv_stmt = inv_stmt.where(StudentFeeInvoice.balance_due > Decimal("0.00"))
        else:
            inv_stmt = inv_stmt.where(StudentFeeInvoice.status == status_filter)
    if search and search.strip():
        q = f"%{search.strip()}%"
        inv_stmt = inv_stmt.where(
            (Student.first_name.ilike(q))
            | (Student.last_name.ilike(q))
            | (Student.admission_number.ilike(q))
            | (StudentFeeInvoice.invoice_number.ilike(q))
        )
    if scope is not None and not scope.unscoped:
        inv_stmt = inv_stmt.where(
            build_scope_filter(
                scope,
                department_column=ClassGroup.department_id,
                academic_level_column=ClassGroup.academic_level_id,
                class_group_column=ClassGroup.id,
            )
        )

    filtered_inv_ids = inv_stmt.subquery()

    inv_agg = (
        await db.execute(
            select(
                func.coalesce(func.sum(StudentFeeInvoice.total_due), Decimal("0.00")),
                func.coalesce(func.sum(StudentFeeInvoice.amount_paid), Decimal("0.00")),
                func.coalesce(func.sum(StudentFeeInvoice.balance_due), Decimal("0.00")),
                func.count(case((StudentFeeInvoice.status == "PAID", 1), else_=None)),
                func.count(case((StudentFeeInvoice.status == "PARTIALLY_PAID", 1), else_=None)),
                func.count(case((StudentFeeInvoice.status == "ISSUED", 1), else_=None)),
                overdue_expr,
            ).where(StudentFeeInvoice.id.in_(select(filtered_inv_ids.c.id)))
        )
    ).one()

    total_expected = quantize_money(inv_agg[0])
    total_collected = quantize_money(inv_agg[1])
    total_outstanding = quantize_money(inv_agg[2])
    paid_cnt = int(inv_agg[3] or 0)
    partial_cnt = int(inv_agg[4] or 0)
    unpaid_cnt = int(inv_agg[5] or 0)
    overdue_cnt = int(inv_agg[6] or 0)

    rate = (
        quantize_money((total_collected / total_expected) * Decimal("100"))
        if total_expected > Decimal("0.00")
        else Decimal("0.00")
    )

    has_invoice_filters = any(
        [
            academic_term_id is not None,
            class_group_id is not None,
            academic_level_id is not None,
            department_id is not None,
            bool(status_filter and status_filter != "ALL"),
            bool(search and search.strip()),
            scope is not None and not scope.unscoped,
        ]
    )

    if has_invoice_filters:
        pay_agg = (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    FeePayment.channel == "ONLINE",
                                    PaymentAllocation.allocated_amount,
                                ),
                                else_=Decimal("0.00"),
                            )
                        ),
                        Decimal("0.00"),
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    FeePayment.channel != "ONLINE",
                                    PaymentAllocation.allocated_amount,
                                ),
                                else_=Decimal("0.00"),
                            )
                        ),
                        Decimal("0.00"),
                    ),
                )
                .join(FeePayment, PaymentAllocation.fee_payment_id == FeePayment.id)
                .where(
                    PaymentAllocation.school_id == school_id,
                    PaymentAllocation.status == "ACTIVE",
                    PaymentAllocation.invoice_id.in_(select(filtered_inv_ids.c.id)),
                    FeePayment.status == "SUCCEEDED",
                    FeePayment.deleted_at.is_(None),
                )
            )
        ).one()
    else:
        pay_agg = (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    FeePayment.channel == "ONLINE",
                                    FeePayment.tuition_allocated_amount,
                                ),
                                else_=Decimal("0.00"),
                            )
                        ),
                        Decimal("0.00"),
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    FeePayment.channel != "ONLINE",
                                    FeePayment.tuition_allocated_amount,
                                ),
                                else_=Decimal("0.00"),
                            )
                        ),
                        Decimal("0.00"),
                    ),
                ).where(
                    FeePayment.school_id == school_id,
                    FeePayment.status == "SUCCEEDED",
                    FeePayment.deleted_at.is_(None),
                )
            )
        ).one()

    online_total = quantize_money(pay_agg[0])
    manual_total = quantize_money(pay_agg[1])

    return FinanceSummaryResponse(
        total_expected=total_expected,
        total_collected=total_collected,
        total_outstanding=total_outstanding,
        collection_rate_pct=rate,
        paid_student_count=paid_cnt,
        partial_student_count=partial_cnt,
        unpaid_student_count=unpaid_cnt,
        overdue_student_count=overdue_cnt,
        manual_collected=manual_total,
        online_collected=online_total,
    )


async def export_debtors_csv(
    db: AsyncSession, school_id: UUID, academic_term_id: UUID | None = None
) -> bytes:
    invoices = await list_invoices(
        db, school_id, academic_term_id=academic_term_id, status_filter="OWING"
    )
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Admission No",
            "Student Name",
            "Class Arm",
            "Invoice No",
            "Billed (NGN)",
            "Paid (NGN)",
            "Balance (NGN)",
            "Due Date",
            "Status",
        ]
    )
    for inv in invoices:
        writer.writerow(
            [
                inv.admission_number or "",
                inv.student_name or "",
                inv.class_group_name or "",
                inv.invoice_number,
                f"{inv.total_due:.2f}",
                f"{inv.amount_paid:.2f}",
                f"{inv.balance_due:.2f}",
                inv.due_date.isoformat() if inv.due_date else "",
                "OVERDUE" if inv.is_overdue else inv.status,
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


async def export_payments_csv(db: AsyncSession, school_id: UUID) -> bytes:
    payments = await list_payments(db, school_id)
    buf = StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Receipt No",
            "Date",
            "Admission No",
            "Student Name",
            "Channel",
            "Reference",
            "Gross (NGN)",
            "Platform Fee (NGN)",
            "Net School (NGN)",
            "Status",
        ]
    )
    for p in payments:
        writer.writerow(
            [
                p["receipt_number"] or "",
                p["paid_at"].isoformat() if p["paid_at"] else "",
                p["admission_number"] or "",
                p["student_name"] or "",
                p["channel"],
                p["bank_reference"] or p["gateway_reference"] or "",
                f"{p['gross_amount']:.2f}",
                f"{p['platform_fee_amount']:.2f}",
                f"{p['net_school_amount']:.2f}",
                p["status"],
            ]
        )
    return buf.getvalue().encode("utf-8-sig")


# ---------------------------------------------------------------------------
# Online Checkout, Settlement & Public Parent /pay Flow
# ---------------------------------------------------------------------------


async def apply_overdue_penalties_for_school(
    db: AsyncSession, school_id: UUID, *, as_of: date | None = None
) -> int:
    """Idempotently apply configured late-fee penalties for a single school."""
    settings_row = await _get_or_create_finance_settings(db, school_id)
    if not settings_row.enable_deadline or not settings_row.enable_late_penalty:
        return 0
    if settings_row.penalty_value <= Decimal("0.00"):
        return 0

    today = as_of or _now_utc().date()
    invoices = (
        (
            await db.execute(
                select(StudentFeeInvoice)
                .options(
                    selectinload(StudentFeeInvoice.items),
                    selectinload(StudentFeeInvoice.adjustments),
                )
                .where(
                    StudentFeeInvoice.school_id == school_id,
                    StudentFeeInvoice.status.in_(("ISSUED", "PARTIALLY_PAID")),
                    StudentFeeInvoice.balance_due > Decimal("0.00"),
                    StudentFeeInvoice.suppress_late_penalties.is_(False),
                    StudentFeeInvoice.due_date.is_not(None),
                    StudentFeeInvoice.deleted_at.is_(None),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    applied_count = 0
    for inv in invoices:
        assert inv.due_date is not None
        cutoff = inv.due_date + timedelta(days=settings_row.default_grace_period_days)
        if today <= cutoff:
            continue

        if settings_row.penalty_frequency == "ONE_TIME":
            period_key = "once"
        elif settings_row.penalty_frequency == "DAILY":
            period_key = today.isoformat()
        else:
            iso = today.isocalendar()
            period_key = f"{iso.year}-W{iso.week:02d}"

        idem_key = f"penalty:{inv.id}:{period_key}"
        if any(a.idempotency_key == idem_key for a in inv.adjustments):
            continue

        base = (
            inv.balance_due
            if settings_row.penalty_applies_to == "REMAINING_BALANCE"
            else inv.subtotal_amount
        )
        if settings_row.penalty_type == "FLAT":
            raw_penalty = settings_row.penalty_value
        else:
            raw_penalty = quantize_money((base * settings_row.penalty_value) / Decimal("100"))

        if settings_row.penalty_cap_amount is not None:
            existing_penalties = sum(
                (
                    a.signed_amount
                    for a in inv.adjustments
                    if a.adjustment_type == "LATE_PENALTY" and not a.is_waived
                ),
                Decimal("0.00"),
            )
            headroom = max(
                Decimal("0.00"),
                quantize_money(settings_row.penalty_cap_amount - existing_penalties),
            )
            raw_penalty = min(raw_penalty, headroom)

        if raw_penalty <= Decimal("0.00"):
            continue

        adj = StudentFeeAdjustment(
            school_id=school_id,
            invoice_id=inv.id,
            adjustment_type="LATE_PENALTY",
            signed_amount=raw_penalty,
            reason=f"Late payment penalty ({period_key})",
            idempotency_key=idem_key,
        )
        db.add(adj)
        inv.adjustments.append(adj)
        _recalculate_invoice_totals(inv)
        db.add(
            StudentLedgerEntry(
                school_id=school_id,
                student_id=inv.student_id,
                academic_term_id=inv.academic_term_id,
                entry_type="LATE_PENALTY_APPLIED",
                reference_type="StudentFeeInvoice",
                reference_id=inv.id,
                debit_amount=raw_penalty,
                credit_amount=Decimal("0.00"),
                description=f"Late payment penalty ({period_key}) on {inv.invoice_number}",
                created_by_id=None,
            )
        )
        applied_count += 1

    await db.commit()
    return applied_count
