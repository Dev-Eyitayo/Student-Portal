"""Timetable grid views, exports, and AI assistant routes."""

from io import BytesIO
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_current_authenticated_user,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission, user_has_permission
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import SuccessResponse
from app.modules.identity.models import User
from app.modules.timetable import services
from app.modules.timetable.schemas import (
    AssistantActionPreview,
    AssistantParseRequest,
    TimetableGridResponse,
    TimetableMasterGridResponse,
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



async def _ensure_timetable_visible(
    db: AsyncSession, school_id: UUID, current_user: User, timetable_id: UUID
) -> None:
    if await user_has_permission(db, current_user, "timetable:manage"):
        return
    tt = await services.get_timetable(db, school_id, timetable_id)
    if tt.status != "PUBLISHED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This timetable is still a draft and cannot be viewed yet.",
        )


@router.get(
    "/schedules/{timetable_id}/class-groups/{class_group_id}",
    response_model=SuccessResponse[TimetableGridResponse],
)
async def get_class_group_timetable(
    timetable_id: UUID,
    class_group_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    await _ensure_timetable_visible(db, school_id, current_user, timetable_id)
    return SuccessResponse[TimetableGridResponse](
        data=await services.get_class_group_timetable(
            db, school_id, timetable_id, class_group_id
        )
    )


@router.get(
    "/schedules/{timetable_id}/teachers/me",
    response_model=SuccessResponse[TimetableGridResponse],
)
async def get_my_teacher_timetable(
    timetable_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    await _ensure_timetable_visible(db, school_id, current_user, timetable_id)
    return SuccessResponse[TimetableGridResponse](
        data=await services.get_teacher_timetable(
            db, school_id, timetable_id, current_user.id
        )
    )


@router.get(
    "/schedules/{timetable_id}/teachers/{teacher_id}",
    response_model=SuccessResponse[TimetableGridResponse],
)
async def get_teacher_timetable_by_id(
    timetable_id: UUID,
    teacher_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    if current_user.id != teacher_id:
        can_view = await user_has_permission(
            db, current_user, "timetable:manage"
        ) or await user_has_permission(db, current_user, "users:manage")
        if not can_view:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to view this teacher's timetable.",
            )
    return SuccessResponse[TimetableGridResponse](
        data=await services.get_teacher_timetable(
            db, require_school_id(current_user), timetable_id, teacher_id
        )
    )


@router.get(
    "/schedules/{timetable_id}/master",
    response_model=SuccessResponse[TimetableMasterGridResponse],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def get_master_timetable(
    timetable_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[TimetableMasterGridResponse](
        data=await services.get_master_timetable(db, require_school_id(current_user), timetable_id)
    )


@router.get("/schedules/{timetable_id}/export")
async def export_timetable(
    timetable_id: UUID,
    format: Literal["xlsx", "pdf", "docx"] = Query("xlsx"),
    scope: Literal["master", "class_group", "teacher"] = Query("master"),
    class_group_id: UUID | None = Query(None),
    teacher_id: UUID | None = Query(None),
    level_category: str | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    school_id = require_school_id(current_user)
    can_manage_timetable = await user_has_permission(db, current_user, "timetable:manage")
    if not can_manage_timetable:
        tt = await services.get_timetable(db, school_id, timetable_id)
        if tt.status != "PUBLISHED":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Draft timetables can only be exported by timetable managers.",
            )
    if scope == "master":
        if not can_manage_timetable:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You do not have permission to export the master timetable.",
            )
    elif scope == "teacher":
        effective_teacher_id = teacher_id or current_user.id
        if effective_teacher_id != current_user.id:
            can_view = can_manage_timetable or await user_has_permission(
                db, current_user, "users:manage"
            )
            if not can_view:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You do not have permission to export this teacher's timetable.",
                )
        teacher_id = effective_teacher_id

    file_bytes, filename, media_type = await services.export_timetable(
        db,
        school_id,
        timetable_id,
        export_format=format,
        scope=scope,
        class_group_id=class_group_id,
        teacher_id=teacher_id,
        level_category=level_category,
    )
    return StreamingResponse(
        BytesIO(file_bytes),
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---------------------------------------------------------------------------
# $0 Natural Language Constraint Assistant
# ---------------------------------------------------------------------------


@router.post(
    "/assistant/parse",
    response_model=SuccessResponse[AssistantActionPreview],
    dependencies=[Depends(require_permission("timetable:manage"))],
)
async def parse_nl_constraint(
    req: AssistantParseRequest,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    return SuccessResponse[AssistantActionPreview](
        data=await services.parse_natural_language_constraint(
            db, require_school_id(current_user), req.academic_session_id, req.prompt
        )
    )
