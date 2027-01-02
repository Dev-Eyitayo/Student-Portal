"""Public parent/student fee lookup & online checkout routes."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from urllib.parse import urlparse
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_raw_db, reset_tenant_scope, set_tenant_scope
from app.core.exceptions import ResourceNotFoundException, ValidationException
from app.core.rate_limit import (
    enforce_ip_and_subnet_limits,
    increment_window_counter,
    send_discord_security_alert,
)
from app.core.redis import get_redis
from app.core.security import get_client_ip, get_request_host, normalize_host
from app.modules.common.schemas import MessageResponse, SuccessResponse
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
from app.modules.identity.models import School, SchoolDomain
from app.modules.identity.services.domains import get_platform_root_domain, resolve_host_school_id

router = APIRouter()

PAY_SESSION_COOKIE_NAME = "olive_pay_session"
PAY_SESSION_MAX_AGE = 30 * 60
PAY_SESSION_SECURE = settings.ENVIRONMENT not in ("development", "testing", "test")


async def _enforce_pay_lookup_rate_limit(client_ip: str | None, *, is_scoped: bool) -> None:
    try:
        redis = get_redis()
    except Exception:
        return

    scope_bucket = "scoped" if is_scoped else "unscoped"
    await enforce_ip_and_subnet_limits(
        redis,
        prefix=f"pay_lookup:{scope_bucket}",
        client_ip=client_ip,
        ip_limit=15 if is_scoped else 5,
        subnet_limit=45 if is_scoped else 15,
        window_seconds=60,
        detail_ip="Too many bill lookup attempts. Please wait a minute and try again.",
        detail_subnet="Too many bill lookup attempts from this shared network. Please wait a minute and try again.",
        is_testing_env=settings.ENVIRONMENT in {"testing", "test"},
    )


def _pay_lookup_target_key(req: PublicBillLookupRequest, host_school_id: UUID | None) -> str | None:
    adm = (req.admission_number or "").strip().lower()
    if not adm:
        return None
    scope = str(host_school_id) if host_school_id else "global"
    digest = hashlib.sha256(f"{scope}:{adm}".encode()).hexdigest()
    return f"rl:pay_lookup:fail_target:{digest}"


async def _check_pay_lookup_target_lockout(target_key: str | None) -> None:
    if not target_key:
        return
    try:
        count = await get_redis().get(target_key)
        if count is not None and int(count) >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    "Too many incorrect lookup attempts for this admission number. "
                    "Please wait 15 minutes or confirm the date of birth with your school."
                ),
            )
    except HTTPException:
        raise
    except Exception:
        pass


async def _record_pay_lookup_failure(target_key: str | None, client_ip: str | None) -> None:
    try:
        redis = get_redis()
        if target_key:
            await increment_window_counter(redis, target_key, 900)
        global_fails = await increment_window_counter(redis, "rl:global:pay_lookup_fail:300", 300)
        if global_fails > settings.GLOBAL_PAY_LOOKUP_FAIL_LIMIT_PER_5M:
            await send_discord_security_alert(
                "global:pay_lookup_fail_spike",
                title="Public Fee/Portal Lookup Failure Spike",
                description="Failed student lookup attempts across the platform exceeded the 5-minute threshold.",
                fields={
                    "5m Failures": str(global_fails),
                    "Latest IP": client_ip or "unknown",
                },
                severity="critical",
                redis=redis,
            )
    except Exception:
        pass


async def _clear_pay_lookup_failures(target_key: str | None) -> None:
    if not target_key:
        return
    try:
        await get_redis().delete(target_key)
    except Exception:
        pass


async def _validate_callback_url(
    db: AsyncSession,
    school: School,
    callback_url: str | None,
) -> str | None:
    if not callback_url or not callback_url.strip():
        return None
    parsed = urlparse(callback_url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValidationException("Invalid payment return URL.")
    cb_host = normalize_host(parsed.netloc)
    if not cb_host:
        raise ValidationException("Invalid payment return URL.")

    allowed_hosts: set[str] = set()
    for origin in settings.CORS_ORIGINS:
        origin_host = normalize_host(urlparse(origin).netloc)
        if origin_host:
            allowed_hosts.add(origin_host)
    frontend_host = normalize_host(urlparse(settings.FRONTEND_APP_URL).netloc)
    if frontend_host:
        allowed_hosts.add(frontend_host)
    platform_root = get_platform_root_domain()
    if platform_root:
        allowed_hosts.add(platform_root)
        allowed_hosts.add(f"{school.slug.lower()}.{platform_root}")

    domain_rows = (
        (
            await db.execute(
                select(SchoolDomain.domain).where(
                    SchoolDomain.school_id == school.id,
                    SchoolDomain.verified_at.is_not(None),
                    SchoolDomain.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for d in domain_rows:
        allowed_hosts.add(d.lower())

    if cb_host not in allowed_hosts:
        raise ValidationException(
            "This payment return URL is not from an authorized school portal domain."
        )
    return callback_url.strip()


@router.post("/pay/lookup", response_model=SuccessResponse[PublicBillResponse])
async def public_bill_lookup(
    req: PublicBillLookupRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_raw_db),
):
    cookie_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    effective_req = (
        req.model_copy(update={"token": cookie_token})
        if not req.token and not req.admission_number and cookie_token
        else req
    )
    request_host = get_request_host(request)
    host_school_id, _ = await resolve_host_school_id(db, request_host)
    is_scoped = bool(effective_req.token or host_school_id is not None)
    client_ip = get_client_ip(request)
    target_key = _pay_lookup_target_key(effective_req, host_school_id)
    await _enforce_pay_lookup_rate_limit(client_ip, is_scoped=is_scoped)
    await _check_pay_lookup_target_lockout(target_key)
    try:
        data = await services.public_lookup_student_bill(
            db, effective_req, request_host=request_host
        )
    except ResourceNotFoundException:
        await _record_pay_lookup_failure(target_key, client_ip)
        raise
    await _clear_pay_lookup_failures(target_key)
    if data.checkout_token:
        response.set_cookie(
            key=PAY_SESSION_COOKIE_NAME,
            value=data.checkout_token,
            max_age=PAY_SESSION_MAX_AGE,
            path="/",
            httponly=True,
            secure=PAY_SESSION_SECURE,
            samesite="lax",
        )
    return SuccessResponse[PublicBillResponse](data=data)


@router.post("/pay/clear", response_model=SuccessResponse[MessageResponse])
async def public_clear_pay_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_raw_db),
):
    """Revokes and clears the parent's temporary fee-lookup session cookie."""
    cookie_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    if cookie_token:
        thash = hashlib.sha256(cookie_token.strip().encode("utf-8")).hexdigest()
        tokens = set_tenant_scope(None, is_super_admin=True)
        try:
            tok = await db.scalar(
                select(PaymentCheckoutToken).where(
                    PaymentCheckoutToken.token_hash == thash,
                    PaymentCheckoutToken.is_revoked.is_(False),
                    PaymentCheckoutToken.deleted_at.is_(None),
                )
            )
            if tok is not None:
                tok.is_revoked = True
                await db.commit()
        finally:
            reset_tenant_scope(tokens)

    response.delete_cookie(
        key=PAY_SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=PAY_SESSION_SECURE,
        samesite="lax",
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="Payment lookup session cleared.")
    )


