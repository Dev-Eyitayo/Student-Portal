"""Permissions catalog, user grants, and custom school role routes."""

import time
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Request,
    Response,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission
from app.core.security import get_client_ip
from app.modules.common.schemas import MessageResponse, SuccessResponse
from app.modules.identity import services
from app.modules.identity.models import User
from app.modules.identity.schemas import (
    CreateSchoolRoleRequest,
    PermissionCatalogItemResponse,
    PermissionGrantRequest,
    RolePermissionsResponse,
    UpdateRolePermissionsRequest,
    UserPermissionGrantDetailResponse,
    UserPermissionGrantResponse,
)
from app.modules.subjects import services as subjects_services
from app.modules.subjects.schemas import (
    TeacherSubjectQualificationsResponse,
    TeacherSubjectQualificationsUpdateRequest,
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


