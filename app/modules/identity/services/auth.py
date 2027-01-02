"""Authentication, JWT/refresh tokens, MFA, email verification, and password resets."""

import asyncio
import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.exceptions import (
    DomainException,
    ValidationException,
)
from app.core.rate_limit import (
    enforce_global_circuit_breaker,
    enforce_ip_and_subnet_limits,
    increment_window_counter,
    send_discord_security_alert,
)
from app.core.security import (
    build_otpauth_uri,
    consume_refresh_token,
    create_access_token,
    create_mfa_pending_token,
    create_refresh_token,
    decode_token,
    decrypt_mfa_secret,
    encrypt_mfa_secret,
    generate_recovery_codes,
    generate_totp_secret,
    hash_password,
    is_testing,
    is_token_revoked,
    revoke_access_token,
    verify_password,
    verify_totp_code,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import (
    User,
)
from app.modules.identity.schemas import (
    TokenResponse,
)
from app.modules.identity.services.helpers import _scope_audit_to_school

logger = logging.getLogger(__name__)


def _get_redis_client():
    import app.modules.identity.services as _identity_services

    return _identity_services.get_redis()


async def _enforce_login_rate_limit(client_ip: str | None, email: str) -> None:
    try:
        redis = _get_redis_client()
    except Exception:
        return

    email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
    try:
        fail_count = await redis.get(f"rl:login:fail:{email_hash}")
        if fail_count is not None and int(fail_count) >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed sign-in attempts for this account. Please wait 15 minutes or reset your password.",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    await enforce_ip_and_subnet_limits(
        redis,
        prefix="login",
        client_ip=client_ip,
        ip_limit=20,
        subnet_limit=60,
        window_seconds=900,
        detail_ip="Too many sign-in attempts from this network. Please wait 15 minutes and try again, or reset your password.",
        detail_subnet="Too many sign-in attempts from this shared network. If you're on school Wi-Fi, please wait 15 minutes and try again.",
        is_testing_env=is_testing,
    )


async def _record_login_failure(email: str) -> None:
    try:
        redis = _get_redis_client()
        email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
        key = f"rl:login:fail:{email_hash}"
        await increment_window_counter(redis, key, 900)
        global_fails = await increment_window_counter(redis, "rl:global:login_fail:300", 300)
        if global_fails > settings.GLOBAL_LOGIN_FAIL_ALERT_THRESHOLD_PER_5M:
            await send_discord_security_alert(
                "global:login_fail_spike",
                title="Platform-Wide Login Failure Spike Detected",
                description="Failed login attempts across the platform exceeded the 5-minute alert threshold.",
                fields={
                    "5m Failures": str(global_fails),
                    "Threshold": str(settings.GLOBAL_LOGIN_FAIL_ALERT_THRESHOLD_PER_5M),
                },
                severity="critical",
                redis=redis,
            )
    except Exception:
        pass


async def _clear_login_failures(email: str) -> None:
    try:
        redis = _get_redis_client()
        email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
        await redis.delete(f"rl:login:fail:{email_hash}")
    except Exception:
        pass


async def _enforce_school_register_rate_limit(client_ip: str | None) -> None:
    try:
        redis = _get_redis_client()
    except Exception:
        return

    await enforce_ip_and_subnet_limits(
        redis,
        prefix="school_reg",
        client_ip=client_ip,
        ip_limit=10,
        subnet_limit=30,
        window_seconds=3600,
        detail_ip="Too many school registration attempts from this network. Please wait an hour and try again, or contact support if you need help.",
        detail_subnet="Too many school registration attempts from this shared network. Please wait an hour and try again, or contact support if you need help.",
        is_testing_env=is_testing,
    )
    await enforce_global_circuit_breaker(
        redis,
        feature="school_reg",
        limit=settings.GLOBAL_SCHOOL_REG_LIMIT_PER_HOUR,
        window_seconds=3600,
        alert_title="School Registration Spike — Circuit Breaker Tripped",
        alert_description="Platform-wide school registration attempts exceeded the hourly limit.",
        detail_message="School registration is experiencing high traffic right now. Please try again in a few minutes, or contact support if you need urgent help.",
        client_ip=client_ip,
        is_testing_env=is_testing,
    )