@router.get("/pay/receipts/{payment_id}", response_model=SuccessResponse[PaymentReceiptResponse])
async def public_get_payment_receipt(
    payment_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    """Returns a receipt for a payment belonging to the authenticated parent portal session."""
    cookie_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    if not cookie_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to view this receipt.",
        )
    thash = hashlib.sha256(cookie_token.strip().encode("utf-8")).hexdigest()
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
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session has expired. Please sign in again.",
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
        pmt_row = await db.scalar(
            select(FeePayment.id).where(
                FeePayment.id == payment_id,
                FeePayment.school_id == tok.school_id,
                FeePayment.student_id == tok.student_id,
                FeePayment.deleted_at.is_(None),
            )
        )
        if pmt_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="We couldn't find that receipt for this student.",
            )
        receipt = await services.get_payment_receipt(db, tok.school_id, payment_id)
        return SuccessResponse[PaymentReceiptResponse](data=receipt)
    finally:
        reset_tenant_scope(tokens)


@router.get("/pay/receipts/{payment_id}/pdf")
async def public_download_payment_receipt_pdf(
    payment_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    """Downloads a server-generated PDF receipt for the authenticated parent portal session."""
    cookie_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    if not cookie_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to download this receipt.",
        )
    thash = hashlib.sha256(cookie_token.strip().encode("utf-8")).hexdigest()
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
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session has expired. Please sign in again.",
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
        pmt_row = await db.scalar(
            select(FeePayment.id).where(
                FeePayment.id == payment_id,
                FeePayment.school_id == tok.school_id,
                FeePayment.student_id == tok.student_id,
                FeePayment.deleted_at.is_(None),
            )
        )
        if pmt_row is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="We couldn't find that receipt for this student.",
            )
        receipt = await services.get_payment_receipt(db, tok.school_id, payment_id)
        pdf_bytes = await services.build_payment_receipt_pdf(receipt)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="receipt-{receipt.receipt_number}.pdf"'
            },
        )
    finally:
        reset_tenant_scope(tokens)


