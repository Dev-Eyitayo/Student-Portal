"""FastAPI router for School Finances & Tuition Management."""

from __future__ import annotations

from datetime import date
from io import BytesIO
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.core.exceptions import InsufficientPermissionException
from app.core.permissions import (
    PermissionScope,
    get_permission_scope,
    require_permission,
    require_scoped_permission,
)
from app.modules.academic_structure.models import ClassGroup
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import Page, SuccessResponse
from app.modules.finances import services
from app.modules.finances.schemas import (
    AnytimeFeeCreateRequest,
    BulkGenerateInvoicesRequest,
    CheckoutTokenCreateResponse,
    FeeCategoryCreateRequest,
    FeeCategoryResponse,
    FeeItemCreateRequest,
    FeeItemResponse,
    FeePaymentResponse,
    FeeScheduleApplyRequest,
    FeeScheduleCloneRequest,
    FeeScheduleCreateRequest,
    FeeScheduleImpactResponse,
    FeeScheduleResponse,
    FeeScheduleUpdateRequest,
    FinanceSummaryResponse,
    GenericAppliedResponse,
    InvoiceAdjustmentCreateRequest,
    InvoiceItemCreateRequest,
    ManualPaymentCreateRequest,
    OnlineCheckoutInitializeRequest,
    OnlineCheckoutInitializeResponse,
    PaymentReceiptResponse,
    SchoolFinanceSettingsResponse,
    SchoolFinanceSettingsUpdateRequest,
    SettlementAccountResponse,
    SettlementAccountUpsertRequest,
    StudentFeeInvoiceResponse,
    StudentFinanceLedgerResponse,
    VoidPaymentRequest,
    WaivePenaltyRequest,
)
from app.modules.identity.models import User
from app.modules.students.models import StudentEnrollment

router = APIRouter()


def _audit(user: User, request: Request) -> AuditContext:
    return AuditContext(
        actor_id=user.id,
        school_id=require_school_id(user),
        actor_ip=request.client.host if request.client else "unknown",
    )


async def _require_finances_scope(
    db: AsyncSession, current_user: User, *codes: str
) -> PermissionScope:
    for code in codes:
        scope = await get_permission_scope(db, current_user, code)
        if scope.has_any_access:
            return scope
    raise InsufficientPermissionException(permission_code=codes[0])


