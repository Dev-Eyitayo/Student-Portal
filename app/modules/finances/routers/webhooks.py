"""Gateway-agnostic payment provider webhook endpoint."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_raw_db, reset_tenant_scope, set_tenant_scope
from app.core.exceptions import ValidationException
from app.modules.common.schemas import SuccessResponse
from app.modules.finances import services
from app.modules.finances.gateways import get_gateway_adapter
from app.modules.finances.models import FeePayment
from app.modules.finances.schemas import GenericAppliedResponse

router = APIRouter()


@router.post("/webhooks/{provider}", response_model=SuccessResponse[GenericAppliedResponse])
async def payment_gateway_webhook(
    provider: str,
    request: Request,
    x_webhook_signature: str | None = Header(None),
    x_olive_signature: str | None = Header(None),
    db: AsyncSession = Depends(get_raw_db),
):
    raw_body = await request.body()
    adapter = get_gateway_adapter(provider)
    if adapter is None:
        raise ValidationException(
            f"Online payments via {provider} are not supported on this server."
        )

    secret = getattr(settings, "FINANCES_WEBHOOK_SECRET", None)
    if not secret and settings.ENVIRONMENT not in ("development", "testing", "test"):
        raise ValidationException("Webhook verification secret is not configured.")

    sig = x_webhook_signature or x_olive_signature
    if not adapter.verify_webhook_signature(raw_body=raw_body, signature=sig, secret=secret):
        raise ValidationException("Invalid webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValidationException(
            "The payment notification could not be read because it is not valid JSON."
        ) from exc

    should_settle, ref = adapter.parse_webhook_event(payload)
    if not should_settle or not ref:
        return SuccessResponse[GenericAppliedResponse](data=GenericAppliedResponse(applied=False))

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        payment = await db.scalar(
            select(FeePayment).where(
                FeePayment.gateway_reference == ref, FeePayment.deleted_at.is_(None)
            )
        )
        if payment is None:
            return SuccessResponse[GenericAppliedResponse](
                data=GenericAppliedResponse(applied=False)
            )
        school_id = payment.school_id
        reset_tenant_scope(tokens)
        tokens = set_tenant_scope(school_id, is_super_admin=False)
        await db.execute(
            text(
                "SELECT set_config('app.current_school_id', :sid, true),"
                " set_config('app.is_super_admin', 'false', true)"
            ),
            {"sid": str(school_id)},
        )

        await services.settle_online_payment(
            db,
            school_id=school_id,
            gateway_reference=ref,
            raw_payload=payload,
        )
        return SuccessResponse[GenericAppliedResponse](data=GenericAppliedResponse(applied=True))
    finally:
        reset_tenant_scope(tokens)
