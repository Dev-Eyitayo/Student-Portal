"""Pydantic v2 schemas for School Finances & Tuition Management."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class SchoolFinanceSettingsResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    enable_deadline: bool
    default_due_date: date | None
    default_grace_period_days: int
    enable_late_penalty: bool
    penalty_type: Literal["FLAT", "PERCENTAGE"]
    penalty_value: Decimal
    penalty_frequency: Literal["ONE_TIME", "DAILY", "WEEKLY"]
    penalty_cap_amount: Decimal | None
    penalty_applies_to: Literal["REMAINING_BALANCE", "ORIGINAL_TOTAL"]
    allow_partial_payments: bool
    minimum_installment_amount: Decimal


class SchoolFinanceSettingsUpdateRequest(BaseModel):
    enable_deadline: bool | None = None
    default_due_date: date | None = None
    default_grace_period_days: int | None = Field(None, ge=0, le=365)
    enable_late_penalty: bool | None = None
    penalty_type: Literal["FLAT", "PERCENTAGE"] | None = None
    penalty_value: Decimal | None = Field(None, ge=0)
    penalty_frequency: Literal["ONE_TIME", "DAILY", "WEEKLY"] | None = None
    penalty_cap_amount: Decimal | None = Field(None, ge=0)
    penalty_applies_to: Literal["REMAINING_BALANCE", "ORIGINAL_TOTAL"] | None = None
    allow_partial_payments: bool | None = None
    minimum_installment_amount: Decimal | None = Field(None, ge=0)


class SettlementAccountUpsertRequest(BaseModel):
    provider: str = Field("MANUAL_DEFAULT", min_length=2, max_length=32)
    bank_name: str = Field(..., min_length=2, max_length=120)
    bank_code: str | None = Field(None, max_length=32)
    account_number: str = Field(..., min_length=6, max_length=32)
    account_name: str = Field(..., min_length=2, max_length=160)
    subaccount_code: str | None = Field(None, max_length=128)
    platform_fee_type: Literal["FLAT", "PERCENTAGE"] = "PERCENTAGE"
    platform_fee_value: Decimal = Field(Decimal("0.00"), ge=0)
    fee_bearer: Literal["SCHOOL", "PARENT"] = "PARENT"


class SettlementAccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    provider: str
    bank_name: str
    bank_code: str | None
    account_number: str
    account_name: str
    subaccount_code: str | None
    platform_fee_type: str
    platform_fee_value: Decimal
    fee_bearer: str
    is_active: bool


class FeeCategoryCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    code: str | None = Field(None, min_length=2, max_length=48)
    description: str | None = Field(None, max_length=255)
    display_order: int = 0


class FeeCategoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    name: str
    code: str
    description: str | None
    display_order: int
    is_active: bool


class FeeItemCreateRequest(BaseModel):
    fee_category_id: UUID
    name: str = Field(..., min_length=2, max_length=120)
    code: str | None = Field(None, min_length=2, max_length=48)
    default_amount: Decimal = Field(Decimal("0.00"), ge=0)
    is_optional: bool = False
    is_recurring: bool = True


class FeeItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    fee_category_id: UUID
    category_name: str | None = None
    name: str
    code: str
    default_amount: Decimal
    is_optional: bool
    is_recurring: bool
    is_active: bool


class FeeScheduleCreateRequest(BaseModel):
    academic_term_id: UUID
    fee_item_id: UUID
    target_scope: Literal[
        "SCHOOL_WIDE", "LEVEL_CATEGORY", "ACADEMIC_LEVEL", "DEPARTMENT", "CLASS_GROUP"
    ]
    target_level_category: Literal["PRIMARY", "JUNIOR_SECONDARY", "SENIOR_SECONDARY"] | None = None
    academic_level_id: UUID | None = None
    department_id: UUID | None = None
    class_group_id: UUID | None = None
    amount: Decimal = Field(..., ge=0)
    due_date: date | None = None


class FeeScheduleUpdateRequest(BaseModel):
    amount: Decimal | None = Field(None, ge=0)
    due_date: date | None = None
    is_active: bool | None = None


class FeeScheduleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    academic_term_id: UUID
    fee_item_id: UUID
    fee_item_name: str | None = None
    fee_category_name: str | None = None
    is_optional: bool = False
    target_scope: str
    target_level_category: str | None
    academic_level_id: UUID | None
    academic_level_name: str | None = None
    department_id: UUID | None
    department_name: str | None = None
    class_group_id: UUID | None
    class_group_name: str | None = None
    amount: Decimal
    due_date: date | None
    is_active: bool


class FeeScheduleCloneRequest(BaseModel):
    source_term_id: UUID
    target_term_id: UUID
    overwrite_existing: bool = False


class FeeScheduleApplyRequest(BaseModel):
    student_ids: list[UUID] | None = None


class FeeScheduleImpactResponse(BaseModel):
    fee_schedule_id: UUID
    affected_student_count: int
    existing_invoice_count: int
    unbilled_student_count: int
    reopen_paid_count: int


class AnytimeFeeCreateRequest(BaseModel):
    academic_term_id: UUID
    fee_category_id: UUID | None = None
    name: str = Field(..., min_length=2, max_length=120)
    amount: Decimal = Field(..., ge=0)
    is_optional: bool = False
    is_recurring: bool = False
    target_scope: Literal[
        "SCHOOL_WIDE", "LEVEL_CATEGORY", "ACADEMIC_LEVEL", "DEPARTMENT", "CLASS_GROUP"
    ]
    target_level_category: Literal["PRIMARY", "JUNIOR_SECONDARY", "SENIOR_SECONDARY"] | None = None
    academic_level_id: UUID | None = None
    department_id: UUID | None = None
    class_group_id: UUID | None = None
    due_date: date | None = None
    apply_immediately: bool = False
    student_ids: list[UUID] | None = None


class BulkGenerateInvoicesRequest(BaseModel):
    academic_term_id: UUID
    academic_level_id: UUID | None = None
    class_group_id: UUID | None = None


class InvoiceItemCreateRequest(BaseModel):
    fee_item_id: UUID | None = None
    description: str = Field(..., min_length=2, max_length=255)
    quantity: int = Field(1, ge=1, le=100)
    unit_amount: Decimal = Field(..., ge=0)


class InvoiceAdjustmentCreateRequest(BaseModel):
    adjustment_type: Literal["SCHOLARSHIP", "DISCOUNT", "WAIVER", "SURCHARGE"]
    amount: Decimal = Field(..., gt=0)
    reason: str = Field(..., min_length=3, max_length=500)
    fee_item_id: UUID | None = None


class WaivePenaltyRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)
    suppress_future_penalties: bool = False


class StudentFeeItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    fee_item_id: UUID | None
    fee_schedule_id: UUID | None
    description: str
    quantity: int
    unit_amount: Decimal
    amount: Decimal
    paid_amount: Decimal = Decimal("0.00")
    is_optional: bool
    source: str
    status: str


class StudentFeeAdjustmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    adjustment_type: str
    signed_amount: Decimal
    reason: str
    is_waived: bool
    waiver_reason: str | None
    created_at: datetime


class StudentFeeInvoiceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    student_id: UUID
    student_name: str | None = None
    admission_number: str | None = None
    class_group_name: str | None = None
    academic_term_id: UUID
    term_name: str | None = None
    invoice_number: str
    status: str
    subtotal_amount: Decimal
    adjustment_total: Decimal
    credit_applied: Decimal
    total_due: Decimal
    amount_paid: Decimal
    balance_due: Decimal
    due_date: date | None
    suppress_late_penalties: bool
    is_overdue: bool = False
    items: list[StudentFeeItemResponse] = Field(default_factory=list)
    adjustments: list[StudentFeeAdjustmentResponse] = Field(default_factory=list)


class ManualPaymentCreateRequest(BaseModel):
    student_id: UUID
    amount: Decimal = Field(..., gt=0)
    channel: Literal["CASH", "BANK_TRANSFER", "POS", "CHEQUE"]
    bank_reference: str | None = Field(None, max_length=128)
    paid_at: datetime | None = None
    target_invoice_id: UUID | None = None
    notes: str | None = Field(None, max_length=500)
    idempotency_key: str | None = Field(None, max_length=128)


class VoidPaymentRequest(BaseModel):
    reason: str = Field(..., min_length=3, max_length=500)


class FeePaymentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    school_id: UUID
    student_id: UUID
    student_name: str | None = None
    admission_number: str | None = None
    class_group_name: str | None = None
    receipt_number: str | None
    channel: str
    gateway_provider: str | None
    status: str
    gross_amount: Decimal
    platform_fee_amount: Decimal
    net_school_amount: Decimal
    tuition_allocated_amount: Decimal
    currency: str
    gateway_reference: str | None
    bank_reference: str | None
    notes: str | None
    paid_at: datetime
    recorded_by_name: str | None = None
    reversed_at: datetime | None
    reversal_reason: str | None


class ReceiptAllocationLine(BaseModel):
    invoice_number: str
    term_name: str
    allocated_amount: Decimal
    remaining_balance: Decimal


class PaymentReceiptResponse(BaseModel):
    payment_id: UUID
    receipt_number: str
    school_name: str
    school_logo_url: str | None = None
    school_address: str | None = None
    student_name: str
    admission_number: str
    class_group_name: str | None = None
    channel: str
    gateway_provider: str | None = None
    reference: str | None = None
    gross_amount: Decimal
    platform_fee_amount: Decimal
    tuition_allocated_amount: Decimal
    currency: str
    paid_at: datetime
    recorded_by_name: str | None = None
    allocations: list[ReceiptAllocationLine] = Field(default_factory=list)
    total_outstanding_balance: Decimal
    credit_balance: Decimal
    verification_digest: str


class StudentLedgerEntryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    entry_type: str
    reference_type: str
    reference_id: UUID
    debit_amount: Decimal
    credit_amount: Decimal
    description: str
    created_at: datetime


class StudentFinanceLedgerResponse(BaseModel):
    student_id: UUID
    student_name: str
    admission_number: str
    class_group_name: str | None = None
    credit_balance: Decimal
    total_billed: Decimal
    total_paid: Decimal
    total_outstanding: Decimal
    invoices: list[StudentFeeInvoiceResponse]
    payments: list[FeePaymentResponse]
    ledger_entries: list[StudentLedgerEntryResponse]


class FinanceSummaryResponse(BaseModel):
    total_expected: Decimal
    total_collected: Decimal
    total_outstanding: Decimal
    collection_rate_pct: Decimal
    paid_student_count: int
    partial_student_count: int
    unpaid_student_count: int
    overdue_student_count: int
    manual_collected: Decimal
    online_collected: Decimal


class OnlineCheckoutInitializeRequest(BaseModel):
    student_id: UUID
    amount: Decimal = Field(..., gt=0)
    provider: str = Field("SANDBOX", min_length=2, max_length=32)
    callback_url: str | None = None
    payer_email: str | None = None
    target_invoice_id: UUID | None = None
    selected_item_ids: list[UUID] | None = None


class OnlineCheckoutInitializeResponse(BaseModel):
    payment_id: UUID
    gateway_reference: str
    provider: str
    authorization_url: str
    gross_amount: Decimal
    platform_fee_amount: Decimal
    tuition_amount: Decimal
    fee_bearer: str


class PublicBillLookupRequest(BaseModel):
    school_code: str | None = None
    school_slug: str | None = None
    admission_number: str | None = None
    date_of_birth: date | None = None
    token: str | None = None


class PublicBillResponse(BaseModel):
    school_name: str
    school_logo_url: str | None = None
    student_id: UUID
    student_name: str
    admission_number: str
    class_group_name: str | None = None
    allow_partial_payments: bool
    minimum_installment_amount: Decimal
    fee_bearer: str
    platform_fee_type: str
    platform_fee_value: Decimal
    current_term_balance: Decimal
    prior_arrears_balance: Decimal
    total_outstanding: Decimal
    credit_balance: Decimal
    available_gateways: list[str]
    open_invoices: list[StudentFeeInvoiceResponse]
    recent_payments: list[FeePaymentResponse]
    checkout_token: str | None = None


class PublicCheckoutInitializeRequest(BaseModel):
    token: str
    amount: Decimal = Field(..., gt=0)
    provider: str = Field("SANDBOX", min_length=2, max_length=32)
    callback_url: str | None = None
    school_slug: str | None = None
    selected_item_ids: list[UUID] | None = None


class CheckoutTokenCreateResponse(BaseModel):
    token: str
    pay_path: str
    expires_at: datetime


class GenericAppliedResponse(BaseModel):
    applied: bool = True
    details: dict[str, Any] = Field(default_factory=dict)
