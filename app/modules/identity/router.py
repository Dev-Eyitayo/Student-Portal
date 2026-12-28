import base64
import json
import time
from pathlib import Path
from uuid import UUID

from celery.result import AsyncResult
from fastapi import (
    APIRouter,
    Body,
    Cookie,
    Depends,
    File,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.datastructures import UploadFile as StarletteUploadFile

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_db,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission, user_has_permission
from app.core.redis import get_redis
from app.core.security import decode_access_token, get_client_ip, revoke_access_token
from app.core.storage import storage_service
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.models import generate_uuid7
from app.modules.common.schemas import MessageResponse, SuccessResponse
from app.modules.identity import services
from app.modules.identity.bulk_import import MAX_STAFF_IMPORT_BYTES
from app.modules.identity.models import User
from app.modules.identity.schemas import (
    AcceptInvitationRequest,
    AssignedClassGroupSummary,
    BrandingAssetType,
    ChangePasswordRequest,
    CreateSchoolRoleRequest,
    DeactivateUserResponse,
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
    OnboardingTemplateResponse,
    PermissionCatalogItemResponse,
    PermissionGrantRequest,
    RefreshTokenRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    ResetPasswordVerifyResponse,
    RolePermissionsResponse,
    SchoolArchiveExportResponse,
    SchoolConfigurationResponse,
    SchoolConfigurationUpdateRequest,
    SchoolCreateRequest,
    SchoolResponse,
    SchoolSetupResponse,
    SchoolSetupUpdateRequest,
    StaffBulkImportAcceptedResponse,
    StaffBulkImportStatusResponse,
    StaffDirectoryPageResponse,
    StaffDirectorySummary,
    StaffInviteRequest,
    StaffInviteResponse,
    StaffListItemResponse,
    StaffProfileDetailResponse,
    StaffUpdateRequest,
    StaffVerifyInviteResponse,
    TokenResponse,
    UpdateRolePermissionsRequest,
    UserPermissionGrantDetailResponse,
    UserPermissionGrantResponse,
    VerifyEmailRequest,
)
from app.modules.identity.tasks import (
    STAGING_KEY,
    STAGING_TTL_SECONDS,
    export_school_archive_task,
    process_staff_bulk_import,
)
from app.modules.subjects import services as subjects_services
from app.modules.subjects.schemas import (
    TeacherSubjectQualificationsResponse,
    TeacherSubjectQualificationsUpdateRequest,
)

router = APIRouter(prefix="/identity", tags=["Identity & Access Management"])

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


@router.post(
    "/schools",
    response_model=SuccessResponse[SchoolResponse],
    status_code=status.HTTP_201_CREATED,
)
async def register_school(
    req: SchoolCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """
    Onboards a new school tenant and establishes the initial school administrative user.
    """
    school, _ = await services.register_school_with_admin(db, req, _client_ip(request))
    return SuccessResponse[SchoolResponse](data=SchoolResponse.model_validate(school))


@router.get(
    "/onboarding/templates",
    response_model=SuccessResponse[list[OnboardingTemplateResponse]],
)
async def get_onboarding_templates():
    return SuccessResponse[list[OnboardingTemplateResponse]](
        data=services.get_onboarding_templates()
    )


@router.get(
    "/schools/{school_id}/setup",
    response_model=SuccessResponse[SchoolSetupResponse],
    dependencies=[Depends(require_permission("configuration:manage"))],
)
async def get_school_setup(
    school_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    if school_id != require_school_id(current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find this school's setup details. Please check that you're signed in to the right school.",
        )
    return SuccessResponse[SchoolSetupResponse](data=await services.get_school_setup(db, school_id))


async def _parse_json_or_multipart[TModel: BaseModel](
    request: Request,
    schema_cls: type[TModel],
    file_fields: tuple[str, ...],
) -> tuple[TModel, dict[str, tuple[str, bytes]]]:
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" not in content_type:
        try:
            body = await request.json()
            return schema_cls.model_validate(body), {}
        except ValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=exc.errors(),
            ) from exc
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Please send a valid JSON or multipart form request.",
            ) from None

    form = await request.form()
    payload_raw = form.get("payload")
    data: dict[str, object] = {}
    if isinstance(payload_raw, str) and payload_raw.strip():
        try:
            parsed = json.loads(payload_raw)
            if isinstance(parsed, dict):
                data.update(parsed)
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="The multipart payload field must contain valid JSON.",
            ) from None

    for key, value in form.multi_items():
        if key == "payload" or key in file_fields:
            continue
        if isinstance(value, str):
            data[key] = value

    uploads: dict[str, tuple[str, bytes]] = {}
    for field in file_fields:
        item = form.get(field)
        if isinstance(item, StarletteUploadFile) and item.filename:
            raw_bytes = await item.read()
            if raw_bytes:
                uploads[field] = (item.content_type or "", raw_bytes)

    try:
        return schema_cls.model_validate(data), uploads
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=exc.errors(),
        ) from exc