async def authenticate_user(
    db: AsyncSession, email: str, password: str, *, client_ip: str | None = None
) -> User:
    await _enforce_login_rate_limit(client_ip, email)
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile), selectinload(User.school))
        .where(User.email == email.lower().strip())
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or not await asyncio.to_thread(verify_password, password, user.password_hash):
        await _record_login_failure(email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The email or password you entered is incorrect. Please check your details and try again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is currently inactive. Please reach out to your school administrator for assistance.",
        )

    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school's account is currently suspended. Please contact your platform administrator.",
        )

    if settings.REQUIRE_EMAIL_VERIFICATION_ON_LOGIN and user.email_verified_at is None:
        raise DomainException(
            code="EMAIL_NOT_VERIFIED",
            message=(
                "Please verify your email address using the link we sent to your inbox "
                "before signing in."
            ),
            status_code=status.HTTP_403_FORBIDDEN,
        )

    await _clear_login_failures(email)
    user.last_login_at = datetime.now(UTC)
    await db.commit()
    return user


async def create_tokens_for_user(user: User, remember_me: bool = False) -> TokenResponse:
    extra_claims = {
        "school_id": str(user.school_id) if user.school_id else None,
        "role": user.role,
        "email": user.email,
    }
    access_token = create_access_token(
        subject=str(user.id),
        school_id=user.school_id,
        role=user.role,
        extra_claims=extra_claims,
    )
    refresh_delta = (
        timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS) if remember_me else timedelta(hours=12)
    )
    refresh_token = create_refresh_token(
        subject=str(user.id),
        school_id=user.school_id,
        expires_delta=refresh_delta,
        extra_claims={"rem": remember_me},
    )
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


async def refresh_user_tokens(db: AsyncSession, refresh_token: str) -> tuple[TokenResponse, bool]:
    try:
        payload = decode_token(refresh_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has expired. Please sign in again.",
        ) from None

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token provided. Please sign in again.",
        )

    # Atomically consume the refresh token jti before minting new tokens.
    # Distinguish explicit logout ('revoked') from replay of an already-rotated
    # refresh token ('rotated'), which triggers global session invalidation.
    jti = payload.get("jti")
    if jti:
        exp_ts = payload.get("exp")
        remaining = (
            max(int(exp_ts - datetime.now(UTC).timestamp()), 60)
            if exp_ts
            else (settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400)
        )
        consume_state = await consume_refresh_token(jti, expires_in_seconds=remaining)
        if consume_state == "revoked":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This session has been signed out. Please sign in again to continue.",
            )
        if consume_state == "rotated":
            reused_sub = payload.get("sub")
            if reused_sub:
                try:
                    reused_user = (
                        await db.execute(select(User).where(User.id == UUID(reused_sub)))
                    ).scalar_one_or_none()
                    if reused_user is not None:
                        reused_user.token_valid_after = datetime.now(UTC).replace(
                            microsecond=0
                        ) + timedelta(seconds=1)
                        await db.commit()
                except Exception:
                    await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session was invalidated for security because a rotated token was reused. Please sign in again.",
            )

    user_id_str = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid session data. Please sign in again.",
        )

    user_id = UUID(user_id_str)
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile), selectinload(User.school))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or user.deleted_at is not None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This user account is no longer active. Please contact your school administrator.",
        )

    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school's account is currently suspended. Please contact your platform administrator.",
        )

    # Check token_valid_after. JWT `iat` has whole-second precision, so the
    # database timestamp must be truncated to the same precision before
    # comparing; otherwise a token issued in the same second as an account
    # change is incorrectly rejected.
    token_iat = datetime.fromtimestamp(payload.get("iat", 0), tz=UTC)
    if user.token_valid_after.replace(microsecond=0) > token_iat:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has been invalidated because your security settings changed. Please sign in again.",
        )

    remember_me = bool(payload.get("rem", False))
    tokens = await create_tokens_for_user(user, remember_me=remember_me)
    return tokens, remember_me


