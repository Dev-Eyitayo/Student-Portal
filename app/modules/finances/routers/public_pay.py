"""Public parent/student fee lookup & online checkout routes."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_raw_db, reset_tenant_scope, set_tenant_scope
from app.core.exceptions import ValidationException
from app.core.security import get_client_ip
from app.modules.common.schemas import SuccessResponse
from app.modules.finances import services
from app.modules.finances.gateways import get_gateway_adapter
from app.modules.finances.models import FeePayment, PaymentCheckoutToken
from app.modules.finances.schemas import (
    OnlineCheckoutInitializeRequest,
    OnlineCheckoutInitializeResponse,
    PaymentReceiptResponse,
    PublicBillLookupRequest,
    PublicBillResponse,
    PublicCheckoutInitializeRequest,
)

router = APIRouter()


async def _enforce_pay_lookup_rate_limit(client_ip: str) -> None:
    try:
        import redis.asyncio as aioredis

        r = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        try:
            key = f"pay_lookup_rl:{client_ip}"
            count = await r.incr(key)
            if count == 1:
                await r.expire(key, 60)
            if count > 15:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many bill lookup attempts. Please wait a minute and try again.",
                )
        finally:
            await r.aclose()
    except HTTPException:
        raise
    except Exception:
        pass


@router.post("/pay/lookup", response_model=SuccessResponse[PublicBillResponse])
async def public_bill_lookup(
    req: PublicBillLookupRequest,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    await _enforce_pay_lookup_rate_limit(get_client_ip(request))
    data = await services.public_lookup_student_bill(db, req)
    return SuccessResponse[PublicBillResponse](data=data)


@router.post(
    "/pay/initialize",
    response_model=SuccessResponse[OnlineCheckoutInitializeResponse],
)
async def public_initialize_checkout(
    req: PublicCheckoutInitializeRequest,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    thash = hashlib.sha256(req.token.strip().encode("utf-8")).hexdigest()
    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        tok = await db.scalar(
            select(PaymentCheckoutToken).where(
                PaymentCheckoutToken.token_hash == thash,
                PaymentCheckoutToken.is_revoked.is_(False),
                PaymentCheckoutToken.expires_at > datetime.now(UTC),
                PaymentCheckoutToken.deleted_at.is_(None),
            )
        )
        if tok is None:
            raise ValidationException(
                "This payment session has expired. Please look up your bill again."
            )
        reset_tenant_scope(tokens)
        tokens = set_tenant_scope(tok.school_id, is_super_admin=False)
        await db.execute(
            text(
                "SELECT set_config('app.current_school_id', :sid, true),"
                " set_config('app.is_super_admin', 'false', true)"
            ),
            {"sid": str(tok.school_id)},
        )
        data = await services.initialize_online_checkout(
            db,
            tok.school_id,
            OnlineCheckoutInitializeRequest(
                student_id=tok.student_id,
                amount=req.amount,
                provider=req.provider,
                callback_url=req.callback_url,
            ),
        )
        return SuccessResponse[OnlineCheckoutInitializeResponse](data=data)
    finally:
        reset_tenant_scope(tokens)


@router.post("/pay/verify/{reference}", response_model=SuccessResponse[PaymentReceiptResponse])
async def public_verify_payment(
    reference: str,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        payment = await db.scalar(
            select(FeePayment).where(
                FeePayment.gateway_reference == reference,
                FeePayment.deleted_at.is_(None),
            )
        )
        if payment is None:
            raise ValidationException(
                "We couldn't find a payment matching that reference. Please check the link or contact the school bursar."
            )
        school_id = payment.school_id
        provider = payment.gateway_provider or "SANDBOX"
        reset_tenant_scope(tokens)
        tokens = set_tenant_scope(school_id, is_super_admin=False)
        await db.execute(
            text(
                "SELECT set_config('app.current_school_id', :sid, true),"
                " set_config('app.is_super_admin', 'false', true)"
            ),
            {"sid": str(school_id)},
        )

        adapter = get_gateway_adapter(provider)
        if adapter is None:
            raise ValidationException(
                "Online payments via this payment method are not enabled right now. Please try another option or contact the school bursar."
            )
        v_res = await adapter.verify_transaction(reference=reference)
        if not v_res.succeeded:
            raise ValidationException(
                "This payment has not been confirmed by the payment provider yet. Please try again in a moment."
            )
        gross = v_res.gross_amount_paid if v_res.gross_amount_paid > 0 else payment.gross_amount
        settled = await services.settle_online_payment(
            db,
            school_id=school_id,
            gateway_reference=reference,
            gross_paid=gross,
            raw_payload=v_res.raw_payload,
        )
        receipt = await services.get_payment_receipt(db, school_id, settled.id)
        return SuccessResponse[PaymentReceiptResponse](data=receipt)
    finally:
        reset_tenant_scope(tokens)
