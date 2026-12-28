"""Online checkout initialization, settlement, and public parent bill lookup."""

from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import reset_tenant_scope, set_tenant_scope
from app.core.exceptions import (
    DomainException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.storage import storage_service
from app.modules.audit.services import AuditContext
from app.modules.finances.gateways import (
    compute_platform_fee_split,
    get_gateway_adapter,
    list_registered_gateways,
    quantize_money,
)
from app.modules.finances.models import (
    FeePayment,
    PaymentCheckoutToken,
    SchoolSettlementAccount,
    StudentFeeInvoice,
)
from app.modules.finances.schemas import (
    OnlineCheckoutInitializeRequest,
    OnlineCheckoutInitializeResponse,
    PublicBillLookupRequest,
    PublicBillResponse,
)
from app.modules.finances.services.helpers import (
    _get_or_create_finance_settings,
    _next_sequence,
    _now_utc,
)
from app.modules.finances.services.payments import (
    _allocate_payment_fifo,
    get_student_finance_ledger,
)
from app.modules.identity.models import School
from app.modules.students.models import Student


async def initialize_online_checkout(
    db: AsyncSession,
    school_id: UUID,
    req: OnlineCheckoutInitializeRequest,
    audit: AuditContext | None = None,
) -> OnlineCheckoutInitializeResponse:
    adapter = get_gateway_adapter(req.provider)
    if adapter is None:
        raise ValidationException(
            "Online payments through this option are not available right now. Please choose another payment method or contact the school bursar."
        )

    student = await db.scalar(
        select(Student).where(
            Student.id == req.student_id,
            Student.school_id == school_id,
            Student.deleted_at.is_(None),
        )
    )
    if student is None:
        raise ResourceNotFoundException("Student", str(req.student_id))

    settings_row = await _get_or_create_finance_settings(db, school_id)
    tuition_amt = quantize_money(req.amount)
    open_bal = (
        await db.scalar(
            select(func.coalesce(func.sum(StudentFeeInvoice.balance_due), Decimal("0.00"))).where(
                StudentFeeInvoice.school_id == school_id,
                StudentFeeInvoice.student_id == student.id,
                StudentFeeInvoice.status != "VOID",
                StudentFeeInvoice.deleted_at.is_(None),
            )
        )
    ) or Decimal("0.00")
    open_bal_q = quantize_money(Decimal(open_bal))
    if not settings_row.allow_partial_payments:
        if tuition_amt < open_bal_q:
            raise ValidationException(
                "Your school requires the full outstanding balance to be paid at once. Please enter the full amount due or contact the bursar for assistance."
            )
    elif (
        tuition_amt < open_bal_q
        and settings_row.minimum_installment_amount > Decimal("0.00")
        and tuition_amt < settings_row.minimum_installment_amount
    ):
        raise ValidationException(
            f"The minimum partial payment accepted is ₦{settings_row.minimum_installment_amount:,.2f}. Please enter at least that amount to continue."
        )

    acct_cfg = await db.scalar(
        select(SchoolSettlementAccount).where(
            SchoolSettlementAccount.school_id == school_id,
            SchoolSettlementAccount.is_active.is_(True),
            SchoolSettlementAccount.deleted_at.is_(None),
        )
    )
    fee_type = acct_cfg.platform_fee_type if acct_cfg else "PERCENTAGE"
    fee_val = acct_cfg.platform_fee_value if acct_cfg else Decimal("0.00")
    fee_bearer = acct_cfg.fee_bearer if acct_cfg else "PARENT"
    split = compute_platform_fee_split(
        tuition_amount=tuition_amt,
        platform_fee_type=fee_type,
        platform_fee_value=fee_val,
        fee_bearer=fee_bearer,
    )

    ref = f"OLV-{secrets.token_hex(8).upper()}"
    payment = FeePayment(
        school_id=school_id,
        student_id=student.id,
        channel="ONLINE",
        gateway_provider=adapter.provider_code,
        status="PENDING",
        gross_amount=split.gross_amount,
        platform_fee_amount=split.platform_fee_amount,
        net_school_amount=split.net_school_amount,
        tuition_allocated_amount=split.tuition_allocated_amount,
        currency="NGN",
        gateway_reference=ref,
        paid_at=_now_utc(),
        recorded_by_id=audit.actor_id if audit else None,
        target_item_ids=[str(uid) for uid in req.selected_item_ids]
        if req.selected_item_ids
        else None,
    )
    db.add(payment)
    await db.flush()

    init_res = await adapter.initialize_checkout(
        reference=ref,
        gross_amount=split.gross_amount,
        currency="NGN",
        payer_email=req.payer_email or student.guardian_email or "parent@olive.edu.ng",
        subaccount_code=acct_cfg.subaccount_code if acct_cfg else None,
        platform_fee_amount=split.platform_fee_amount,
        callback_url=req.callback_url,
        metadata={"school_id": str(school_id), "student_id": str(student.id)},
    )
    await db.commit()
    return OnlineCheckoutInitializeResponse(
        payment_id=payment.id,
        gateway_reference=init_res.provider_reference,
        provider=adapter.provider_code,
        authorization_url=init_res.authorization_url,
        gross_amount=split.gross_amount,
        platform_fee_amount=split.platform_fee_amount,
        tuition_amount=split.tuition_allocated_amount,
        fee_bearer=fee_bearer,
    )


async def settle_online_payment(
    db: AsyncSession,
    *,
    school_id: UUID,
    gateway_reference: str,
    gross_paid: Decimal | None = None,
    raw_payload: dict | None = None,
) -> FeePayment:
    payment = (
        await db.execute(
            select(FeePayment)
            .where(
                FeePayment.school_id == school_id,
                FeePayment.gateway_reference == gateway_reference,
                FeePayment.deleted_at.is_(None),
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if payment is None:
        raise ResourceNotFoundException("Online payment", gateway_reference)
    if payment.status == "SUCCEEDED":
        return payment
    if payment.status != "PENDING":
        raise ValidationException(
            "This payment has already been processed or closed. Please refresh your payment history or contact the school bursar if you need help."
        )
    if gross_paid is not None and quantize_money(gross_paid) < payment.gross_amount:
        raise ValidationException(
            "The amount paid is less than the expected total for this transaction. Please contact the school bursar with your payment reference to resolve this."
        )

    settings_row = await _get_or_create_finance_settings(db, school_id)
    rcp_seq = await _next_sequence(db, school_id, "receipt")
    payment.receipt_number = f"RCP-{rcp_seq:05d}"
    payment.status = "SUCCEEDED"
    payment.paid_at = _now_utc()
    payment.raw_gateway_payload = raw_payload

    await _allocate_payment_fifo(
        db,
        school_id=school_id,
        payment=payment,
        target_invoice_id=None,
        target_item_ids=[UUID(x) for x in payment.target_item_ids]
        if payment.target_item_ids
        else None,
        actor_id=None,
        paid_at=payment.paid_at,
        grace_days=settings_row.default_grace_period_days,
        enable_deadline=settings_row.enable_deadline,
    )
    await db.commit()
    await db.refresh(payment)
    return payment


async def create_payment_checkout_token(
    db: AsyncSession, school_id: UUID, student_id: UUID
) -> dict[str, Any]:
    student = await db.scalar(
        select(Student).where(
            Student.id == student_id,
            Student.school_id == school_id,
            Student.deleted_at.is_(None),
        )
    )
    if student is None:
        raise ResourceNotFoundException("Student", str(student_id))

    raw_token = secrets.token_urlsafe(24)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    expires_at = _now_utc() + timedelta(days=30)
    db.add(
        PaymentCheckoutToken(
            school_id=school_id,
            student_id=student.id,
            token_hash=token_hash,
            expires_at=expires_at,
        )
    )
    school = await db.scalar(select(School).where(School.id == school_id))
    await db.commit()
    pay_path = f"/s/{school.slug}/pay?token={raw_token}" if school else f"/pay?token={raw_token}"
    return {
        "token": raw_token,
        "pay_path": pay_path,
        "expires_at": expires_at,
    }


async def public_lookup_student_bill(
    db: AsyncSession,
    req: PublicBillLookupRequest,
    *,
    request_host: str | None = None,
) -> PublicBillResponse:
    from app.modules.identity.services.domains import resolve_host_school_id

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        host_school_id, _ = await resolve_host_school_id(db, request_host)
        student: Student | None = None
        school: School | None = None
        issued_token: str | None = req.token

        if req.token:
            thash = hashlib.sha256(req.token.strip().encode("utf-8")).hexdigest()
            tok = await db.scalar(
                select(PaymentCheckoutToken).where(
                    PaymentCheckoutToken.token_hash == thash,
                    PaymentCheckoutToken.is_revoked.is_(False),
                    PaymentCheckoutToken.expires_at > _now_utc(),
                    PaymentCheckoutToken.deleted_at.is_(None),
                )
            )
            if tok is None:
                raise ValidationException("This payment link is invalid or has expired.")
            tok.access_count += 1
            student = await db.scalar(
                select(Student).where(
                    Student.id == tok.student_id,
                    Student.deleted_at.is_(None),
                    Student.status == "ACTIVE",
                )
            )
            school = await db.scalar(
                select(School).where(
                    School.id == tok.school_id,
                    School.is_active.is_(True),
                    School.deleted_at.is_(None),
                )
            )
            if school is not None:
                if host_school_id is not None and host_school_id != school.id:
                    raise ResourceNotFoundException("Student bill", "lookup")
                if req.school_slug and req.school_slug.strip():
                    clean_slug = req.school_slug.strip().lower()
                    if clean_slug not in {school.slug.lower(), school.official_code.lower()}:
                        raise ResourceNotFoundException("Student bill", "lookup")
        else:
            if not req.admission_number or not req.date_of_birth:
                raise ValidationException(
                    "Please enter both your child's admission number and date of birth."
                )
            q = (
                select(Student, School)
                .join(School, Student.school_id == School.id)
                .where(
                    func.upper(Student.admission_number) == req.admission_number.strip().upper(),
                    Student.date_of_birth == req.date_of_birth,
                    Student.deleted_at.is_(None),
                    Student.status == "ACTIVE",
                    School.is_active.is_(True),
                    School.deleted_at.is_(None),
                )
            )
            if host_school_id is not None:
                q = q.where(School.id == host_school_id)
            if req.school_slug and req.school_slug.strip():
                clean_slug = req.school_slug.strip().lower()
                q = q.where(
                    or_(
                        func.lower(School.slug) == clean_slug,
                        func.lower(School.official_code) == clean_slug,
                    )
                )
            if req.school_code and req.school_code.strip():
                q = q.where(func.upper(School.official_code) == req.school_code.strip().upper())
            matches = (await db.execute(q.limit(2))).all()
            if not matches:
                raise ResourceNotFoundException("Student bill", req.admission_number)
            if len(matches) > 1:
                raise DomainException(
                    code="SCHOOL_CODE_REQUIRED",
                    message=(
                        "We found more than one student matching those details. "
                        "Please enter your school code to continue."
                    ),
                    status_code=409,
                )
            student, school = matches[0]

            raw_token = secrets.token_urlsafe(24)
            thash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            db.add(
                PaymentCheckoutToken(
                    school_id=school.id,
                    student_id=student.id,
                    token_hash=thash,
                    expires_at=_now_utc() + timedelta(minutes=30),
                )
            )
            issued_token = raw_token

        if student is None or school is None:
            raise ResourceNotFoundException("Student bill", "lookup")

        # Switch to tenant scope before reading ledger
        reset_tenant_scope(tokens)
        tokens = set_tenant_scope(school.id, is_super_admin=False)
        await db.execute(
            text(
                "SELECT set_config('app.current_school_id', :sid, true),"
                " set_config('app.is_super_admin', 'false', true)"
            ),
            {"sid": str(school.id)},
        )

        settings_row = await _get_or_create_finance_settings(db, school.id)
        acct_cfg = await db.scalar(
            select(SchoolSettlementAccount).where(
                SchoolSettlementAccount.school_id == school.id,
                SchoolSettlementAccount.is_active.is_(True),
                SchoolSettlementAccount.deleted_at.is_(None),
            )
        )
        ledger = await get_student_finance_ledger(db, school.id, student.id)
        open_invs = [i for i in ledger.invoices if i.balance_due > Decimal("0.00")]
        current_bal = open_invs[0].balance_due if open_invs else Decimal("0.00")
        prior_bal = quantize_money(sum((i.balance_due for i in open_invs[1:]), Decimal("0.00")))
        await db.commit()

        return PublicBillResponse(
            school_name=school.name,
            school_logo_url=storage_service.public_url(school.logo_storage_path),
            student_id=student.id,
            student_name=ledger.student_name,
            admission_number=ledger.admission_number,
            class_group_name=ledger.class_group_name,
            allow_partial_payments=settings_row.allow_partial_payments,
            minimum_installment_amount=settings_row.minimum_installment_amount,
            fee_bearer=acct_cfg.fee_bearer if acct_cfg else "PARENT",
            platform_fee_type=acct_cfg.platform_fee_type if acct_cfg else "PERCENTAGE",
            platform_fee_value=acct_cfg.platform_fee_value if acct_cfg else Decimal("0.00"),
            current_term_balance=current_bal,
            prior_arrears_balance=prior_bal,
            total_outstanding=ledger.total_outstanding,
            credit_balance=ledger.credit_balance,
            available_gateways=list_registered_gateways(),
            open_invoices=open_invs,
            recent_payments=ledger.payments[:10],
            checkout_token=issued_token,
        )
    finally:
        reset_tenant_scope(tokens)