@router.get("/pay/invoices/{invoice_id}/statement/pdf")
async def public_download_term_statement_pdf(
    invoice_id: UUID,
    request: Request,
    db: AsyncSession = Depends(get_raw_db),
):
    """Downloads a consolidated term receipt PDF containing all payments made for that term so far."""
    cookie_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    if not cookie_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Please sign in to download this receipt.",
        )
    thash = hashlib.sha256(cookie_token.strip().encode("utf-8")).hexdigest()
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
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session has expired. Please sign in again.",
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
        from zoneinfo import ZoneInfo

        from sqlalchemy.orm import selectinload

        from app.modules.academic_structure.models import AcademicSession, AcademicTerm
        from app.modules.finances.models import PaymentAllocation, StudentFeeInvoice
        from app.modules.students.models import Student

        inv = (
            await db.execute(
                select(StudentFeeInvoice)
                .options(selectinload(StudentFeeInvoice.items))
                .where(
                    StudentFeeInvoice.id == invoice_id,
                    StudentFeeInvoice.school_id == tok.school_id,
                    StudentFeeInvoice.student_id == tok.student_id,
                    StudentFeeInvoice.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if inv is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="We couldn't find that term bill for this student.",
            )
        school = await db.scalar(select(School).where(School.id == tok.school_id))
        student = await db.scalar(select(Student).where(Student.id == tok.student_id))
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
                    StudentFeeInvoice.school_id == tok.school_id,
                    StudentFeeInvoice.student_id == tok.student_id,
                    StudentFeeInvoice.id != inv.id,
                    StudentFeeInvoice.created_at < inv.created_at,
                    StudentFeeInvoice.balance_due > 0,
                    StudentFeeInvoice.status != "VOID",
                    StudentFeeInvoice.deleted_at.is_(None),
                )
                .order_by(StudentFeeInvoice.created_at.asc())
            )
        ).all()

        lagos = ZoneInfo("Africa/Lagos")
        items_data = [
            (it.description, it.amount, it.paid_amount)
            for it in inv.items
            if it.status == "ACTIVE" and it.deleted_at is None
        ]
        payments_data = [
            (
                pmt.receipt_number or "RCP",
                pmt.paid_at.astimezone(lagos).strftime("%d %b %Y"),
                pmt.channel,
                pmt.bank_reference or pmt.gateway_reference,
                alloc_amt,
            )
            for pmt, alloc_amt in alloc_rows
        ]
        student_name = f"{student.first_name} {student.last_name}".strip() if student else "Student"
        pdf_bytes = await services.build_term_statement_pdf(
            school_name=school.name if school else "School",
            school_address=school.address if school else None,
            school_logo_path=school.logo_storage_path if school else None,
            student_name=student_name,
            admission_number=student.admission_number if student else "",
            term_name=term.name if term else "Term",
            invoice_number=inv.invoice_number,
            total_due=inv.total_due,
            amount_paid=inv.amount_paid,
            balance_due=inv.balance_due,
            items=items_data,
            payments=payments_data,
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
    finally:
        reset_tenant_scope(tokens)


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
        school = await db.scalar(
            select(School).where(
                School.id == tok.school_id,
                School.is_active.is_(True),
                School.deleted_at.is_(None),
            )
        )
        if school is None:
            raise ValidationException(
                "This school portal is currently inactive. Please contact the school bursar."
            )
        request_host = get_request_host(request)
        host_school_id, _ = await resolve_host_school_id(db, request_host)
        if host_school_id is not None and host_school_id != school.id:
            raise ValidationException("This payment session belongs to a different school.")
        if req.school_slug and req.school_slug.strip():
            clean_slug = req.school_slug.strip().lower()
            if clean_slug not in {school.slug.lower(), school.official_code.lower()}:
                raise ValidationException("This payment session belongs to a different school.")
        validated_callback_url = await _validate_callback_url(db, school, req.callback_url)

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
                callback_url=validated_callback_url,
                selected_item_ids=req.selected_item_ids,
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
        host_school_id, _ = await resolve_host_school_id(db, get_request_host(request))
        if host_school_id is not None and host_school_id != payment.school_id:
            raise ValidationException(
                "We couldn't find a payment matching that reference on this school portal."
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
