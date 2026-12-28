"""Shared internal helpers for School Finances services."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.finances.gateways import (
    quantize_money,
)
from app.modules.finances.models import (
    FeeCategory,
    SchoolFinanceSettings,
    StudentFeeInvoice,
    StudentFinanceAccount,
    StudentLedgerEntry,
)

_SCOPE_PRECEDENCE = {
    "CLASS_GROUP": 5,
    "DEPARTMENT": 4,
    "ACADEMIC_LEVEL": 3,
    "LEVEL_CATEGORY": 2,
    "SCHOOL_WIDE": 1,
}

_DEFAULT_CATEGORIES = [
    ("TUITION", "Tuition & School Fees", "Core term tuition fees", 1),
    ("LEVIES", "Development & PTA Levies", "PTA, infrastructure, and general levies", 2),
    ("ACADEMICS", "Exams, Lab & Books", "Laboratory, textbooks, and exam fees", 3),
    ("OPTIONAL", "Bus, Boarding & Activities", "Optional transport, boarding, and excursions", 4),
]


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _slug_code(name: str, fallback: str = "ITEM") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
    return (cleaned or fallback)[:40]


async def _get_or_create_finance_settings(
    db: AsyncSession, school_id: UUID
) -> SchoolFinanceSettings:
    settings_row = await db.scalar(
        select(SchoolFinanceSettings).where(
            SchoolFinanceSettings.school_id == school_id,
            SchoolFinanceSettings.deleted_at.is_(None),
        )
    )
    if settings_row is None:
        settings_row = SchoolFinanceSettings(school_id=school_id)
        db.add(settings_row)
        await db.flush()
    return settings_row


async def _next_sequence(db: AsyncSession, school_id: UUID, kind: str) -> int:
    await _get_or_create_finance_settings(db, school_id)
    col = (
        SchoolFinanceSettings.next_invoice_seq
        if kind == "invoice"
        else SchoolFinanceSettings.next_receipt_seq
    )
    stmt = (
        update(SchoolFinanceSettings)
        .where(
            SchoolFinanceSettings.school_id == school_id,
            SchoolFinanceSettings.deleted_at.is_(None),
        )
        .values({col.key: col + 1})
        .returning(col)
    )
    seq = (await db.execute(stmt)).scalar_one()
    return int(seq) - 1


async def _get_or_create_student_account_locked(
    db: AsyncSession, school_id: UUID, student_id: UUID
) -> StudentFinanceAccount:
    stmt = (
        select(StudentFinanceAccount)
        .where(
            StudentFinanceAccount.school_id == school_id,
            StudentFinanceAccount.student_id == student_id,
            StudentFinanceAccount.deleted_at.is_(None),
        )
        .with_for_update()
    )
    acct = (await db.execute(stmt)).scalar_one_or_none()
    if acct is None:
        acct = StudentFinanceAccount(
            school_id=school_id, student_id=student_id, credit_balance=Decimal("0.00")
        )
        db.add(acct)
        await db.flush()
    return acct


async def _ensure_default_categories(db: AsyncSession, school_id: UUID) -> list[FeeCategory]:
    existing = (
        (
            await db.execute(
                select(FeeCategory)
                .where(FeeCategory.school_id == school_id, FeeCategory.deleted_at.is_(None))
                .order_by(FeeCategory.display_order, FeeCategory.name)
            )
        )
        .scalars()
        .all()
    )
    if existing:
        return list(existing)

    created: list[FeeCategory] = []
    for code, name, desc, order in _DEFAULT_CATEGORIES:
        cat = FeeCategory(
            school_id=school_id,
            code=code,
            name=name,
            description=desc,
            display_order=order,
            is_active=True,
        )
        db.add(cat)
        created.append(cat)
    await db.flush()
    return created


# ---------------------------------------------------------------------------
# Settings & Settlement Accounts
# ---------------------------------------------------------------------------



def _recalculate_invoice_totals(invoice: StudentFeeInvoice) -> None:
    active_items = [i for i in invoice.items if i.status == "ACTIVE" and i.deleted_at is None]
    subtotal = quantize_money(sum((i.amount for i in active_items), Decimal("0.00")))

    active_adjs = [a for a in invoice.adjustments if not a.is_waived and a.deleted_at is None]
    adj_total = quantize_money(sum((a.signed_amount for a in active_adjs), Decimal("0.00")))

    total_due = max(
        Decimal("0.00"),
        quantize_money(subtotal + adj_total - invoice.credit_applied),
    )
    balance_due = max(Decimal("0.00"), quantize_money(total_due - invoice.amount_paid))

    invoice.subtotal_amount = subtotal
    invoice.adjustment_total = adj_total
    invoice.total_due = total_due
    invoice.balance_due = balance_due

    if invoice.status == "VOID":
        return
    if total_due == Decimal("0.00") or balance_due == Decimal("0.00"):
        invoice.status = "PAID"
    elif invoice.amount_paid > Decimal("0.00"):
        invoice.status = "PARTIALLY_PAID"
    else:
        invoice.status = "ISSUED"


async def _apply_available_credit_to_invoice(
    db: AsyncSession,
    school_id: UUID,
    acct: StudentFinanceAccount,
    invoice: StudentFeeInvoice,
    actor_id: UUID | None,
) -> Decimal:
    if acct.credit_balance <= Decimal("0.00") or invoice.balance_due <= Decimal("0.00"):
        return Decimal("0.00")
    to_apply = min(acct.credit_balance, invoice.balance_due)
    if to_apply <= Decimal("0.00"):
        return Decimal("0.00")
    acct.credit_balance = quantize_money(acct.credit_balance - to_apply)
    invoice.credit_applied = quantize_money(invoice.credit_applied + to_apply)
    _recalculate_invoice_totals(invoice)
    db.add(
        StudentLedgerEntry(
            school_id=school_id,
            student_id=invoice.student_id,
            academic_term_id=invoice.academic_term_id,
            entry_type="CREDIT_APPLIED",
            reference_type="StudentFeeInvoice",
            reference_id=invoice.id,
            debit_amount=Decimal("0.00"),
            credit_amount=to_apply,
            description=f"Applied student credit balance to {invoice.invoice_number}",
            created_by_id=actor_id,
        )
    )
    return to_apply