@router.patch(
    "/schools/{school_id}/setup",
    response_model=SuccessResponse[SchoolSetupResponse],
    dependencies=[Depends(require_permission("configuration:manage"))],
)
async def update_school_setup(
    school_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    if school_id != require_school_id(current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find this school's setup details. Please check that you're signed in to the right school.",
        )
    req, uploads = await _parse_json_or_multipart(
        request,
        SchoolSetupUpdateRequest,
        ("logo", "stamp", "principal_signature"),
    )
    branding_uploads: dict[BrandingAssetType, tuple[str, bytes]] = {}
    for asset_type in (
        BrandingAssetType.LOGO,
        BrandingAssetType.STAMP,
        BrandingAssetType.PRINCIPAL_SIGNATURE,
    ):
        if asset_type.value in uploads:
            branding_uploads[asset_type] = uploads[asset_type.value]
    result = await services.update_school_setup(
        db,
        school_id,
        req,
        build_audit_context(request, current_user),
        branding_uploads=branding_uploads or None,
    )
    return SuccessResponse[SchoolSetupResponse](data=result)


@router.get(
    "/schools/{school_id}/configuration",
    response_model=SuccessResponse[SchoolConfigurationResponse],
    dependencies=[Depends(require_permission("configuration:manage"))],
)
async def get_configuration(
    school_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    if school_id != require_school_id(current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find this school configuration. Please check that you're signed in to the right school.",
        )
    config = await services.get_school_configuration(db, school_id)
    return SuccessResponse[SchoolConfigurationResponse](
        data=SchoolConfigurationResponse.model_validate(config)
    )


@router.patch(
    "/schools/{school_id}/configuration",
    response_model=SuccessResponse[SchoolConfigurationResponse],
    dependencies=[Depends(require_permission("configuration:manage"))],
)
async def update_configuration(
    school_id: UUID,
    req: SchoolConfigurationUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    resolved_school_id = require_school_id(current_user)
    if school_id != resolved_school_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find this school configuration. Please check that you're signed in to the right school.",
        )
    audit = AuditContext(
        school_id=resolved_school_id,
        actor_id=current_user.id,
        actor_ip=_client_ip(request),
    )
    config = await services.update_school_configuration(db, school_id, req, current_user, audit)
    return SuccessResponse[SchoolConfigurationResponse](
        data=SchoolConfigurationResponse.model_validate(config)
    )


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


@router.post(
    "/staff/invite",
    response_model=SuccessResponse[StaffInviteResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("users:manage"))],
)
async def invite_staff(
    req: StaffInviteRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Generates a secure, 72-hour invitation token for onboarding a new teacher or staff member.
    """
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff invitation requires an active school context.",
        )
    invitation = await services.invite_staff_member(
        db, current_user.school_id, current_user.id, req, _client_ip(request)
    )
    return SuccessResponse[StaffInviteResponse](data=invitation)


@router.get("/staff/verify-invite", response_model=SuccessResponse[StaffVerifyInviteResponse])
async def verify_invite(
    token: str = Query(..., description="The 72-hour invitation token received by the teacher"),
    db: AsyncSession = Depends(get_db),
):
    """
    Verifies an invitation token and returns teacher details to the onboarding page.
    """
    invitation = await services.verify_staff_invitation(db, token)
    return SuccessResponse[StaffVerifyInviteResponse](data=invitation)


@router.post("/staff/accept-invitation", response_model=SuccessResponse[TokenResponse])
async def accept_invitation(
    req: AcceptInvitationRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """
    Completes teacher onboarding by setting their password, activating the account,
    and returning initial session tokens.
    """
    _, tokens = await services.accept_staff_invitation(db, req, _client_ip(request))
    _set_refresh_cookie(response, tokens.refresh_token, remember_me=False)
    return SuccessResponse[TokenResponse](data=tokens)


@router.post(
    "/staff/bulk-import",
    response_model=SuccessResponse[StaffBulkImportAcceptedResponse],
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("users:manage"))],
)
async def bulk_import_staff(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_authenticated_user),
):
    """
    Queues a CSV or Excel staff roster for asynchronous provisioning.
    """
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff import requires an active school context.",
        )

    filename = file.filename or ""
    suffix = Path(filename).suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload an Excel (.xlsx) or CSV (.csv) file.",
        )

    content = await file.read(MAX_STAFF_IMPORT_BYTES + 1)
    if len(content) > MAX_STAFF_IMPORT_BYTES:
        raise HTTPException(
            status_code=413,
            detail="This file is too large. Please upload a file smaller than 5 MB.",
        )
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This file is empty. Please add staff rows and upload again.",
        )

    job_id = str(generate_uuid7())
    staging_key = STAGING_KEY.format(school_id=current_user.school_id, job_id=job_id)

    try:
        client = get_redis()
        await client.set(
            staging_key,
            base64.b64encode(content).decode("ascii"),
            ex=STAGING_TTL_SECONDS,
        )
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=("We couldn't queue the staff import right now. Please try again in a moment."),
        ) from None

    try:
        process_staff_bulk_import.apply_async(
            args=[
                job_id,
                str(current_user.school_id),
                str(current_user.id),
                filename,
            ],
            task_id=job_id,
            queue="bulk_imports",
        )
    except Exception:
        try:
            await client.delete(staging_key)
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=("We couldn't start the staff import right now. Please try again in a moment."),
        ) from None

    return SuccessResponse[StaffBulkImportAcceptedResponse](
        data=StaffBulkImportAcceptedResponse(
            task_id=job_id,
            message=(
                "Your staff list has been queued for import. You can check its "
                "progress using the task ID."
            ),
        )
    )


@router.get(
    "/staff/bulk-import/{task_id}",
    response_model=SuccessResponse[StaffBulkImportStatusResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def get_bulk_import_status(
    task_id: str,
    current_user: User = Depends(get_current_authenticated_user),
):
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Staff import status requires an active school context.",
        )

    async_result = AsyncResult(task_id, app=celery_app)
    state = async_result.state
    result: dict[str, object] | None = None

    if async_result.successful():
        raw_result = async_result.result
        if isinstance(raw_result, dict):
            if raw_result.get("school_id") != str(current_user.school_id):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="This staff import task could not be found.",
                )
            result = {key: value for key, value in raw_result.items() if key != "school_id"}
        else:
            result = {"status": "completed"}
    elif state == "FAILURE":
        result = {
            "status": "failed",
            "message": (
                "The staff import could not be completed. Please try again or "
                "contact your platform administrator."
            ),
        }

    return SuccessResponse[StaffBulkImportStatusResponse](
        data=StaffBulkImportStatusResponse(
            task_id=task_id,
            state=state,
            result=result,
        )
    )


@router.post(
    "/users/{user_id}/permissions",
    response_model=SuccessResponse[UserPermissionGrantResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def grant_permission(
    user_id: UUID,
    req: PermissionGrantRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Grants a scoped permission to a user (e.g. HOD for Science, Form Master for SS1 O).
    """
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Permission delegation requires an active school context.",
        )
    grant = await services.grant_user_permission(
        db=db,
        school_id=current_user.school_id,
        granter_id=current_user.id,
        target_user_id=user_id,
        req=req,
        actor_ip=_client_ip(request),
    )
    return SuccessResponse[UserPermissionGrantResponse](data=grant)


@router.delete(
    "/users/{user_id}/permissions/{grant_id}",
    response_model=SuccessResponse[MessageResponse],
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def revoke_permission(
    user_id: UUID,
    grant_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Revokes a previously assigned scoped permission grant.
    """
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Permission management requires an active school context.",
        )
    await services.revoke_user_permission(
        db=db,
        school_id=current_user.school_id,
        target_user_id=user_id,
        grant_id=grant_id,
        actor_id=current_user.id,
        actor_ip=_client_ip(request),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="The permission grant has been successfully revoked.")
    )


@router.post(
    "/users/{user_id}/deactivate",
    response_model=SuccessResponse[DeactivateUserResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def deactivate_user(
    user_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Deactivates a user account, marks staff profile INACTIVE, and advances token_valid_after
    to invalidate all active sessions immediately.
    """
    if not current_user.school_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="User management requires an active school context.",
        )
    user = await services.deactivate_user(
        db, current_user.school_id, user_id, current_user.id, _client_ip(request)
    )
    return SuccessResponse[DeactivateUserResponse](
        data=DeactivateUserResponse(
            user_id=user.id,
            is_active=user.is_active,
            message=(
                f"The account for {user.first_name} {user.last_name} has been "
                "deactivated and signed out on all devices."
            ),
        )
    )


@router.post(
    "/users/{user_id}/reactivate",
    response_model=SuccessResponse[DeactivateUserResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def reactivate_user(
    user_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Reactivates a previously deactivated staff account in the caller's school."""
    user = await services.reactivate_user(
        db,
        require_school_id(current_user),
        user_id,
        current_user.id,
        _client_ip(request),
    )
    return SuccessResponse[DeactivateUserResponse](
        data=DeactivateUserResponse(
            user_id=user.id,
            is_active=user.is_active,
            message=(
                f"The account for {user.first_name} {user.last_name} has been reactivated. "
                "You can re-assign their classes or subjects whenever ready."
            ),
        )
    )


@router.post(
    "/users/{user_id}/send-password-reset",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def admin_send_password_reset(
    user_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Sends a password reset link to an active staff member in the caller's school."""
    user = await services.admin_send_password_reset(
        db,
        require_school_id(current_user),
        user_id,
        current_user.id,
        _client_ip(request),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=f"A password reset link has been sent to {user.email}.",
        )
    )


@router.get(
    "/users",
    response_model=SuccessResponse[StaffDirectoryPageResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def list_school_users(
    q: str | None = Query(None, max_length=128),
    role: str | None = Query(None, max_length=32),
    employment_status: str | None = Query(None, alias="status", max_length=32),
    specialization: str | None = Query(None, alias="department", max_length=128),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta, summary = await services.list_school_users(
        db,
        require_school_id(current_user),
        q=q,
        role=role,
        employment_status=employment_status,
        specialization=specialization,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[StaffDirectoryPageResponse](
        data=StaffDirectoryPageResponse(
            items=[StaffListItemResponse.model_validate(item) for item in items],
            meta=meta,
            summary=StaffDirectorySummary.model_validate(summary),
        )
    )


@router.get(
    "/users/{user_id}",
    response_model=SuccessResponse[StaffProfileDetailResponse],
)
async def get_school_user_profile(
    user_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    if current_user.id != user_id:
        if not await user_has_permission(db, current_user, "users:manage"):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to view this staff member's profile.",
            )
    detail = await services.get_staff_profile_detail(db, require_school_id(current_user), user_id)
    return SuccessResponse[StaffProfileDetailResponse](
        data=StaffProfileDetailResponse.model_validate(detail)
    )


@router.patch(
    "/users/{user_id}",
    response_model=SuccessResponse[StaffListItemResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def update_school_user(
    user_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    req, uploads = await _parse_json_or_multipart(request, StaffUpdateRequest, ("signature",))
    updated = await services.update_school_user(
        db,
        require_school_id(current_user),
        user_id,
        first_name=req.first_name,
        last_name=req.last_name,
        phone_number=req.phone_number,
        role=req.role,
        staff_id_number=req.staff_id_number,
        specialization=req.specialization,
        level_categories=req.level_categories,
        signature_upload=uploads.get("signature"),
        actor_id=current_user.id,
        actor_ip=_client_ip(request),
    )
    return SuccessResponse[StaffListItemResponse](
        data=StaffListItemResponse.model_validate(updated)
    )


@router.get(
    "/permissions",
    response_model=SuccessResponse[list[PermissionCatalogItemResponse]],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def list_permissions_catalog(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    perms = await services.list_permissions_catalog(db)
    return SuccessResponse[list[PermissionCatalogItemResponse]](
        data=[PermissionCatalogItemResponse.model_validate(p) for p in perms]
    )


@router.get(
    "/users/{user_id}/permissions",
    response_model=SuccessResponse[list[UserPermissionGrantDetailResponse]],
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def list_user_permission_grants(
    user_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    grants = await services.list_user_permission_grants(
        db, require_school_id(current_user), user_id
    )
    return SuccessResponse[list[UserPermissionGrantDetailResponse]](
        data=[UserPermissionGrantDetailResponse.model_validate(g) for g in grants]
    )


@router.get(
    "/users/{user_id}/subject-qualifications",
    response_model=SuccessResponse[TeacherSubjectQualificationsResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def get_user_subject_qualifications(
    user_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await subjects_services.get_teacher_subject_qualifications(
        db, require_school_id(current_user), user_id
    )
    return SuccessResponse[TeacherSubjectQualificationsResponse](data=result)


@router.put(
    "/users/{user_id}/subject-qualifications",
    response_model=SuccessResponse[TeacherSubjectQualificationsResponse],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def set_user_subject_qualifications(
    user_id: UUID,
    req: TeacherSubjectQualificationsUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await subjects_services.set_teacher_subject_qualifications(
        db,
        require_school_id(current_user),
        user_id,
        req.subject_ids,
        build_audit_context(request, current_user),
        level_categories=req.level_categories,
    )
    return SuccessResponse[TeacherSubjectQualificationsResponse](data=result)


@router.get(
    "/roles/permissions",
    response_model=SuccessResponse[list[RolePermissionsResponse]],
    dependencies=[Depends(require_permission("users:manage"))],
)
async def list_school_role_permissions(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items = await services.list_school_role_permissions(db, require_school_id(current_user))
    return SuccessResponse[list[RolePermissionsResponse]](
        data=[RolePermissionsResponse.model_validate(item) for item in items]
    )


@router.put(
    "/roles/{role}/permissions",
    response_model=SuccessResponse[RolePermissionsResponse],
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def update_school_role_permissions(
    role: str,
    req: UpdateRolePermissionsRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    item = await services.update_school_role_permissions(
        db,
        require_school_id(current_user),
        role,
        req.permission_codes,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[RolePermissionsResponse](
        data=RolePermissionsResponse.model_validate(item)
    )


@router.post(
    "/roles",
    status_code=status.HTTP_201_CREATED,
    response_model=SuccessResponse[RolePermissionsResponse],
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def create_school_role(
    req: CreateSchoolRoleRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    item = await services.create_school_role(
        db,
        require_school_id(current_user),
        req.name,
        req.description,
        req.permission_codes,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[RolePermissionsResponse](
        data=RolePermissionsResponse.model_validate(item)
    )


@router.delete(
    "/roles/{role}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("permissions:delegate"))],
)
async def delete_school_role(
    role: str,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_school_role(
        db,
        require_school_id(current_user),
        role,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="The custom role has been deleted.")
    )


@router.post(
    "/schools/{school_id}/export-archive",
    response_model=SuccessResponse[SchoolArchiveExportResponse],
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("configuration:manage"))],
)
async def request_school_archive_export(
    school_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    """
    Queues a background job that compiles the school's institutional records
    into a .zip archive and emails a 7-day download link to the requesting admin.
    """
    if school_id != require_school_id(current_user):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="We couldn't find this school's account. Please check that you're signed in to the right school.",
        )

    record_audit_log(
        db,
        build_audit_context(request, current_user),
        action="SCHOOL_ARCHIVE_EXPORT_REQUESTED",
        resource_type="School",
        resource_id=school_id,
        diff_payload={"recipient_email": current_user.email},
    )
    await db.commit()

    recipient_name = f"{current_user.first_name} {current_user.last_name}".strip()
    export_school_archive_task.delay(
        str(school_id),
        current_user.email,
        recipient_name,
    )
    return SuccessResponse[SchoolArchiveExportResponse](
        data=SchoolArchiveExportResponse(
            status="queued",
            recipient_email=current_user.email,
            message=f"We're preparing your school data archive and will email a download link to {current_user.email} shortly.",
        )
    )


@router.get("/schools/{school_id}/export-archive/download")
async def download_school_archive_export(
    school_id: UUID,
    request: Request,
    token: str = Query(..., description="Signed 7-day archive download token"),
    db: AsyncSession = Depends(get_db),
):
    """Streams a previously generated school data archive .zip using its signed link."""
    try:
        payload = decode_access_token(token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This archive download link has expired or is invalid. Please request a new export from Settings.",
        ) from None

    if payload.get("type") != "archive_download" or payload.get("school_id") != str(school_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This download link does not match your school.",
        )

    storage_path = str(payload.get("storage_path") or "")
    content = await storage_service.read_school_export_archive(storage_path)
    await services._scope_audit_to_school(db, school_id)
    record_audit_log(
        db,
        AuditContext(
            school_id=school_id,
            actor_id=None,
            actor_ip=_client_ip(request),
        ),
        action="SCHOOL_ARCHIVE_EXPORT_DOWNLOADED",
        resource_type="School",
        resource_id=school_id,
        diff_payload={"storage_path": storage_path},
    )
    await db.commit()
    return Response(
        content=content,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="olive-school-archive-{school_id}.zip"'
        },
    )