async def change_my_password(
    db: AsyncSession,
    user: User,
    *,
    current_password: str,
    new_password: str,
) -> None:
    db_user = (await db.execute(select(User).where(User.id == user.id))).scalar_one()
    valid = await asyncio.to_thread(verify_password, current_password, db_user.password_hash)
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your current password is incorrect. Please check it and try again.",
        )
    db_user.password_hash = await asyncio.to_thread(hash_password, new_password)
    await db.commit()


async def _enforce_email_rate_limit(
    *,
    prefix: str,
    action_label: str,
    client_ip: str | None,
    email: str,
    cooldown_secs: int,
) -> None:
    try:
        redis = _get_redis_client()
    except Exception:
        return

    await enforce_ip_and_subnet_limits(
        redis,
        prefix=prefix,
        client_ip=client_ip,
        ip_limit=10,
        subnet_limit=30,
        window_seconds=900,
        detail_ip=f"Too many {action_label} requests from this network. Please wait 15 minutes and try again.",
        detail_subnet=f"Too many {action_label} requests from this shared network. Please wait 15 minutes and try again.",
        is_testing_env=is_testing,
    )

    await enforce_global_circuit_breaker(
        redis,
        feature="email_outbound",
        limit=settings.GLOBAL_EMAIL_TRIGGER_LIMIT_PER_HOUR,
        window_seconds=3600,
        alert_title=f"Global {action_label.title()} Spike — Circuit Breaker Tripped",
        alert_description=f"Platform-wide {action_label} email requests exceeded the hourly circuit breaker.",
        detail_message=f"Our {action_label} service is experiencing unusually high traffic. Please try again in a few minutes.",
        client_ip=client_ip,
        is_testing_env=is_testing,
    )

    email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
    hour_key = f"rl:{prefix}:hour:{email_hash}"
    day_key = f"rl:{prefix}:day:{email_hash}"
    try:
        existing_hour = await redis.get(hour_key)
        if existing_hour is not None and int(existing_hour) >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many {action_label} requests for this email. Please wait an hour before trying again.",
            )
        existing_day = await redis.get(day_key)
        if existing_day is not None and int(existing_day) >= settings.PASSWORD_RESET_DAILY_LIMIT:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"You've reached today's limit for {action_label} requests. "
                    "Please check your spam folder for an earlier link, try again tomorrow, or contact your school administrator."
                ),
            )
    except HTTPException:
        raise
    except Exception:
        pass

    if cooldown_secs > 0:
        cooldown_key = f"rl:{prefix}:cooldown:{email_hash}"
        try:
            is_new = await redis.set(cooldown_key, "1", ex=cooldown_secs, nx=True)
            if not is_new:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=(
                        f"We recently received a {action_label} request for this email. "
                        "If an account exists, please check your inbox or spam folder, and wait a minute before requesting another."
                    ),
                )
        except HTTPException:
            raise
        except Exception:
            pass

    try:
        await increment_window_counter(redis, hour_key, 3600)
        day_count = await increment_window_counter(redis, day_key, 86400)
        if day_count == settings.PASSWORD_RESET_DAILY_LIMIT:
            await send_discord_security_alert(
                f"{prefix}:daily:{email_hash[:12]}",
                title=f"Daily {action_label.title()} Limit Reached",
                description=f"An account reached the 24-hour cap for {action_label} requests.",
                fields={
                    "Account Hash": email_hash[:12],
                    "24h Count": str(day_count),
                    "Latest IP": client_ip or "unknown",
                },
                severity="warning",
                redis=redis,
            )
    except Exception:
        pass


