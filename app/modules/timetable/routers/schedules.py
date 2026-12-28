"""Timetable schedule CRUD, generation, relaxation, and entry routes."""

from uuid import UUID

from celery.result import AsyncResult
from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.celery_app import celery_app
from app.core.dependencies import (
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import SuccessResponse
from app.modules.identity.models import User
from app.modules.timetable import services
from app.modules.timetable.schemas import (
    ApplyRelaxationRequest,
    RelaxationSuggestion,
    TimetableCreateRequest,
    TimetableEntryMoveValidateRequest,
    TimetableEntryMoveValidateResponse,
    TimetableEntryUpdateRequest,
    TimetableGenerateResponse,
    TimetableJobStatusResponse,
    TimetableResponse,
)
from app.modules.timetable.tasks import generate_timetable_task

router = APIRouter()


def _audit(current_user: User, request: Request) -> AuditContext:
    return AuditContext(
        actor_id=current_user.id,
        school_id=require_school_id(current_user),
        actor_ip=request.client.host if request.client else "unknown",
    )


# ---------------------------------------------------------------------------
# Bell Schedules
# ---------------------------------------------------------------------------



@router.get("/schedules", response_model=SuccessResponse[list[TimetableResponse]])
async def list_schedules(
    academic_term_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[list[TimetableResponse]](
        data=await services.list_timetables(db, require_school_id(current_user), academic_term_id)
    )


@router.post(
    "/schedules",
    response_model=SuccessResponse[TimetableResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def create_schedule(
    req: TimetableCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableResponse](
        data=await services.create_timetable(
            db, require_school_id(current_user), req, _audit(current_user, request)
        )
    )


@router.get("/schedules/{timetable_id}", response_model=SuccessResponse[TimetableResponse])
async def get_schedule(
    timetable_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableResponse](
        data=await services.get_timetable(db, require_school_id(current_user), timetable_id)
    )


@router.delete(
    "/schedules/{timetable_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_schedule(
    timetable_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_timetable(
        db, require_school_id(current_user), timetable_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


@router.post(
    "/schedules/{timetable_id}/generate",
    response_model=SuccessResponse[TimetableGenerateResponse],
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def generate_schedule(
    timetable_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    tt = await services._get_timetable_or_404(db, school_id, timetable_id)
    if celery_app.conf.task_always_eager:
        await services.run_timetable_generation(db, school_id, tt.id)
        task_id = f"eager-{tt.id}"
    else:
        tt.generation_status = "QUEUED"
        await db.commit()
        task = generate_timetable_task.delay(str(school_id), str(tt.id))
        tt.celery_task_id = task.id
        await db.commit()
        task_id = task.id

    return SuccessResponse[TimetableGenerateResponse](
        data=TimetableGenerateResponse(
            timetable_id=tt.id,
            task_id=task_id,
            generation_status=tt.generation_status,
        )
    )


@router.get(
    "/schedules/{timetable_id}/jobs/{task_id}",
    response_model=SuccessResponse[TimetableJobStatusResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def get_generation_job_status(
    timetable_id: UUID,
    task_id: str,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    tt = await services.get_timetable(db, require_school_id(current_user), timetable_id)
    async_res = AsyncResult(task_id, app=celery_app)
    return SuccessResponse[TimetableJobStatusResponse](
        data=TimetableJobStatusResponse(
            timetable_id=tt.id,
            task_id=task_id,
            state=async_res.state,
            generation_status=tt.generation_status,
            generation_summary=tt.generation_summary,
        )
    )


@router.get(
    "/schedules/{timetable_id}/relaxation-suggestions",
    response_model=SuccessResponse[list[RelaxationSuggestion]],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def get_relaxation_suggestions(
    timetable_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    tt = await services._get_timetable_or_404(db, school_id, timetable_id)
    suggestions = await services.build_relaxation_suggestions(db, school_id, tt)
    return SuccessResponse[list[RelaxationSuggestion]](data=suggestions)


@router.post(
    "/schedules/{timetable_id}/relaxation-suggestions/apply",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def apply_relaxation_suggestion(
    timetable_id: UUID,
    req: ApplyRelaxationRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    await services._get_timetable_or_404(db, school_id, timetable_id)
    result = await services.apply_relaxation(db, school_id, req, _audit(current_user, request))
    return SuccessResponse[dict](data=result)


@router.post(
    "/schedules/{timetable_id}/entries/{entry_id}/validate",
    response_model=SuccessResponse[TimetableEntryMoveValidateResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def validate_entry_move(
    timetable_id: UUID,
    entry_id: UUID,
    req: TimetableEntryMoveValidateRequest,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableEntryMoveValidateResponse](
        data=await services.validate_entry_move(
            db, require_school_id(current_user), timetable_id, entry_id, req
        )
    )


@router.patch(
    "/schedules/{timetable_id}/entries/{entry_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def update_entry(
    timetable_id: UUID,
    entry_id: UUID,
    req: TimetableEntryUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    entries = await services.update_timetable_entry(
        db,
        require_school_id(current_user),
        timetable_id,
        entry_id,
        req,
        _audit(current_user, request),
    )
    return SuccessResponse[dict](data={"updated_entry_ids": [str(e.id) for e in entries]})


@router.delete(
    "/schedules/{timetable_id}/entries/{entry_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_entry(
    timetable_id: UUID,
    entry_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_timetable_entry(
        db, require_school_id(current_user), timetable_id, entry_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


@router.post(
    "/schedules/{timetable_id}/publish",
    response_model=SuccessResponse[TimetableResponse],
    dependencies=[Depends(require_permission("timetable:publish"))],
)
async def publish_schedule(
    timetable_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableResponse](
        data=await services.publish_timetable(
            db,
            require_school_id(current_user),
            timetable_id,
            current_user,
            _audit(current_user, request),
        )
    )


@router.post(
    "/schedules/{timetable_id}/clone",
    response_model=SuccessResponse[TimetableResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def clone_schedule(
    timetable_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableResponse](
        data=await services.clone_timetable(
            db, require_school_id(current_user), timetable_id, _audit(current_user, request)
        )
    )


