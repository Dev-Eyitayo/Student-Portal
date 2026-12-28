"""Gateway-agnostic payment provider abstraction and split-fee math."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol


def quantize_money(val: Decimal) -> Decimal:
    return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FeeSplitBreakdown:
    gross_amount: Decimal
    platform_fee_amount: Decimal
    net_school_amount: Decimal
    tuition_allocated_amount: Decimal


def compute_platform_fee_split(
    *,
    tuition_amount: Decimal,
    platform_fee_type: str,
    platform_fee_value: Decimal,
    fee_bearer: str,
) -> FeeSplitBreakdown:
    """Compute exact kobo-rounded gross, platform fee, net school payout, and tuition allocation."""
    tuition = quantize_money(tuition_amount)
    fee_val = quantize_money(platform_fee_value)
    if fee_val <= Decimal("0.00"):
        return FeeSplitBreakdown(
            gross_amount=tuition,
            platform_fee_amount=Decimal("0.00"),
            net_school_amount=tuition,
            tuition_allocated_amount=tuition,
        )

    if platform_fee_type == "FLAT":
        platform_fee = fee_val
    else:
        platform_fee = quantize_money((tuition * fee_val) / Decimal("100"))

    if fee_bearer == "PARENT":
        gross = quantize_money(tuition + platform_fee)
        net_school = quantize_money(gross - platform_fee)
        tuition_allocated = tuition
    else:
        # SCHOOL bears the charge: parent pays tuition, platform fee deducted from school settlement.
        gross = tuition
        platform_fee = min(platform_fee, gross)
        net_school = quantize_money(gross - platform_fee)
        tuition_allocated = tuition

    return FeeSplitBreakdown(
        gross_amount=gross,
        platform_fee_amount=platform_fee,
        net_school_amount=net_school,
        tuition_allocated_amount=tuition_allocated,
    )


@dataclass(frozen=True)
class GatewayInitResult:
    authorization_url: str
    provider_reference: str


@dataclass(frozen=True)
class GatewayVerifyResult:
    succeeded: bool
    provider_reference: str
    gross_amount_paid: Decimal
    currency: str
    raw_payload: dict


class PaymentGatewayAdapter(Protocol):
    provider_code: str

    async def initialize_checkout(
        self,
        *,
        reference: str,
        gross_amount: Decimal,
        currency: str,
        payer_email: str,
        subaccount_code: str | None,
        platform_fee_amount: Decimal,
        callback_url: str | None,
        metadata: dict,
    ) -> GatewayInitResult: ...

    async def verify_transaction(self, *, reference: str) -> GatewayVerifyResult: ...

    def verify_webhook_signature(
        self, *, raw_body: bytes, signature: str | None, secret: str | None
    ) -> bool: ...

    def parse_webhook_event(self, payload: dict[str, Any]) -> tuple[bool, str | None]: ...


class SandboxGatewayAdapter:
    """Built-in deterministic gateway adapter for local/test checkout simulation."""

    provider_code = "SANDBOX"

    async def initialize_checkout(
        self,
        *,
        reference: str,
        gross_amount: Decimal,
        currency: str,
        payer_email: str,
        subaccount_code: str | None,
        platform_fee_amount: Decimal,
        callback_url: str | None,
        metadata: dict,
    ) -> GatewayInitResult:
        base = callback_url or "/pay"
        sep = "&" if "?" in base else "?"
        return GatewayInitResult(
            authorization_url=f"{base}{sep}reference={reference}&provider=SANDBOX",
            provider_reference=reference,
        )

    async def verify_transaction(self, *, reference: str) -> GatewayVerifyResult:
        return GatewayVerifyResult(
            succeeded=True,
            provider_reference=reference,
            gross_amount_paid=Decimal("0.00"),  # Filled by caller when using sandbox verify
            currency="NGN",
            raw_payload={"status": "success", "reference": reference, "gateway": "SANDBOX"},
        )

    def verify_webhook_signature(
        self, *, raw_body: bytes, signature: str | None, secret: str | None
    ) -> bool:
        if not secret or not signature:
            return False
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature.strip())

    def parse_webhook_event(self, payload: dict[str, Any]) -> tuple[bool, str | None]:
        data_obj = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        event_name = str(payload.get("event") or "").lower()
        status_val = str(data_obj.get("status") or payload.get("status") or "").lower()
        if event_name and "failed" in event_name:
            return False, None
        if status_val and status_val not in ("success", "successful"):
            return False, None
        ref = payload.get("reference") or data_obj.get("reference")
        return True, str(ref) if ref else None


_GATEWAY_REGISTRY: dict[str, PaymentGatewayAdapter] = {
    "SANDBOX": SandboxGatewayAdapter(),
}


def register_gateway_adapter(adapter: PaymentGatewayAdapter) -> None:
    _GATEWAY_REGISTRY[adapter.provider_code.upper()] = adapter


def get_gateway_adapter(provider: str) -> PaymentGatewayAdapter | None:
    from app.core.config import settings

    code = provider.strip().upper()
    if code == "SANDBOX" and settings.ENVIRONMENT not in ("development", "testing", "test"):
        return None
    return _GATEWAY_REGISTRY.get(code)


def list_registered_gateways() -> list[str]:
    from app.core.config import settings

    if settings.ENVIRONMENT not in ("development", "testing", "test"):
        return sorted(k for k in _GATEWAY_REGISTRY if k != "SANDBOX")
    return sorted(_GATEWAY_REGISTRY.keys())