async def _enforce_forgot_password_rate_limit(client_ip: str | None, email: str) -> None:
    await _enforce_email_rate_limit(
        prefix="pwd_reset",
        action_label="password reset",
        client_ip=client_ip,
        email=email,
        cooldown_secs=settings.PASSWORD_RESET_COOLDOWN_SECONDS,
    )


async def _enforce_reset_verify_rate_limit(
    client_ip: str | None, prefix: str = "pwd_reset_verify"
) -> None:
    try:
        redis = _get_redis_client()
    except Exception:
        return
    await enforce_ip_and_subnet_limits(
        redis,
        prefix=prefix,
        client_ip=client_ip,
        ip_limit=20,
        subnet_limit=60,
        window_seconds=60,
        detail_ip="Too many verification attempts. Please wait a minute and try again.",
        detail_subnet="Too many verification attempts from this shared network. Please wait a minute and try again.",
        is_testing_env=is_testing,
    )


async def request_password_reset(
    db: AsyncSession,
    email: str,
    client_ip: str | None = None,
) -> None:
    normalized_email = email.strip().lower()
    await _enforce_forgot_password_rate_limit(client_ip, normalized_email)

    stmt = select(User).where(func.lower(User.email) == normalized_email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    # Anti-enumeration & timing safety:
    # If user does not exist, user is deleted, or user is inactive:
    # Do not generate token or send email, perform constant-time dummy op and return.
    if not user or user.deleted_at is not None or not user.is_active:
        secrets.token_urlsafe(32)
        hashlib.sha256(b"dummy_timing_mitigation_token").hexdigest()
        return

    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    ttl_seconds = settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES * 60

    try:
        redis = _get_redis_client()
        user_key = f"pwd_reset:user:{user.id}"
        old_token_hash = await redis.get(user_key)
        if old_token_hash:
            await redis.delete(f"pwd_reset:token:{old_token_hash}")

        token_key = f"pwd_reset:token:{token_hash}"
        await redis.set(token_key, str(user.id), ex=ttl_seconds)
        await redis.set(user_key, token_hash, ex=ttl_seconds)
    except Exception:
        logger.exception("Failed to persist password reset token in Redis for user %s", user.id)
        return

    from app.modules.identity.tasks import send_password_reset_email

    send_password_reset_email.delay(user.email, user.first_name, raw_token)


async def verify_password_reset_token(token: str, client_ip: str | None = None) -> bool:
    await _enforce_reset_verify_rate_limit(client_ip)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    token_key = f"pwd_reset:token:{token_hash}"

    try:
        redis = _get_redis_client()
        user_id_str = await redis.get(token_key)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        )

    return True


async def _atomic_consume_redis_token(redis: Any, token_key: str) -> str | None:
    try:
        return await redis.getdel(token_key)
    except Exception:
        lua_script = """
        local val = redis.call('GET', KEYS[1])
        if val then
            redis.call('DEL', KEYS[1])
        end
        return val
        """
        try:
            return await redis.eval(lua_script, 1, token_key)
        except Exception:
            return None


async def _atomic_consume_reset_token(redis: Any, token_hash: str) -> str | None:
    return await _atomic_consume_redis_token(redis, f"pwd_reset:token:{token_hash}")


async def issue_email_verification(user: User, school_name: str) -> None:
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    ttl_seconds = settings.EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS * 3600

    try:
        redis = _get_redis_client()
        user_key = f"email_verify:user:{user.id}"
        old_token_hash = await redis.get(user_key)
        pipe = redis.pipeline()
        if old_token_hash:
            pipe.delete(f"email_verify:token:{old_token_hash}")
        pipe.set(f"email_verify:token:{token_hash}", str(user.id), ex=ttl_seconds)
        pipe.set(user_key, token_hash, ex=ttl_seconds)
        await pipe.execute()
    except Exception:
        logger.exception("Failed to persist email verification token in Redis for user %s", user.id)
        return

    try:
        from app.modules.identity.tasks import send_email_verification_email

        send_email_verification_email.delay(user.email, user.first_name, school_name, raw_token)
    except Exception:
        logger.exception("Failed to enqueue email verification task for user %s", user.id)


