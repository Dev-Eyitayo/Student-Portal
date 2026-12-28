"""Class group, attendance, and subject assignment routes."""

from datetime import date
from uuid import UUID

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery_app import celery_app
from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.modules.academic_structure import services
from app.modules.academic_structure.schemas import (
    ClassGroupCreateRequest,
    ClassGroupListResponse,
    ClassGroupPromoteJobResponse,
    ClassGroupPromoteJobStatusResponse,
    ClassGroupPromoteRequest,
    ClassGroupResponse,
    ClassGroupUpdateRequest,
)
from app.modules.academic_structure.tasks import promote_class_group_task
from app.modules.common.schemas import MessageResponse, SuccessResponse
from app.modules.identity.models import User
from app.modules.students import attendance_services
from app.modules.students.schemas import (
    AttendanceSummaryResponse,
    ClassAttendanceMarkRequest,
    ClassAttendanceMarkResponse,
    ClassAttendanceRosterResponse,
    ClassAttendanceSummaryRow,
    ClassAttendanceSummaryUpdateRequest,
)
from app.modules.subjects import services as subjects_services
from app.modules.subjects.schemas import ClassGroupSubjectItem

class_groups_router = APIRouter(prefix="/structure/class-groups", tags=["Academic Structure"])

@class_groups_router.get(
    "",
    response_model=SuccessResponse[ClassGroupListResponse],
)
async def list_class_groups(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    session_id: UUID | None = Query(None),
    level_id: UUID | None = Query(None),
    department_id: UUID | None = Query(None),
    has_class_teacher: bool | None = Query(None),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta, summary = await services.list_class_groups(
        db,
        require_school_id(current_user),
        current_user,
        session_id=session_id,
        level_id=level_id,
        department_id=department_id,
        has_class_teacher=has_class_teacher,
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[ClassGroupListResponse](
        data=ClassGroupListResponse(items=items, meta=meta, summary=summary)
    )


@class_groups_router.post(
    "",
    response_model=SuccessResponse[ClassGroupResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_class_group(
    req: ClassGroupCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    class_group = await services.create_class_group(
        db,
        require_school_id(current_user),
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ClassGroupResponse](data=ClassGroupResponse.model_validate(class_group))


@class_groups_router.get(
    "/{class_group_id}",
    response_model=SuccessResponse[ClassGroupResponse],
)
async def get_class_group(
    class_group_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    class_group = await services.get_class_group(
        db, require_school_id(current_user), class_group_id, current_user
    )
    return SuccessResponse[ClassGroupResponse](data=ClassGroupResponse.model_validate(class_group))


@class_groups_router.patch(
    "/{class_group_id}",
    response_model=SuccessResponse[ClassGroupResponse],
)
async def update_class_group(
    class_group_id: UUID,
    req: ClassGroupUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    class_group = await services.update_class_group(
        db,
        require_school_id(current_user),
        class_group_id,
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ClassGroupResponse](data=ClassGroupResponse.model_validate(class_group))


@class_groups_router.post(
    "/{class_group_id}/promote",
    response_model=SuccessResponse[ClassGroupPromoteJobResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def promote_class_group(
    class_group_id: UUID,
    req: ClassGroupPromoteRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    # Fail fast on a missing class group or insufficient permission before queuing;
    # everything else (including the heavy per-student work) runs in the task.
    class_group = await services.get_promotable_class_group(
        db, school_id, class_group_id, current_user
    )

    if celery_app.conf.task_always_eager:
        result = await services.promote_class_group(
            db,
            school_id,
            class_group_id,
            req,
            current_user,
            build_audit_context(request, current_user),
        )
        class_group.promotion_status = "COMPLETED"
        class_group.promotion_summary = result.model_dump(mode="json")
        await db.commit()
        task_id = f"eager-{class_group.id}"
    else:
        client_ip = request.client.host if request.client else "0.0.0.0"
        class_group.promotion_status = "QUEUED"
        await db.commit()
        task = promote_class_group_task.delay(
            str(school_id),
            str(class_group_id),
            str(current_user.id),
            client_ip,
            req.model_dump(mode="json"),
        )
        class_group.promotion_task_id = task.id
        await db.commit()
        task_id = task.id

    return SuccessResponse[ClassGroupPromoteJobResponse](
        data=ClassGroupPromoteJobResponse(
            class_group_id=class_group.id,
            task_id=task_id,
            promotion_status=class_group.promotion_status,
        )
    )


@class_groups_router.get(
    "/{class_group_id}/jobs/{task_id}",
    response_model=SuccessResponse[ClassGroupPromoteJobStatusResponse],
)
async def get_promotion_job_status(
    class_group_id: UUID,
    task_id: str,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    class_group = await services.get_promotable_class_group(
        db, require_school_id(current_user), class_group_id, current_user
    )
    async_res = AsyncResult(task_id, app=celery_app)
    return SuccessResponse[ClassGroupPromoteJobStatusResponse](
        data=ClassGroupPromoteJobStatusResponse(
            class_group_id=class_group.id,
            task_id=task_id,
            state=async_res.state,
            promotion_status=class_group.promotion_status,
            promotion_summary=class_group.promotion_summary,
        )
    )


@class_groups_router.delete(
    "/{class_group_id}",
    response_model=SuccessResponse[MessageResponse],
)
async def retire_class_group(
    class_group_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_class_group(
        db,
        require_school_id(current_user),
        class_group_id,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The class group has been retired. Historical enrollment records that reference "
                "it remain available."
            )
        )
    )



@class_groups_router.get(
    "/{class_group_id}/attendance",
    response_model=SuccessResponse[ClassAttendanceRosterResponse],
)
async def get_class_attendance(
    class_group_id: UUID,
    academic_term_id: UUID = Query(...),
    attendance_date: date | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await attendance_services.get_class_attendance(
        db,
        require_school_id(current_user),
        class_group_id,
        academic_term_id,
        attendance_date,
        current_user,
    )
    return SuccessResponse[ClassAttendanceRosterResponse](
        data=ClassAttendanceRosterResponse.model_validate(result)
    )


@class_groups_router.get(
    "/{class_group_id}/attendance-summary",
    response_model=SuccessResponse[list[ClassAttendanceSummaryRow]],
)
async def get_class_attendance_summary(
    class_group_id: UUID,
    academic_term_id: UUID = Query(...),
    source: str | None = Query(None, max_length=16),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    rows = await attendance_services.get_class_attendance_summary(
        db,
        require_school_id(current_user),
        class_group_id,
        academic_term_id,
        current_user,
        source=source,
    )
    return SuccessResponse[list[ClassAttendanceSummaryRow]](
        data=[ClassAttendanceSummaryRow.model_validate(row) for row in rows]
    )



@class_groups_router.post(
    "/{class_group_id}/attendance",
    response_model=SuccessResponse[ClassAttendanceMarkResponse],
)
async def mark_class_attendance(
    class_group_id: UUID,
    req: ClassAttendanceMarkRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await attendance_services.mark_class_attendance(
        db,
        require_school_id(current_user),
        class_group_id,
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ClassAttendanceMarkResponse](data=result)


@class_groups_router.patch(
    "/{class_group_id}/attendance-summary",
    response_model=SuccessResponse[list[AttendanceSummaryResponse]],
)
async def update_class_attendance_summary(
    class_group_id: UUID,
    req: ClassAttendanceSummaryUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    summaries = await attendance_services.update_class_attendance_summary(
        db,
        require_school_id(current_user),
        class_group_id,
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[list[AttendanceSummaryResponse]](
        data=[AttendanceSummaryResponse.model_validate(item) for item in summaries]
    )


@class_groups_router.get(
    "/{class_group_id}/subjects",
    response_model=SuccessResponse[list[ClassGroupSubjectItem]],
)
async def list_class_group_subjects(
    class_group_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items = await subjects_services.list_class_group_subjects(
        db,
        require_school_id(current_user),
        class_group_id,
        current_user,
    )
    return SuccessResponse[list[ClassGroupSubjectItem]](data=items)


