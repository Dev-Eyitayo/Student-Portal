"""School registration, setup, configuration, branding, and archive export routes."""

import time
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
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
    require_school_id,
)
from app.core.permissions import require_permission
from app.core.security import decode_access_token, get_client_ip
from app.core.storage import storage_service
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.schemas import SuccessResponse
from app.modules.identity import services
from app.modules.identity.models import User
from app.modules.identity.routers.helpers import _parse_json_or_multipart
from app.modules.identity.schemas import (
    BrandingAssetType,
    OnboardingTemplateResponse,
    SchoolArchiveExportResponse,
    SchoolConfigurationResponse,
    SchoolConfigurationUpdateRequest,
    SchoolCreateRequest,
    SchoolResponse,
    SchoolSetupResponse,
    SchoolSetupUpdateRequest,
)
from app.modules.identity.tasks import (
    export_school_archive_task,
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