async def resend_email_verification(
    db: AsyncSession,
    email: str,
    client_ip: str | None = None,
) -> None:
    normalized_email = email.strip().lower()
    await _enforce_email_rate_limit(
        prefix="email_verify",
        action_label="email verification",
        client_ip=client_ip,
        email=normalized_email,
        cooldown_secs=settings.PASSWORD_RESET_COOLDOWN_SECONDS,
    )

    stmt = (
        select(User)
        .options(selectinload(User.school))
        .where(func.lower(User.email) == normalized_email)
    )
    user = (await db.execute(stmt)).scalar_one_or_none()

    if (
        not user
        or user.deleted_at is not None
        or not user.is_active
        or user.email_verified_at is not None
    ):
        secrets.token_urlsafe(32)
        hashlib.sha256(b"dummy_timing_mitigation_token").hexdigest()
        return

    school_name = user.school.name if user.school else settings.APP_NAME
    await issue_email_verification(user, school_name)


async def verify_email_token(
    db: AsyncSession,
    token: str,
    client_ip: str | None = None,
) -> None:
    await _enforce_reset_verify_rate_limit(client_ip, prefix="email_verify_confirm")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    token_key = f"email_verify:token:{token_hash}"
    try:
        redis = _get_redis_client()
        user_id_str = await redis.get(token_key)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This verification link is invalid or has expired. Please request a new verification email."
        )

    try:
        user_id = UUID(user_id_str)
    except (ValueError, TypeError):
        raise ValidationException(
            "This verification link is invalid or has expired. Please request a new verification email."
        ) from None

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user or user.deleted_at is not None or not user.is_active:
        raise ValidationException("We could not find an active account for this verification link.")

    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        if user.school_id is not None:
            await _scope_audit_to_school(db, user.school_id)
            record_audit_log(
                db,
                AuditContext(
                    school_id=user.school_id,
                    actor_id=user.id,
                    actor_ip=client_ip or "0.0.0.0",
                ),
                action="EMAIL_VERIFIED",
                resource_type="User",
                resource_id=user.id,
                diff_payload={"after": {"email_verified_at": user.email_verified_at.isoformat()}},
            )
        await db.commit()

    try:
        redis = _get_redis_client()
        pipe = redis.pipeline()
        pipe.delete(token_key)
        pipe.delete(f"email_verify:user:{user.id}")
        await pipe.execute()
    except Exception:
        pass


async def complete_password_reset(
    db: AsyncSession,
    token: str,
    new_password: str,
    client_ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        redis = _get_redis_client()
        user_id_str = await _atomic_consume_reset_token(redis, token_hash)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        )

    try:
        user_id = UUID(user_id_str)
    except (ValueError, TypeError):
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        ) from None

    try:
        await redis.delete(f"pwd_reset:user:{user_id}")
    except Exception:
        pass

    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or not user.is_active or user.deleted_at is not None:
        raise ValidationException(
            "This account is not eligible for password reset. Please contact your administrator."
        )

    user.password_hash = await asyncio.to_thread(hash_password, new_password)
    user.token_valid_after = datetime.now(UTC)

    await db.flush()

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)

    record_audit_log(
        db,
        AuditContext(
            school_id=user.school_id,
            actor_id=user.id,
            actor_ip=client_ip or "0.0.0.0",
        ),
        action="PASSWORD_RESET_COMPLETED",
        resource_type="User",
        resource_id=user.id,
        diff_payload={
            "action": "PASSWORD_RESET_COMPLETED",
            "actor_ip": client_ip or "0.0.0.0",
            "user_agent": user_agent or "",
        },
    )

    await db.commit()

    from app.modules.identity.tasks import send_password_changed_alert_email

    send_password_changed_alert_email.delay(user.email, user.first_name)


