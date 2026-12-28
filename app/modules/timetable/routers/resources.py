"""Bell schedules, rooms, rules, sync groups, and teacher availability routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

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
    BellScheduleCreateRequest,
    BellScheduleResponse,
    BellScheduleSlotsReplaceRequest,
    BellScheduleUpdateRequest,
    RoomCreateRequest,
    RoomResponse,
    RoomUpdateRequest,
    SubjectSchedulingRuleResponse,
    SubjectSchedulingRuleUpsertRequest,
    SyncGroupCreateRequest,
    SyncGroupResponse,
    SyncGroupUpdateRequest,
    TeacherAvailabilityResponse,
    TeacherAvailabilityUpsertRequest,
)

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



@router.get("/bell-schedules", response_model=SuccessResponse[list[BellScheduleResponse]])
async def list_bell_schedules(
    academic_session_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.list_bell_schedules(
        db, require_school_id(current_user), academic_session_id
    )
    return SuccessResponse[list[BellScheduleResponse]](data=data)


@router.post(
    "/bell-schedules",
    response_model=SuccessResponse[BellScheduleResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def create_bell_schedule(
    req: BellScheduleCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.create_bell_schedule(
        db, require_school_id(current_user), req, _audit(current_user, request)
    )
    return SuccessResponse[BellScheduleResponse](data=data)


@router.get("/bell-schedules/{schedule_id}", response_model=SuccessResponse[BellScheduleResponse])
async def get_bell_schedule(
    schedule_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.get_bell_schedule(db, require_school_id(current_user), schedule_id)
    return SuccessResponse[BellScheduleResponse](data=data)


@router.patch(
    "/bell-schedules/{schedule_id}",
    response_model=SuccessResponse[BellScheduleResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def update_bell_schedule(
    schedule_id: UUID,
    req: BellScheduleUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.update_bell_schedule(
        db, require_school_id(current_user), schedule_id, req, _audit(current_user, request)
    )
    return SuccessResponse[BellScheduleResponse](data=data)


@router.delete(
    "/bell-schedules/{schedule_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_bell_schedule(
    schedule_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_bell_schedule(
        db, require_school_id(current_user), schedule_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


@router.put(
    "/bell-schedules/{schedule_id}/slots",
    response_model=SuccessResponse[BellScheduleResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def replace_bell_schedule_slots(
    schedule_id: UUID,
    req: BellScheduleSlotsReplaceRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.replace_bell_schedule_slots(
        db, require_school_id(current_user), schedule_id, req, _audit(current_user, request)
    )
    return SuccessResponse[BellScheduleResponse](data=data)


# ---------------------------------------------------------------------------
# Shared Facilities / Rooms (Opt-in)
# ---------------------------------------------------------------------------


@router.get("/rooms", response_model=SuccessResponse[list[RoomResponse]])
async def list_rooms(
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[list[RoomResponse]](
        data=await services.list_rooms(db, require_school_id(current_user))
    )


@router.post(
    "/rooms",
    response_model=SuccessResponse[RoomResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def create_room(
    req: RoomCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[RoomResponse](
        data=await services.create_room(
            db, require_school_id(current_user), req, _audit(current_user, request)
        )
    )


@router.patch(
    "/rooms/{room_id}",
    response_model=SuccessResponse[RoomResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def update_room(
    room_id: UUID,
    req: RoomUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[RoomResponse](
        data=await services.update_room(
            db, require_school_id(current_user), room_id, req, _audit(current_user, request)
        )
    )


@router.delete(
    "/rooms/{room_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_room(
    room_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_room(
        db, require_school_id(current_user), room_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


# ---------------------------------------------------------------------------
# Rules, Sync Groups & Teacher Availabilities
# ---------------------------------------------------------------------------


@router.get("/rules", response_model=SuccessResponse[list[SubjectSchedulingRuleResponse]])
async def list_rules(
    academic_session_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[list[SubjectSchedulingRuleResponse]](
        data=await services.list_scheduling_rules(
            db, require_school_id(current_user), academic_session_id
        )
    )


@router.put(
    "/rules",
    response_model=SuccessResponse[SubjectSchedulingRuleResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def upsert_rule(
    req: SubjectSchedulingRuleUpsertRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[SubjectSchedulingRuleResponse](
        data=await services.upsert_scheduling_rule(
            db, require_school_id(current_user), req, _audit(current_user, request)
        )
    )


@router.delete(
    "/rules/{rule_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_rule(
    rule_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_scheduling_rule(
        db, require_school_id(current_user), rule_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


@router.get("/sync-groups", response_model=SuccessResponse[list[SyncGroupResponse]])
async def list_sync_groups(
    academic_session_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[list[SyncGroupResponse]](
        data=await services.list_sync_groups(
            db, require_school_id(current_user), academic_session_id
        )
    )


@router.post(
    "/sync-groups",
    response_model=SuccessResponse[SyncGroupResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def create_sync_group(
    req: SyncGroupCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[SyncGroupResponse](
        data=await services.create_sync_group(
            db, require_school_id(current_user), req, _audit(current_user, request)
        )
    )


@router.patch(
    "/sync-groups/{sync_group_id}",
    response_model=SuccessResponse[SyncGroupResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def update_sync_group(
    sync_group_id: UUID,
    req: SyncGroupUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[SyncGroupResponse](
        data=await services.update_sync_group(
            db, require_school_id(current_user), sync_group_id, req, _audit(current_user, request)
        )
    )


@router.delete(
    "/sync-groups/{sync_group_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def delete_sync_group(
    sync_group_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_sync_group(
        db, require_school_id(current_user), sync_group_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


@router.get(
    "/teacher-availabilities", response_model=SuccessResponse[list[TeacherAvailabilityResponse]]
)
async def list_teacher_availabilities(
    academic_session_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[list[TeacherAvailabilityResponse]](
        data=await services.list_teacher_availabilities(
            db, require_school_id(current_user), academic_session_id
        )
    )


@router.put(
    "/teacher-availabilities",
    response_model=SuccessResponse[TeacherAvailabilityResponse],
    dependencies=[Depends(require_permission("teachers:assign"))],
)
async def upsert_teacher_availability(
    req: TeacherAvailabilityUpsertRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TeacherAvailabilityResponse](
        data=await services.upsert_teacher_availability(
            db, require_school_id(current_user), req, _audit(current_user, request)
        )
    )


@router.delete(
    "/teacher-availabilities/{availability_id}",
    response_model=SuccessResponse[dict],
    dependencies=[Depends(require_permission("teachers:assign"))],
)
async def delete_teacher_availability(
    availability_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.delete_teacher_availability(
        db, require_school_id(current_user), availability_id, _audit(current_user, request)
    )
    return SuccessResponse[dict](data={"deleted": True})


# ---------------------------------------------------------------------------
# Schedules (Timetables), Async Generation, Manual Edits & Views
# ---------------------------------------------------------------------------