async def _require_student_finances_scope(
    db: AsyncSession, current_user: User, permission_code: str, student_id: UUID
) -> None:
    cg = (
        await db.execute(
            select(ClassGroup)
            .join(StudentEnrollment, StudentEnrollment.class_group_id == ClassGroup.id)
            .where(
                StudentEnrollment.student_id == student_id,
                StudentEnrollment.school_id == require_school_id(current_user),
                StudentEnrollment.deleted_at.is_(None),
            )
            .order_by(StudentEnrollment.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    await require_scoped_permission(
        db,
        current_user,
        permission_code,
        department_id=cg.department_id if cg else None,
        academic_level_id=cg.academic_level_id if cg else None,
        class_group_id=cg.id if cg else None,
    )


# ---------------------------------------------------------------------------
# Settings & Settlement Accounts
# ---------------------------------------------------------------------------


@router.get(
    "/settings",
    response_model=SuccessResponse[SchoolFinanceSettingsResponse],
)
async def get_settings(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_finances_scope(
        db, current_user, "finances:read", "finances:collect", "finances:manage"
    )
    data = await services.get_finance_settings(db, require_school_id(current_user))
    return SuccessResponse[SchoolFinanceSettingsResponse](data=data)


@router.patch(
    "/settings",
    response_model=SuccessResponse[SchoolFinanceSettingsResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def update_settings(
    req: SchoolFinanceSettingsUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.update_finance_settings(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[SchoolFinanceSettingsResponse](data=data)


@router.get(
    "/settlement-accounts",
    response_model=SuccessResponse[list[SettlementAccountResponse]],
)
async def list_settlement_accounts(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_finances_scope(
        db, current_user, "finances:read", "finances:collect", "finances:manage"
    )
    data = await services.list_settlement_accounts(db, require_school_id(current_user))
    return SuccessResponse[list[SettlementAccountResponse]](data=data)


@router.put(
    "/settlement-accounts",
    response_model=SuccessResponse[SettlementAccountResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def upsert_settlement_account(
    req: SettlementAccountUpsertRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.upsert_settlement_account(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[SettlementAccountResponse](data=data)


# ---------------------------------------------------------------------------
# Fee Catalog & Schedules
# ---------------------------------------------------------------------------


@router.get(
    "/fee-categories",
    response_model=SuccessResponse[list[FeeCategoryResponse]],
)
async def list_fee_categories(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_finances_scope(
        db, current_user, "finances:read", "finances:collect", "finances:manage"
    )
    data = await services.list_fee_categories(db, require_school_id(current_user))
    return SuccessResponse[list[FeeCategoryResponse]](data=data)


@router.post(
    "/fee-categories",
    response_model=SuccessResponse[FeeCategoryResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def create_fee_category(
    req: FeeCategoryCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.create_fee_category(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[FeeCategoryResponse](data=data)


@router.get(
    "/fee-items",
    response_model=SuccessResponse[list[FeeItemResponse]],
)
async def list_fee_items(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_finances_scope(
        db, current_user, "finances:read", "finances:collect", "finances:manage"
    )
    data = await services.list_fee_items(db, require_school_id(current_user))
    return SuccessResponse[list[FeeItemResponse]](data=data)


@router.post(
    "/fee-items",
    response_model=SuccessResponse[FeeItemResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def create_fee_item(
    req: FeeItemCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.create_fee_item(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[FeeItemResponse](data=data)


@router.post(
    "/fee-items/anytime",
    response_model=SuccessResponse[GenericAppliedResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def create_anytime_fee(
    req: AnytimeFeeCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    details = await services.create_anytime_fee(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[GenericAppliedResponse](
        data=GenericAppliedResponse(applied=True, details=details)
    )


@router.get(
    "/fee-schedules",
    response_model=SuccessResponse[list[FeeScheduleResponse]],
)
async def list_fee_schedules(
    academic_term_id: UUID = Query(...),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_finances_scope(
        db, current_user, "finances:read", "finances:collect", "finances:manage"
    )
    data = await services.list_fee_schedules(db, require_school_id(current_user), academic_term_id)
    return SuccessResponse[list[FeeScheduleResponse]](data=data)


@router.post(
    "/fee-schedules",
    response_model=SuccessResponse[FeeScheduleResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def create_fee_schedule(
    req: FeeScheduleCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    sched = await services.create_fee_schedule(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[FeeScheduleResponse](data=FeeScheduleResponse.model_validate(sched))


@router.patch(
    "/fee-schedules/{fee_schedule_id}",
    response_model=SuccessResponse[FeeScheduleResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def update_fee_schedule(
    fee_schedule_id: UUID,
    req: FeeScheduleUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    sched = await services.update_fee_schedule(
        db, require_school_id(current_user), fee_schedule_id, req, _audit(current_user, request)
    )
    return SuccessResponse[FeeScheduleResponse](data=FeeScheduleResponse.model_validate(sched))


@router.delete(
    "/fee-schedules/{fee_schedule_id}",
    response_model=SuccessResponse[GenericAppliedResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def delete_fee_schedule(
    fee_schedule_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_fee_schedule(
        db, require_school_id(current_user), fee_schedule_id, _audit(current_user, request)
    )
    return SuccessResponse[GenericAppliedResponse](data=GenericAppliedResponse(applied=True))


@router.post(
    "/fee-schedules/clone",
    response_model=SuccessResponse[GenericAppliedResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def clone_fee_schedules(
    req: FeeScheduleCloneRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    res = await services.clone_fee_schedules(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[GenericAppliedResponse](
        data=GenericAppliedResponse(applied=True, details=res)
    )


@router.get(
    "/fee-schedules/{fee_schedule_id}/impact",
    response_model=SuccessResponse[FeeScheduleImpactResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def preview_fee_schedule_impact(
    fee_schedule_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.preview_fee_schedule_impact(
        db, require_school_id(current_user), fee_schedule_id
    )
    return SuccessResponse[FeeScheduleImpactResponse](data=data)


@router.post(
    "/fee-schedules/{fee_schedule_id}/apply",
    response_model=SuccessResponse[GenericAppliedResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def apply_fee_schedule(
    fee_schedule_id: UUID,
    req: FeeScheduleApplyRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    res = await services.apply_fee_schedule_to_students(
        db,
        require_school_id(current_user),
        fee_schedule_id,
        req.student_ids,
        _audit(current_user, request),
    )
    return SuccessResponse[GenericAppliedResponse](
        data=GenericAppliedResponse(applied=True, details=res)
    )


# ---------------------------------------------------------------------------
# Invoices, Adjustments & Waivers
# ---------------------------------------------------------------------------


@router.get(
    "/invoices",
    response_model=SuccessResponse[Page[StudentFeeInvoiceResponse]],
)
async def list_invoices(
    academic_term_id: UUID | None = Query(None),
    class_group_id: UUID | None = Query(None),
    academic_level_id: UUID | None = Query(None),
    department_id: UUID | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    search: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    items, meta = await services.list_invoices_paginated(
        db,
        require_school_id(current_user),
        academic_term_id=academic_term_id,
        class_group_id=class_group_id,
        academic_level_id=academic_level_id,
        department_id=department_id,
        status_filter=status_filter,
        search=search,
        scope=scope,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[Page[StudentFeeInvoiceResponse]](
        data=Page[StudentFeeInvoiceResponse](items=items, meta=meta)
    )


@router.post(
    "/invoices/bulk-generate",
    response_model=SuccessResponse[GenericAppliedResponse],
    dependencies=[Depends(require_permission("finances:collect"))],
)
async def bulk_generate_invoices(
    req: BulkGenerateInvoicesRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    res = await services.bulk_generate_term_invoices(
        db,
        require_school_id(current_user),
        req.academic_term_id,
        _audit(current_user, request),
        academic_level_id=req.academic_level_id,
        class_group_id=req.class_group_id,
    )
    return SuccessResponse[GenericAppliedResponse](
        data=GenericAppliedResponse(applied=True, details=res)
    )


@router.post(
    "/invoices/{invoice_id}/items",
    response_model=SuccessResponse[StudentFeeInvoiceResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def add_invoice_item(
    invoice_id: UUID,
    req: InvoiceItemCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.add_invoice_item(
        db, require_school_id(current_user), invoice_id, req, _audit(current_user, request)
    )
    return SuccessResponse[StudentFeeInvoiceResponse](data=data)


@router.post(
    "/invoices/{invoice_id}/adjustments",
    response_model=SuccessResponse[StudentFeeInvoiceResponse],
    dependencies=[Depends(require_permission("finances:manage"))],
)
async def add_invoice_adjustment(
    invoice_id: UUID,
    req: InvoiceAdjustmentCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.add_invoice_adjustment(
        db, require_school_id(current_user), invoice_id, req, _audit(current_user, request)
    )
    return SuccessResponse[StudentFeeInvoiceResponse](data=data)


@router.post(
    "/adjustments/{adjustment_id}/waive",
    response_model=SuccessResponse[StudentFeeInvoiceResponse],
    dependencies=[Depends(require_permission("finances:void"))],
)
async def waive_penalty(
    adjustment_id: UUID,
    req: WaivePenaltyRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.waive_penalty_adjustment(
        db,
        require_school_id(current_user),
        adjustment_id,
        req.reason,
        req.suppress_future_penalties,
        _audit(current_user, request),
    )
    return SuccessResponse[StudentFeeInvoiceResponse](data=data)


# ---------------------------------------------------------------------------
# Payments, Transaction History, Receipts, Student Ledger & Exports
# ---------------------------------------------------------------------------


@router.get(
    "/payments",
    response_model=SuccessResponse[Page[FeePaymentResponse]],
)
async def list_payments(
    channel: str | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    student_id: UUID | None = Query(None),
    search: str | None = Query(None),
    date_from: date | None = Query(None),
    date_to: date | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    items, meta = await services.list_payments_paginated(
        db,
        require_school_id(current_user),
        channel=channel,
        status_filter=status_filter,
        student_id=student_id,
        search=search,
        date_from=date_from,
        date_to=date_to,
        scope=scope,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[Page[FeePaymentResponse]](
        data=Page[FeePaymentResponse](items=items, meta=meta)
    )


@router.post(
    "/payments",
    response_model=SuccessResponse[FeePaymentResponse],
    status_code=status.HTTP_201_CREATED,
)
async def record_manual_payment(
    req: ManualPaymentCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_student_finances_scope(db, current_user, "finances:collect", req.student_id)
    payment = await services.record_manual_payment(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[FeePaymentResponse](data=FeePaymentResponse.model_validate(payment))


@router.post(
    "/payments/{payment_id}/void",
    response_model=SuccessResponse[FeePaymentResponse],
    dependencies=[Depends(require_permission("finances:void"))],
)
async def void_payment(
    payment_id: UUID,
    req: VoidPaymentRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    payment = await services.void_payment(
        db, require_school_id(current_user), payment_id, req.reason, _audit(current_user, request)
    )
    return SuccessResponse[FeePaymentResponse](data=FeePaymentResponse.model_validate(payment))


@router.get(
    "/payments/{payment_id}/receipt",
    response_model=SuccessResponse[PaymentReceiptResponse],
)
async def get_payment_receipt(
    payment_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    data = await services.get_payment_receipt(db, require_school_id(current_user), payment_id)
    if not scope.unscoped:
        await _require_student_finances_scope(db, current_user, "finances:read", data.student_id)
    return SuccessResponse[PaymentReceiptResponse](data=data)


@router.get("/payments/{payment_id}/receipt/pdf")
async def download_payment_receipt_pdf(
    payment_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    data = await services.get_payment_receipt(db, require_school_id(current_user), payment_id)
    if not scope.unscoped:
        await _require_student_finances_scope(db, current_user, "finances:read", data.student_id)
    pdf_bytes = await services.build_payment_receipt_pdf(data)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="receipt-{data.receipt_number}.pdf"'
        },
    )


@router.get("/invoices/{invoice_id}/statement/pdf")
async def download_term_statement_pdf(
    invoice_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    school_id = require_school_id(current_user)
    from sqlalchemy.orm import selectinload

    from app.modules.academic_structure.models import AcademicSession, AcademicTerm
    from app.modules.finances.models import FeePayment, PaymentAllocation, StudentFeeInvoice
    from app.modules.identity.models import School
    from app.modules.students.models import Student

    inv = (
        await db.execute(
            select(StudentFeeInvoice)
            .options(selectinload(StudentFeeInvoice.items))
            .where(
                StudentFeeInvoice.id == invoice_id,
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if inv is None:
        from app.core.exceptions import ResourceNotFoundException

        raise ResourceNotFoundException("Student invoice", str(invoice_id))
    if not scope.unscoped:
        await _require_student_finances_scope(db, current_user, "finances:read", inv.student_id)

    school = await db.scalar(select(School).where(School.id == school_id))
    student = await db.scalar(select(Student).where(Student.id == inv.student_id))
    term = await db.scalar(select(AcademicTerm).where(AcademicTerm.id == inv.academic_term_id))

    alloc_rows = (
        await db.execute(
            select(FeePayment, PaymentAllocation.allocated_amount)
            .join(PaymentAllocation, PaymentAllocation.fee_payment_id == FeePayment.id)
            .where(
                PaymentAllocation.invoice_id == inv.id,
                PaymentAllocation.status == "ACTIVE",
                FeePayment.status == "SUCCEEDED",
                FeePayment.deleted_at.is_(None),
            )
            .order_by(FeePayment.paid_at.asc())
        )
    ).all()

    prior_rows = (
        await db.execute(
            select(StudentFeeInvoice, AcademicTerm, AcademicSession)
            .join(AcademicTerm, StudentFeeInvoice.academic_term_id == AcademicTerm.id)
            .join(AcademicSession, AcademicTerm.academic_session_id == AcademicSession.id)
            .where(
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.student_id == inv.student_id,
                StudentFeeInvoice.id != inv.id,
                StudentFeeInvoice.created_at < inv.created_at,
                StudentFeeInvoice.balance_due > 0,
                StudentFeeInvoice.status != "VOID",
                StudentFeeInvoice.deleted_at.is_(None),
            )
            .order_by(StudentFeeInvoice.created_at.asc())
        )
    ).all()

    from zoneinfo import ZoneInfo

    lagos = ZoneInfo("Africa/Lagos")
    pdf_bytes = await services.build_term_statement_pdf(
        school_name=school.name if school else "School",
        school_address=school.address if school else None,
        school_logo_path=school.logo_storage_path if school else None,
        student_name=f"{student.first_name} {student.last_name}".strip() if student else "Student",
        admission_number=student.admission_number if student else "",
        term_name=term.name if term else "Term",
        invoice_number=inv.invoice_number,
        total_due=inv.total_due,
        amount_paid=inv.amount_paid,
        balance_due=inv.balance_due,
        items=[
            (it.description, it.amount, it.paid_amount)
            for it in inv.items
            if it.status == "ACTIVE" and it.deleted_at is None
        ],
        payments=[
            (
                pmt.receipt_number or "RCP",
                pmt.paid_at.astimezone(lagos).strftime("%d %b %Y"),
                pmt.channel,
                pmt.bank_reference or pmt.gateway_reference,
                alloc_amt,
            )
            for pmt, alloc_amt in alloc_rows
        ],
        prior_arrears=[
            (sess.name, pterm.name, pinv.invoice_number, pinv.balance_due)
            for pinv, pterm, sess in prior_rows
        ]
        or None,
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="term-receipt-{inv.invoice_number}.pdf"'
        },
    )


@router.get(
    "/students/{student_id}/ledger",
    response_model=SuccessResponse[StudentFinanceLedgerResponse],
)
async def get_student_ledger(
    student_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_student_finances_scope(db, current_user, "finances:read", student_id)
    data = await services.get_student_finance_ledger(
        db, require_school_id(current_user), student_id
    )
    return SuccessResponse[StudentFinanceLedgerResponse](data=data)


@router.post(
    "/students/{student_id}/pay-link",
    response_model=SuccessResponse[CheckoutTokenCreateResponse],
)
async def create_student_pay_link(
    student_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await _require_student_finances_scope(db, current_user, "finances:collect", student_id)
    data = await services.create_payment_checkout_token(
        db, require_school_id(current_user), student_id
    )
    return SuccessResponse[CheckoutTokenCreateResponse](data=data)


@router.get(
    "/summary",
    response_model=SuccessResponse[FinanceSummaryResponse],
)
async def get_summary(
    academic_term_id: UUID | None = Query(None),
    class_group_id: UUID | None = Query(None),
    academic_level_id: UUID | None = Query(None),
    department_id: UUID | None = Query(None),
    status_filter: str | None = Query(None, alias="status"),
    search: str | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    scope = await _require_finances_scope(db, current_user, "finances:read")
    data = await services.get_finance_summary(
        db,
        require_school_id(current_user),
        academic_term_id=academic_term_id,
        class_group_id=class_group_id,
        academic_level_id=academic_level_id,
        department_id=department_id,
        status_filter=status_filter,
        search=search,
        scope=scope,
    )
    return SuccessResponse[FinanceSummaryResponse](data=data)


@router.get(
    "/debtors/export",
    dependencies=[Depends(require_permission("finances:read"))],
)
async def export_debtors(
    academic_term_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    csv_bytes = await services.export_debtors_csv(
        db, require_school_id(current_user), academic_term_id=academic_term_id
    )
    return StreamingResponse(
        BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="debtors-report.csv"'},
    )


@router.get(
    "/payments/export",
    dependencies=[Depends(require_permission("finances:read"))],
)
async def export_payments(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    csv_bytes = await services.export_payments_csv(db, require_school_id(current_user))
    return StreamingResponse(
        BytesIO(csv_bytes),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="payment-transactions.csv"'},
    )


# ---------------------------------------------------------------------------
# Online Checkout, Public Parent /pay & Webhooks
# ---------------------------------------------------------------------------


@router.post(
    "/checkout/initialize",
    response_model=SuccessResponse[OnlineCheckoutInitializeResponse],
    dependencies=[Depends(require_permission("finances:collect"))],
)
async def initialize_checkout(
    req: OnlineCheckoutInitializeRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.initialize_online_checkout(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[OnlineCheckoutInitializeResponse](data=data)