# ---------------------------------------------------------------------------
# Legal Acceptance, Optional TOTP MFA, and School Data Archive Export
# ---------------------------------------------------------------------------

_in_memory_pending_mfa: dict[str, str] = {}
_in_memory_mfa_failures: dict[str, int] = {}
_in_memory_mfa_used_steps: set[str] = set()


async def record_user_legal_acceptance(
    db: AsyncSession,
    user: User,
    *,
    accept_terms: bool,
    terms_version: str | None = None,
    privacy_version: str | None = None,
    actor_ip: str | None = None,
) -> None:
    """Persists timestamped Terms & Privacy acceptance when confirmed."""
    if not accept_terms:
        return
    resolved_terms = (
        terms_version.strip()
        if terms_version and terms_version.strip() == settings.CURRENT_TERMS_VERSION
        else settings.CURRENT_TERMS_VERSION
    )
    resolved_privacy = (
        privacy_version.strip()
        if privacy_version and privacy_version.strip() == settings.CURRENT_PRIVACY_VERSION
        else settings.CURRENT_PRIVACY_VERSION
    )
    already_same = (
        user.terms_accepted_at is not None
        and user.terms_version == resolved_terms
        and user.privacy_version == resolved_privacy
    )
    if already_same:
        return

    user.terms_accepted_at = datetime.now(UTC)
    user.terms_version = resolved_terms
    user.privacy_version = resolved_privacy

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            AuditContext(
                school_id=user.school_id,
                actor_id=user.id,
                actor_ip=actor_ip or "0.0.0.0",
            ),
            action="LEGAL_TERMS_ACCEPTED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={
                "terms_version": resolved_terms,
                "privacy_version": resolved_privacy,
            },
        )
    await db.commit()


async def _store_pending_mfa_secret(user_id: UUID, encrypted_secret: str) -> None:
    key = f"mfa:pending:{user_id}"
    _in_memory_pending_mfa[str(user_id)] = encrypted_secret
    if is_testing:
        return
    try:
        client = _get_redis_client()
        await client.set(key, encrypted_secret, ex=600)
    except Exception:
        logger.warning("Redis unavailable storing pending MFA secret; using memory fallback")


async def _get_pending_mfa_secret(user_id: UUID) -> str | None:
    if not is_testing:
        try:
            client = _get_redis_client()
            val = await client.get(f"mfa:pending:{user_id}")
            if val:
                return val.decode("utf-8") if isinstance(val, bytes) else str(val)
        except Exception:
            logger.debug("Redis unavailable reading pending MFA secret", exc_info=True)
    return _in_memory_pending_mfa.get(str(user_id))


async def _clear_pending_mfa_secret(user_id: UUID) -> None:
    _in_memory_pending_mfa.pop(str(user_id), None)
    if is_testing:
        return
    try:
        client = _get_redis_client()
        await client.delete(f"mfa:pending:{user_id}")
    except Exception:
        pass


async def _claim_totp_step(user_id: UUID, step: int) -> bool:
    """Prevents replay of a 6-digit TOTP code within the same 30s time step."""
    marker = f"{user_id}:{step}"
    if marker in _in_memory_mfa_used_steps:
        return False
    if not is_testing:
        try:
            client = _get_redis_client()
            claimed = await client.set(f"mfa:used:{marker}", "1", ex=90, nx=True)
            if not claimed:
                return False
        except Exception:
            logger.debug("Redis unavailable checking TOTP replay", exc_info=True)
    _in_memory_mfa_used_steps.add(marker)
    return True


async def _enforce_mfa_rate_limit(user_id: UUID) -> None:
    key = f"mfa:fail:{user_id}"
    if not is_testing:
        try:
            client = _get_redis_client()
            count = await client.get(key)
            if count and int(count) >= 5:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many incorrect verification codes. Please wait 5 minutes and try again.",
                )
            return
        except HTTPException:
            raise
        except Exception:
            pass
    if _in_memory_mfa_failures.get(str(user_id), 0) >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect verification codes. Please wait 5 minutes and try again.",
        )


