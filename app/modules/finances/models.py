"""SQLAlchemy 2.0 models for School Finances & Tuition Management."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.modules.common.models import Base, TenantMixin, TimestampMixin, generate_uuid7


class SchoolFinanceSettings(Base, TenantMixin, TimestampMixin):
    """Per-school defaults for payment deadlines, late penalties, partial payments, and sequences."""

    __tablename__ = "school_finance_settings"
    __table_args__ = (
        Index(
            "uq_school_finance_settings_school",
            "school_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("default_grace_period_days >= 0", name="ck_sfs_grace_non_neg"),
        CheckConstraint("penalty_value >= 0", name="ck_sfs_penalty_val_non_neg"),
        CheckConstraint(
            "penalty_type IN ('FLAT', 'PERCENTAGE')",
            name="ck_sfs_penalty_type",
        ),
        CheckConstraint(
            "penalty_frequency IN ('ONE_TIME', 'DAILY', 'WEEKLY')",
            name="ck_sfs_penalty_freq",
        ),
        CheckConstraint(
            "penalty_applies_to IN ('REMAINING_BALANCE', 'ORIGINAL_TOTAL')",
            name="ck_sfs_penalty_base",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    enable_deadline: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    default_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    default_grace_period_days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    enable_late_penalty: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    penalty_type: Mapped[str] = mapped_column(String(16), default="PERCENTAGE", nullable=False)
    penalty_value: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    penalty_frequency: Mapped[str] = mapped_column(String(16), default="ONE_TIME", nullable=False)
    penalty_cap_amount: Mapped[Decimal | None] = mapped_column(Numeric(12, 2), nullable=True)
    penalty_applies_to: Mapped[str] = mapped_column(
        String(24), default="REMAINING_BALANCE", nullable=False
    )

    allow_partial_payments: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    minimum_installment_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    next_invoice_seq: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    next_receipt_seq: Mapped[int] = mapped_column(Integer, default=1, nullable=False)


class SchoolSettlementAccount(Base, TenantMixin, TimestampMixin):
    """Per-school settlement bank account, provider subaccount, and platform fee config."""

    __tablename__ = "school_settlement_accounts"
    __table_args__ = (
        Index(
            "uq_school_settlement_provider_active",
            "school_id",
            "provider",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND is_active IS TRUE"),
        ),
        CheckConstraint(
            "platform_fee_type IN ('FLAT', 'PERCENTAGE')",
            name="ck_ssa_platform_fee_type",
        ),
        CheckConstraint(
            "fee_bearer IN ('SCHOOL', 'PARENT')",
            name="ck_ssa_fee_bearer",
        ),
        CheckConstraint("platform_fee_value >= 0", name="ck_ssa_platform_fee_non_neg"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    provider: Mapped[str] = mapped_column(String(32), default="MANUAL_DEFAULT", nullable=False)
    bank_name: Mapped[str] = mapped_column(String(120), nullable=False)
    bank_code: Mapped[str | None] = mapped_column(String(32), nullable=True)
    account_number: Mapped[str] = mapped_column(String(32), nullable=False)
    account_name: Mapped[str] = mapped_column(String(160), nullable=False)
    subaccount_code: Mapped[str | None] = mapped_column(String(128), nullable=True)
    platform_fee_type: Mapped[str] = mapped_column(String(16), default="PERCENTAGE", nullable=False)
    platform_fee_value: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    fee_bearer: Mapped[str] = mapped_column(String(16), default="PARENT", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    gateway_metadata: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class FeeCategory(Base, TenantMixin, TimestampMixin):
    __tablename__ = "fee_categories"
    __table_args__ = (
        Index(
            "uq_fee_categories_school_code",
            "school_id",
            "code",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    code: Mapped[str] = mapped_column(String(48), nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_order: Mapped[int] = mapped_column(SmallInteger, default=0, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    items: Mapped[list[FeeItem]] = relationship("FeeItem", back_populates="category")


class FeeItem(Base, TenantMixin, TimestampMixin):
    __tablename__ = "fee_items"
    __table_args__ = (
        Index(
            "uq_fee_items_school_code",
            "school_id",
            "code",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("default_amount >= 0", name="ck_fee_items_amount_non_neg"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    fee_category_id: Mapped[UUID] = mapped_column(
        ForeignKey("fee_categories.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    code: Mapped[str] = mapped_column(String(48), nullable=False)
    default_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    is_optional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_recurring: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    category: Mapped[FeeCategory] = relationship("FeeCategory", back_populates="items")
    schedules: Mapped[list[FeeSchedule]] = relationship("FeeSchedule", back_populates="fee_item")


class FeeSchedule(Base, TenantMixin, TimestampMixin):
    """Term-scoped fee rule targeting school-wide, category, level, department, or class arm."""

    __tablename__ = "fee_schedules"
    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_fee_schedules_amount_non_neg"),
        CheckConstraint(
            "target_scope IN ('SCHOOL_WIDE', 'LEVEL_CATEGORY', 'ACADEMIC_LEVEL', 'DEPARTMENT', 'CLASS_GROUP')",
            name="ck_fee_schedules_target_scope",
        ),
        Index(
            "idx_fee_schedules_term_item",
            "school_id",
            "academic_term_id",
            "fee_item_id",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    academic_term_id: Mapped[UUID] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    fee_item_id: Mapped[UUID] = mapped_column(
        ForeignKey("fee_items.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    target_scope: Mapped[str] = mapped_column(String(32), nullable=False)
    target_level_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    academic_level_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("academic_levels.id", ondelete="RESTRICT"), nullable=True
    )
    department_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("departments.id", ondelete="RESTRICT"), nullable=True
    )
    class_group_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("class_groups.id", ondelete="RESTRICT"), nullable=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    fee_item: Mapped[FeeItem] = relationship("FeeItem", back_populates="schedules")


class StudentFinanceAccount(Base, TenantMixin, TimestampMixin):
    __tablename__ = "student_finance_accounts"
    __table_args__ = (
        Index(
            "uq_student_finance_accounts_student",
            "school_id",
            "student_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint("credit_balance >= 0", name="ck_sfa_credit_non_neg"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    student_id: Mapped[UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    credit_balance: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )


class StudentFeeInvoice(Base, TenantMixin, TimestampMixin):
    __tablename__ = "student_fee_invoices"
    __table_args__ = (
        Index(
            "uq_student_fee_invoices_active_term",
            "school_id",
            "student_id",
            "academic_term_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL AND status != 'VOID'"),
        ),
        Index(
            "uq_student_fee_invoices_number",
            "school_id",
            "invoice_number",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        CheckConstraint(
            "status IN ('DRAFT', 'ISSUED', 'PARTIALLY_PAID', 'PAID', 'OVERPAID', 'VOID')",
            name="ck_sfi_status",
        ),
        CheckConstraint("subtotal_amount >= 0", name="ck_sfi_subtotal_non_neg"),
        CheckConstraint("total_due >= 0", name="ck_sfi_total_non_neg"),
        CheckConstraint("amount_paid >= 0", name="ck_sfi_paid_non_neg"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    student_id: Mapped[UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    student_enrollment_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("student_enrollments.id", ondelete="RESTRICT"), nullable=True, index=True
    )
    academic_term_id: Mapped[UUID] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_number: Mapped[str] = mapped_column(String(48), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="ISSUED", nullable=False)

    subtotal_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    adjustment_total: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    credit_applied: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    total_due: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    amount_paid: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    balance_due: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )

    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    suppress_late_penalties: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    void_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    items: Mapped[list[StudentFeeItem]] = relationship("StudentFeeItem", back_populates="invoice")
    adjustments: Mapped[list[StudentFeeAdjustment]] = relationship(
        "StudentFeeAdjustment", back_populates="invoice"
    )


class StudentFeeItem(Base, TenantMixin, TimestampMixin):
    __tablename__ = "student_fee_items"
    __table_args__ = (
        Index(
            "uq_student_fee_items_invoice_schedule",
            "school_id",
            "invoice_id",
            "fee_schedule_id",
            unique=True,
            postgresql_where=text(
                "fee_schedule_id IS NOT NULL AND deleted_at IS NULL AND status = 'ACTIVE'"
            ),
        ),
        CheckConstraint("quantity >= 1", name="ck_sfitem_qty_pos"),
        CheckConstraint("unit_amount >= 0", name="ck_sfitem_unit_non_neg"),
        CheckConstraint("amount >= 0", name="ck_sfitem_amount_non_neg"),
        CheckConstraint("paid_amount >= 0", name="ck_sfitem_paid_non_neg"),
        CheckConstraint(
            "source IN ('SCHEDULE', 'OPTIONAL_OPT_IN', 'MANUAL')", name="ck_sfitem_source"
        ),
        CheckConstraint("status IN ('ACTIVE', 'VOIDED')", name="ck_sfitem_status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    invoice_id: Mapped[UUID] = mapped_column(
        ForeignKey("student_fee_invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    fee_item_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("fee_items.id", ondelete="RESTRICT"), nullable=True
    )
    fee_schedule_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("fee_schedules.id", ondelete="SET NULL"), nullable=True
    )
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    quantity: Mapped[int] = mapped_column(SmallInteger, default=1, nullable=False)
    unit_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    paid_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), server_default="0.00", nullable=False
    )
    is_optional: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    source: Mapped[str] = mapped_column(String(24), default="SCHEDULE", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", nullable=False)

    invoice: Mapped[StudentFeeInvoice] = relationship("StudentFeeInvoice", back_populates="items")


class StudentFeeAdjustment(Base, TenantMixin, TimestampMixin):
    __tablename__ = "student_fee_adjustments"
    __table_args__ = (
        Index(
            "uq_student_fee_adjustments_idempotency",
            "school_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL AND deleted_at IS NULL"),
        ),
        CheckConstraint(
            "adjustment_type IN ('SCHOLARSHIP', 'DISCOUNT', 'WAIVER', 'SURCHARGE', 'LATE_PENALTY')",
            name="ck_sfa_type",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    invoice_id: Mapped[UUID] = mapped_column(
        ForeignKey("student_fee_invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    fee_item_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("fee_items.id", ondelete="SET NULL"), nullable=True
    )
    adjustment_type: Mapped[str] = mapped_column(String(24), nullable=False)
    signed_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    reason: Mapped[str] = mapped_column(String(500), nullable=False)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    approved_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    is_waived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    waived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    waived_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    waiver_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    invoice: Mapped[StudentFeeInvoice] = relationship(
        "StudentFeeInvoice", back_populates="adjustments"
    )


class FeePayment(Base, TenantMixin, TimestampMixin):
    __tablename__ = "fee_payments"
    __table_args__ = (
        Index(
            "uq_fee_payments_receipt",
            "school_id",
            "receipt_number",
            unique=True,
            postgresql_where=text("receipt_number IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_fee_payments_idempotency",
            "school_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "uq_fee_payments_gateway_ref",
            "gateway_reference",
            unique=True,
            postgresql_where=text("gateway_reference IS NOT NULL AND deleted_at IS NULL"),
        ),
        CheckConstraint("gross_amount > 0", name="ck_fp_gross_pos"),
        CheckConstraint("platform_fee_amount >= 0", name="ck_fp_fee_non_neg"),
        CheckConstraint("net_school_amount >= 0", name="ck_fp_net_non_neg"),
        CheckConstraint("tuition_allocated_amount >= 0", name="ck_fp_alloc_non_neg"),
        CheckConstraint(
            "channel IN ('CASH', 'BANK_TRANSFER', 'POS', 'CHEQUE', 'ONLINE')",
            name="ck_fp_channel",
        ),
        CheckConstraint(
            "status IN ('PENDING', 'SUCCEEDED', 'FAILED', 'REVERSED', 'DISPUTED', 'REFUNDED')",
            name="ck_fp_status",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    student_id: Mapped[UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    receipt_number: Mapped[str | None] = mapped_column(String(48), nullable=True)
    channel: Mapped[str] = mapped_column(String(24), nullable=False)
    gateway_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="PENDING", nullable=False)

    gross_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    platform_fee_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    net_school_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    tuition_allocated_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="NGN", nullable=False)

    gateway_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    bank_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    paid_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    recorded_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    raw_gateway_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    target_item_ids: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reversed_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reversal_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)

    allocations: Mapped[list[PaymentAllocation]] = relationship(
        "PaymentAllocation", back_populates="payment"
    )


class PaymentAllocation(Base, TenantMixin, TimestampMixin):
    __tablename__ = "payment_allocations"
    __table_args__ = (
        CheckConstraint("allocated_amount > 0", name="ck_pa_amount_pos"),
        CheckConstraint("status IN ('ACTIVE', 'REVERSED')", name="ck_pa_status"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    fee_payment_id: Mapped[UUID] = mapped_column(
        ForeignKey("fee_payments.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_id: Mapped[UUID] = mapped_column(
        ForeignKey("student_fee_invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    allocated_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE", nullable=False)

    payment: Mapped[FeePayment] = relationship("FeePayment", back_populates="allocations")


class StudentLedgerEntry(Base, TenantMixin, TimestampMixin):
    """Append-only immutable financial ledger per student."""

    __tablename__ = "student_ledger_entries"
    __table_args__ = (
        Index("idx_sle_student_created", "school_id", "student_id", "created_at"),
        CheckConstraint(
            "entry_type IN ('INVOICE_ISSUED', 'ITEM_ADDED', 'ADJUSTMENT_APPLIED', "
            "'LATE_PENALTY_APPLIED', 'PENALTY_WAIVED', 'PAYMENT_RECEIVED', "
            "'PAYMENT_REVERSED', 'CREDIT_ADDED', 'CREDIT_APPLIED')",
            name="ck_sle_entry_type",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    student_id: Mapped[UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    academic_term_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("academic_terms.id", ondelete="RESTRICT"), nullable=True
    )
    entry_type: Mapped[str] = mapped_column(String(32), nullable=False)
    reference_type: Mapped[str] = mapped_column(String(48), nullable=False)
    reference_id: Mapped[UUID] = mapped_column(nullable=False)
    debit_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    credit_amount: Mapped[Decimal] = mapped_column(
        Numeric(12, 2), default=Decimal("0.00"), nullable=False
    )
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    created_by_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class PaymentCheckoutToken(Base, TenantMixin, TimestampMixin):
    """Expiring hashed token allowing parents to open /pay without a login."""

    __tablename__ = "payment_checkout_tokens"
    __table_args__ = (Index("uq_pct_token_hash", "token_hash", unique=True),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=generate_uuid7)
    student_id: Mapped[UUID] = mapped_column(
        ForeignKey("students.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    access_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    is_revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
