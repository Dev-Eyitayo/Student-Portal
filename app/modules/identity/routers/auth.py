"""Authentication, MFA, token refresh, password reset, and profile routes."""

import time

from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_db,
    get_tenant_db,
)
from app.core.security import (
    decode_access_token,
    get_client_ip,
    get_request_host,
    revoke_access_token,
)
from app.modules.common.schemas import MessageResponse, SuccessResponse
from app.modules.identity import services
from app.modules.identity.models import User
from app.modules.identity.routers.helpers import _parse_json_or_multipart
from app.modules.identity.schemas import (
    AssignedClassGroupSummary,
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    LogoutRequest,
    MeResponse,
    MeUpdateRequest,
    MfaChallengeRequest,
    MfaDisableRequest,
    MfaSetupResponse,
    MfaVerifySetupRequest,
    MfaVerifySetupResponse,
    RefreshTokenRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    ResetPasswordVerifyResponse,
    TokenResponse,
    VerifyEmailRequest,
)

router = APIRouter()

settings = get_settings()

REFRESH_COOKIE_NAME = "refresh_token"
REFRESH_COOKIE_PATH = "/api/v1/identity"
REFRESH_COOKIE_SECURE = settings.ENVIRONMENT not in ("development", "testing", "test")


def _set_refresh_cookie(
    response: Response, refresh_token: str, *, remember_me: bool = False
) -> None:
    """Stores the refresh token in an HTTP-only cookie scoped to the identity API."""
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=(settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60) if remember_me else None,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=REFRESH_COOKIE_SECURE,
        samesite="lax",
    )


def _clear_refresh_cookie(response: Response) -> None:
    """Clears the HTTP-only refresh cookie using matching attributes."""
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=REFRESH_COOKIE_SECURE,
        samesite="lax",
    )


def _remaining_ttl(exp: float | None, fallback_seconds: int) -> int:
    if exp is None:
        return fallback_seconds
    return max(1, int(exp - time.time()))


def _client_ip(request: Request) -> str:
    return get_client_ip(request) or "0.0.0.0"