async def _record_mfa_failure(user_id: UUID) -> None:
    uid = str(user_id)
    _in_memory_mfa_failures[uid] = _in_memory_mfa_failures.get(uid, 0) + 1
    if is_testing:
        return
    try:
        client = _get_redis_client()
        pipe = client.pipeline()
        pipe.incr(f"mfa:fail:{user_id}")
        pipe.expire(f"mfa:fail:{user_id}", 300)
        await pipe.execute()
    except Exception:
        pass


async def _clear_mfa_failures(user_id: UUID) -> None:
    _in_memory_mfa_failures.pop(str(user_id), None)
    if is_testing:
        return
    try:
        client = _get_redis_client()
        await client.delete(f"mfa:fail:{user_id}")
    except Exception:
        pass


async def _verify_user_totp_or_recovery(user: User, code: str) -> tuple[bool, bool]:
    """
    Verifies a 6-digit TOTP code or a single-use recovery code.
    Returns (valid, used_recovery_code).
    """
    if user.mfa_secret:
        secret = decrypt_mfa_secret(user.mfa_secret)
        matched_step = verify_totp_code(secret, code)
        if matched_step is not None:
            if not await _claim_totp_step(user.id, matched_step):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="That verification code was already used. Please wait for the next 6-digit code in your authenticator app.",
                )
            return True, False

    normalized = code.strip().upper()
    if user.mfa_recovery_codes:
        remaining: list[str] = []
        matched = False
        for hashed_code in user.mfa_recovery_codes:
            if not matched and await asyncio.to_thread(verify_password, normalized, hashed_code):
                matched = True
            else:
                remaining.append(hashed_code)
        if matched:
            user.mfa_recovery_codes = remaining
            return True, True

    return False, False


async def setup_user_mfa(user: User) -> tuple[str, str]:
    """Starts optional TOTP MFA setup for any authenticated user."""
    secret = generate_totp_secret()
    await _store_pending_mfa_secret(user.id, encrypt_mfa_secret(secret))
    otpauth_uri = build_otpauth_uri(secret=secret, account_email=user.email)
    return secret, otpauth_uri


async def verify_and_enable_user_mfa(
    db: AsyncSession,
    user: User,
    *,
    code: str,
    audit: AuditContext | None = None,
) -> list[str]:
    await _enforce_mfa_rate_limit(user.id)
    pending_encrypted = await _get_pending_mfa_secret(user.id)
    if not pending_encrypted:
        raise ValidationException(
            "Your MFA setup session has expired. Please start authenticator setup again."
        )
    secret = decrypt_mfa_secret(pending_encrypted)
    matched_step = verify_totp_code(secret, code)
    if matched_step is None:
        await _record_mfa_failure(user.id)
        raise ValidationException(
            "That 6-digit code didn't match your authenticator app. Please check your device time and try again."
        )
    if not await _claim_totp_step(user.id, matched_step):
        raise ValidationException(
            "That code was already used. Please wait for the next 6-digit code."
        )

    await _clear_mfa_failures(user.id)
    recovery_codes = generate_recovery_codes(8)
    hashed_codes = [await asyncio.to_thread(hash_password, c) for c in recovery_codes]

    user.mfa_secret = encrypt_mfa_secret(secret)
    user.mfa_recovery_codes = hashed_codes
    user.is_mfa_enabled = True
    await _clear_pending_mfa_secret(user.id)

    if user.school_id is not None and audit is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            audit,
            action="MFA_ENABLED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={"is_mfa_enabled": True},
        )
    await db.commit()
    return recovery_codes


