"""Levels, departments, arms, templates, and rollover routes."""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission
from app.modules.academic_structure import services
from app.modules.academic_structure.schemas import (
    ArmCreateRequest,
    ArmResponse,
    ArmUpdateRequest,
    DepartmentCreateRequest,
    DepartmentResponse,
    DepartmentUpdateRequest,
    LevelCreateRequest,
    LevelResponse,
    LevelUpdateRequest,
    StructureTemplateApplyRequest,
    StructureTemplateApplyResponse,
)
from app.modules.common.schemas import MessageResponse, Page, SuccessResponse
from app.modules.identity.models import User
from app.modules.students import attendance_services
from app.modules.students.schemas import (
    AttendanceOverviewSummaryResponse,
)

router = APIRouter()

@router.get("/levels", response_model=SuccessResponse[Page[LevelResponse]])
async def list_levels(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_levels(
        db,
        require_school_id(current_user),
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[LevelResponse]](data=Page[LevelResponse](items=items, meta=meta))


@router.post(
    "/levels",
    response_model=SuccessResponse[LevelResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def create_level(
    req: LevelCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    level = await services.create_level(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[LevelResponse](data=LevelResponse.model_validate(level))


@router.get("/levels/{level_id}", response_model=SuccessResponse[LevelResponse])
async def get_level(
    level_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    level = await services.get_level(db, require_school_id(current_user), level_id)
    return SuccessResponse[LevelResponse](data=LevelResponse.model_validate(level))


@router.patch(
    "/levels/{level_id}",
    response_model=SuccessResponse[LevelResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def update_level(
    level_id: UUID,
    req: LevelUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    level = await services.update_level(
        db,
        require_school_id(current_user),
        level_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[LevelResponse](data=LevelResponse.model_validate(level))


@router.delete(
    "/levels/{level_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def retire_level(
    level_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_level(
        db,
        require_school_id(current_user),
        level_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The class level has been retired. Existing historical class records remain "
                "available."
            )
        )
    )


@router.get("/departments", response_model=SuccessResponse[Page[DepartmentResponse]])
async def list_departments(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_departments(
        db,
        require_school_id(current_user),
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[DepartmentResponse]](
        data=Page[DepartmentResponse](items=items, meta=meta)
    )


@router.post(
    "/departments",
    response_model=SuccessResponse[DepartmentResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def create_department(
    req: DepartmentCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    department = await services.create_department(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[DepartmentResponse](data=DepartmentResponse.model_validate(department))


@router.get(
    "/departments/{department_id}",
    response_model=SuccessResponse[DepartmentResponse],
)
async def get_department(
    department_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    department = await services.get_department(db, require_school_id(current_user), department_id)
    return SuccessResponse[DepartmentResponse](data=DepartmentResponse.model_validate(department))


@router.patch(
    "/departments/{department_id}",
    response_model=SuccessResponse[DepartmentResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def update_department(
    department_id: UUID,
    req: DepartmentUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    department = await services.update_department(
        db,
        require_school_id(current_user),
        department_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[DepartmentResponse](data=DepartmentResponse.model_validate(department))


@router.delete(
    "/departments/{department_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def retire_department(
    department_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_department(
        db,
        require_school_id(current_user),
        department_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The department has been retired. Existing historical class records remain "
                "available."
            )
        )
    )


@router.get("/arms", response_model=SuccessResponse[Page[ArmResponse]])
async def list_arms(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_arms(
        db,
        require_school_id(current_user),
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[ArmResponse]](data=Page[ArmResponse](items=items, meta=meta))


@router.post(
    "/arms",
    response_model=SuccessResponse[ArmResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def create_arm(
    req: ArmCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    arm = await services.create_arm(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ArmResponse](data=ArmResponse.model_validate(arm))


@router.get("/arms/{arm_id}", response_model=SuccessResponse[ArmResponse])
async def get_arm(
    arm_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    arm = await services.get_arm(db, require_school_id(current_user), arm_id)
    return SuccessResponse[ArmResponse](data=ArmResponse.model_validate(arm))


@router.patch(
    "/arms/{arm_id}",
    response_model=SuccessResponse[ArmResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def update_arm(
    arm_id: UUID,
    req: ArmUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    arm = await services.update_arm(
        db,
        require_school_id(current_user),
        arm_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ArmResponse](data=ArmResponse.model_validate(arm))


@router.delete(
    "/arms/{arm_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def retire_arm(
    arm_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_arm(
        db,
        require_school_id(current_user),
        arm_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The class arm has been retired. Existing historical class records remain "
                "available."
            )
        )
    )



@router.post(
    "/templates/apply",
    response_model=SuccessResponse[StructureTemplateApplyResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def apply_structure_template(
    req: StructureTemplateApplyRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.apply_structure_template(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[StructureTemplateApplyResponse](data=result)



@router.get(
    "/attendance/summary",
    response_model=SuccessResponse[AttendanceOverviewSummaryResponse],
)
async def get_attendance_overview_summary(
    academic_term_id: UUID = Query(...),
    target_date: date | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("structure:manage")),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await attendance_services.get_attendance_overview_summary(
        db,
        require_school_id(current_user),
        academic_term_id,
        target_date,
    )
    return SuccessResponse[AttendanceOverviewSummaryResponse](
        data=AttendanceOverviewSummaryResponse.model_validate(summary)
    )