@router.post("/login", response_model=SuccessResponse[TokenResponse])
async def login(
    req: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Authenticates user credentials and issues access and refresh tokens,
    or returns an MFA challenge token when optional TOTP MFA is enabled.
    """
    client_ip = _client_ip(request)
    user = await services.authenticate_user(db, req.email, req.password, client_ip=client_ip)
    await services.assert_school_portal_access(
        db,
        user=user,
        request_host=get_request_host(request),
        requested_school_slug=req.school_slug,
    )
    await services.record_user_legal_acceptance(
        db,
        user,
        accept_terms=req.accept_terms,
        terms_version=req.terms_version,
        privacy_version=req.privacy_version,
        actor_ip=client_ip,
    )
    if user.is_mfa_enabled:
        return SuccessResponse[TokenResponse](
            data=services.create_mfa_challenge_response(user, remember_me=req.remember_me)
        )
    tokens = await services.create_tokens_for_user(user, remember_me=req.remember_me)
    _set_refresh_cookie(response, tokens.refresh_token, remember_me=req.remember_me)
    return SuccessResponse[TokenResponse](data=tokens)


@router.post("/mfa/challenge", response_model=SuccessResponse[TokenResponse])
async def mfa_challenge(
    req: MfaChallengeRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """Completes two-factor sign-in using a 6-digit TOTP or recovery code."""
    tokens, remember_me = await services.complete_mfa_login_challenge(
        db,
        mfa_token=req.mfa_token,
        code=req.code,
        remember_me=req.remember_me,
        actor_ip=_client_ip(request),
        request_host=get_request_host(request),
        requested_school_slug=req.school_slug,
    )
    _set_refresh_cookie(response, tokens.refresh_token, remember_me=remember_me)
    return SuccessResponse[TokenResponse](data=tokens)


@router.post("/mfa/setup", response_model=SuccessResponse[MfaSetupResponse])
async def mfa_setup(
    current_user: User = Depends(get_current_authenticated_user),
):
    """Starts optional TOTP authenticator setup for any signed-in user."""
    secret, otpauth_uri = await services.setup_user_mfa(current_user)
    return SuccessResponse[MfaSetupResponse](
        data=MfaSetupResponse(secret=secret, otpauth_uri=otpauth_uri)
    )


@router.post("/mfa/verify-setup", response_model=SuccessResponse[MfaVerifySetupResponse])
async def mfa_verify_setup(
    req: MfaVerifySetupRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Confirms TOTP setup with a 6-digit code and issues single-use recovery codes."""
    recovery_codes = await services.verify_and_enable_user_mfa(
        db,
        current_user,
        code=req.code,
        audit=build_audit_context(request, current_user)
        if current_user.school_id is not None
        else None,
    )
    return SuccessResponse[MfaVerifySetupResponse](
        data=MfaVerifySetupResponse(is_mfa_enabled=True, recovery_codes=recovery_codes)
    )


@router.post("/mfa/disable", response_model=SuccessResponse[MessageResponse])
async def mfa_disable(
    req: MfaDisableRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Disables optional TOTP MFA after verifying password and current code."""
    await services.disable_user_mfa(
        db,
        current_user,
        password=req.password,
        code=req.code,
        audit=build_audit_context(request, current_user)
        if current_user.school_id is not None
        else None,
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message="Two-factor authentication has been disabled for your account."
        )
    )


@router.post("/refresh", response_model=SuccessResponse[TokenResponse])
async def refresh_token(
    response: Response,
    req: RefreshTokenRequest | None = Body(default=None),
    refresh_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    db: AsyncSession = Depends(get_db),
):
    """
    Exchanges a valid refresh token (from HTTP-only cookie or request body)
    for a fresh access and refresh token pair.
    """
    raw_refresh = (req.refresh_token if req else None) or refresh_cookie
    if not raw_refresh:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has expired. Please sign in again.",
        )
    tokens, remember_me = await services.refresh_user_tokens(db, raw_refresh)
    _set_refresh_cookie(response, tokens.refresh_token, remember_me=remember_me)
    return SuccessResponse[TokenResponse](data=tokens)


@router.post(
    "/logout",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
)
async def logout(
    response: Response,
    req: LogoutRequest | None = Body(default=None),
    refresh_cookie: str | None = Cookie(default=None, alias=REFRESH_COOKIE_NAME),
    authorization: str | None = Header(default=None),
):
    """
    Revokes the current access token and the associated refresh token by adding
    their jti values to the revocation store for their remaining lifetimes.
    Supports cookie-only sign-out so offline logout retries can revoke and clear
    the HTTP-only refresh cookie even after the short-lived access token expires.
    """
    token = (
        authorization.removeprefix("Bearer ").strip()
        if authorization and authorization.lower().startswith("bearer ")
        else None
    )
    refresh_token = (req.refresh_token if req else None) or refresh_cookie
    if not token and not refresh_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Not authenticated.",
        )

    if token:
        try:
            payload = decode_access_token(token)
            jti = payload.get("jti")
            if jti:
                await revoke_access_token(
                    jti,
                    expires_in_seconds=_remaining_ttl(
                        payload.get("exp"), settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
                    ),
                )
        except Exception:
            # Even if access token decoding fails, a clean sign-out response is returned.
            pass
    if refresh_token:
        try:
            refresh_payload = decode_access_token(refresh_token)
            refresh_jti = refresh_payload.get("jti")
            if refresh_jti:
                await revoke_access_token(
                    refresh_jti,
                    expires_in_seconds=_remaining_ttl(
                        refresh_payload.get("exp"),
                        settings.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60,
                    ),
                )
        except Exception:
            # A malformed or already-expired refresh token does not block sign-out.
            pass

    _clear_refresh_cookie(response)
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="You have been successfully signed out.")
    )


@router.post(
    "/verify-email",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
)
async def verify_email(
    req: VerifyEmailRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Verify a newly registered user's email address from their magic link token."""
    await services.verify_email_token(db, req.token, _client_ip(request))
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="Your email address has been verified. You can now sign in.")
    )


@router.post(
    "/resend-verification",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
)
async def resend_verification(
    req: ResendVerificationRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Resend an email verification magic link without leaking account existence."""
    await services.resend_email_verification(db, req.email, _client_ip(request))
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message="If an unverified account exists for that email address, we've sent a new verification link."
        )
    )


@router.post(
    "/forgot-password",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
)
async def forgot_password(
    req: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Initiates a secure, single-use password reset flow.
    Always returns HTTP 200 with an identical message to prevent account enumeration.
    """
    await services.request_password_reset(db, req.email, _client_ip(request))
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message="If an account exists for that email address, we've sent password reset instructions."
        )
    )


