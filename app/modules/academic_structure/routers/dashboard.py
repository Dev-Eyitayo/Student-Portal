"""Dashboard and term readiness routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.modules.academic_structure import dashboard_services
from app.modules.academic_structure.schemas import (
    AdminDashboardResponse,
    DashboardAttentionItem,
    DashboardIssuesPageResponse,
    TeacherDashboardResponse,
)
from app.modules.common.schemas import SuccessResponse
from app.modules.identity.models import User

dashboard_router = APIRouter(prefix="/structure/dashboard", tags=["Dashboard & Term Readiness"])


@dashboard_router.get(
    "/admin",
    response_model=SuccessResponse[AdminDashboardResponse],
)
async def get_admin_dashboard(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await dashboard_services.get_admin_dashboard(
        db, require_school_id(current_user), current_user
    )
    return SuccessResponse[AdminDashboardResponse](data=AdminDashboardResponse.model_validate(data))


@dashboard_router.get(
    "/issues",
    response_model=SuccessResponse[DashboardIssuesPageResponse],
)
async def list_dashboard_issues(
    issue_type: str | None = Query(None, max_length=256),
    class_group_id: UUID | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await dashboard_services.list_dashboard_issues(
        db,
        require_school_id(current_user),
        current_user,
        issue_type=issue_type,
        class_group_id=class_group_id,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[DashboardIssuesPageResponse](
        data=DashboardIssuesPageResponse(
            items=[DashboardAttentionItem.model_validate(item) for item in items],
            meta=meta,
        )
    )


@dashboard_router.get(
    "/teacher",
    response_model=SuccessResponse[TeacherDashboardResponse],
)
async def get_teacher_dashboard(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await dashboard_services.get_teacher_dashboard(
        db, require_school_id(current_user), current_user
    )
    return SuccessResponse[TeacherDashboardResponse](
        data=TeacherDashboardResponse.model_validate(data)
    )