async def disable_user_mfa(
    db: AsyncSession,
    user: User,
    *,
    password: str,
    code: str,
    audit: AuditContext | None = None,
) -> None:
    await _enforce_mfa_rate_limit(user.id)
    locked_res = await db.execute(select(User).where(User.id == user.id).with_for_update())
    locked_user = locked_res.scalar_one()
    if not locked_user.is_mfa_enabled:
        raise ValidationException(
            "Two-factor authentication is not currently enabled on your account."
        )
    if not await asyncio.to_thread(verify_password, password, locked_user.password_hash):
        await _record_mfa_failure(locked_user.id)
        raise ValidationException("Your current password is incorrect.")

    valid, _ = await _verify_user_totp_or_recovery(locked_user, code)
    if not valid:
        await _record_mfa_failure(locked_user.id)
        raise ValidationException("The verification or recovery code is invalid.")

    await _clear_mfa_failures(locked_user.id)
    locked_user.is_mfa_enabled = False
    locked_user.mfa_secret = None
    locked_user.mfa_recovery_codes = None

    if locked_user.school_id is not None and audit is not None:
        await _scope_audit_to_school(db, locked_user.school_id)
        record_audit_log(
            db,
            audit,
            action="MFA_DISABLED",
            resource_type="User",
            resource_id=locked_user.id,
            diff_payload={"is_mfa_enabled": False},
        )
    await db.commit()


async def complete_mfa_login_challenge(
    db: AsyncSession,
    *,
    mfa_token: str,
    code: str,
    remember_me: bool | None = None,
    actor_ip: str | None = None,
    request_host: str | None = None,
    requested_school_slug: str | None = None,
) -> tuple[TokenResponse, bool]:
    try:
        payload = decode_token(mfa_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your verification session expired. Please sign in with your email and password again.",
        ) from None

    if payload.get("type") != "mfa_pending" or not payload.get("sub") or not payload.get("jti"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your verification session is invalid. Please sign in again.",
        )

    if await is_token_revoked(payload["jti"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This verification session has already been used. Please sign in again.",
        )

    user_id = UUID(payload["sub"])
    await _enforce_mfa_rate_limit(user_id)

    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id, User.is_active.is_(True), User.deleted_at.is_(None))
        .with_for_update()
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user or not user.is_mfa_enabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account could not complete two-factor verification.",
        )
    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school account is currently inactive. Please contact support.",
        )
    from app.modules.identity.services.domains import assert_school_portal_access

    await assert_school_portal_access(
        db,
        user=user,
        request_host=request_host,
        requested_school_slug=requested_school_slug,
    )
    iat_ts = payload.get("iat")
    if iat_ts is not None and user.token_valid_after:
        if datetime.fromtimestamp(iat_ts, tz=UTC) < user.token_valid_after.replace(microsecond=0):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session is no longer valid. Please sign in again.",
            )

    valid, used_recovery = await _verify_user_totp_or_recovery(user, code)
    if not valid:
        await _record_mfa_failure(user.id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="That verification code is invalid. Please check your authenticator app or use a recovery code.",
        )

    await _clear_mfa_failures(user.id)
    await revoke_access_token(payload["jti"], expires_in_seconds=300)
    user.last_login_at = datetime.now(UTC)
    effective_remember = (
        remember_me if remember_me is not None else bool(payload.get("remember_me", False))
    )

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            AuditContext(
                school_id=user.school_id,
                actor_id=user.id,
                actor_ip=actor_ip or "0.0.0.0",
            ),
            action="MFA_RECOVERY_CODE_USED" if used_recovery else "MFA_CHALLENGE_PASSED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={"used_recovery_code": used_recovery},
        )
    await db.commit()

    tokens = await create_tokens_for_user(user, remember_me=effective_remember)
    return tokens, effective_remember


def create_mfa_challenge_response(user: User, remember_me: bool = False) -> TokenResponse:
    return TokenResponse(
        access_token="",
        refresh_token="",
        token_type="bearer",
        expires_in=0,
        mfa_required=True,
        mfa_token=create_mfa_pending_token(str(user.id), remember_me=remember_me),
    )