@router.get(
    "/reset-password/verify",
    response_model=SuccessResponse[ResetPasswordVerifyResponse],
    status_code=status.HTTP_200_OK,
)
async def verify_reset_password_token(
    request: Request,
    token: str = Query(..., min_length=1, description="The password reset token to verify"),
):
    """
    Verifies that a password reset token exists and is valid without consuming it.
    Does not leak PII.
    """
    await services.verify_password_reset_token(token, _client_ip(request))
    return SuccessResponse[ResetPasswordVerifyResponse](
        data=ResetPasswordVerifyResponse(valid=True)
    )


@router.post(
    "/reset-password",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
)
async def reset_password(
    req: ResetPasswordRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Atomically consumes the single-use reset token, sets the new password,
    invalidates existing sessions, and clears any active refresh token cookie.
    """
    user_agent = request.headers.get("user-agent", "")
    await services.complete_password_reset(
        db,
        token=req.token,
        new_password=req.new_password,
        client_ip=_client_ip(request),
        user_agent=user_agent,
    )
    _clear_refresh_cookie(response)
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message="Your password has been reset. You can now sign in with your new password."
        )
    )


async def _build_me_response(db: AsyncSession, current_user: User) -> MeResponse:
    permissions = await services.get_user_effective_permissions(db, current_user)
    permission_scopes = await services.get_user_permission_scopes(db, current_user)
    school_name = current_user.school.name if current_user.school else None
    school_type = (
        current_user.school.school_type.value
        if current_user.school and hasattr(current_user.school.school_type, "value")
        else (current_user.school.school_type if current_user.school else None)
    )
    school_sector = (
        current_user.school.school_sector.value
        if current_user.school and hasattr(current_user.school.school_sector, "value")
        else (current_user.school.school_sector if current_user.school else None)
    )
    assigned_class_groups: list[AssignedClassGroupSummary] = []
    if current_user.school_id is not None:
        groups = await services.get_assigned_class_groups(
            db, current_user.school_id, current_user.id
        )
        assigned_class_groups = [
            AssignedClassGroupSummary.model_validate(group) for group in groups
        ]

    return MeResponse(
        id=current_user.id,
        school_id=current_user.school_id,
        school_name=school_name,
        school_type=school_type,
        school_sector=school_sector,
        email=current_user.email,
        first_name=current_user.first_name,
        last_name=current_user.last_name,
        phone_number=current_user.phone_number,
        role=current_user.role,
        is_active=current_user.is_active,
        email_verified_at=current_user.email_verified_at,
        is_mfa_enabled=current_user.is_mfa_enabled,
        terms_accepted_at=current_user.terms_accepted_at,
        terms_version=current_user.terms_version,
        privacy_version=current_user.privacy_version,
        staff_profile=current_user.staff_profile,
        permissions=permissions,
        permission_scopes=permission_scopes,
        assigned_class_groups=assigned_class_groups,
    )


@router.get("/me", response_model=SuccessResponse[MeResponse])
async def get_current_user_profile(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Returns the authenticated user's profile, linked school details, and effective permissions.
    """
    return SuccessResponse[MeResponse](data=await _build_me_response(db, current_user))


@router.patch("/me", response_model=SuccessResponse[MeResponse])
async def update_current_user_profile(
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    req, uploads = await _parse_json_or_multipart(request, MeUpdateRequest, ("signature",))
    updated = await services.update_my_profile(
        db,
        current_user,
        first_name=req.first_name,
        last_name=req.last_name,
        phone_number=req.phone_number,
        signature_upload=uploads.get("signature"),
    )
    return SuccessResponse[MeResponse](data=await _build_me_response(db, updated))


@router.post("/change-password", response_model=SuccessResponse[MessageResponse])
async def change_current_user_password(
    req: ChangePasswordRequest,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.change_my_password(
        db,
        current_user,
        current_password=req.current_password,
        new_password=req.new_password,
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="Your password has been updated.")
    )
