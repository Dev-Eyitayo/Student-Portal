"""Staff invitation, bulk import, directory, profile, and lifecycle routes."""

import base64
import time
from pathlib import Path
from uuid import UUID

from celery.result import AsyncResult
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.core.dependencies import (
    get_current_authenticated_user,
    get_db,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission, user_has_permission
from app.core.security import get_client_ip
from app.modules.common.models import generate_uuid7
from app.modules.common.schemas import MessageResponse, SuccessResponse
from app.modules.identity import services
from app.modules.identity.bulk_import import MAX_STAFF_IMPORT_BYTES
from app.modules.identity.models import User
from app.modules.identity.routers.helpers import _parse_json_or_multipart
from app.modules.identity.schemas import (
    AcceptInvitationRequest,
    DeactivateUserResponse,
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
)
from app.modules.identity.tasks import (
    STAGING_KEY,
    STAGING_TTL_SECONDS,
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

    import app.modules.identity.router as _identity_router_mod

    try:
        client = _identity_router_mod.get_redis()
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
        _identity_router_mod.process_staff_bulk_import.apply_async(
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


