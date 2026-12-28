"""Guardian directory and profile routes."""

from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_authenticated_user, get_tenant_db
from app.core.permissions import require_permission
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import Page, SuccessResponse
from app.modules.identity.models import User
from app.modules.students import attendance_services
from app.modules.students.schemas import (
    AttendanceRecordResponse,
    AttendanceSummaryResponse,
    AttendanceSummaryUpdateRequest,
)

router = APIRouter()

student_permissions = [Depends(require_permission("students:register"))]
status_permissions = [Depends(require_permission("students:status"))]
bulk_import_permissions = [Depends(require_permission("students:bulk_import"))]


def _school_id(current_user: User) -> UUID:
    if current_user.school_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is not linked to an active school. Please contact your school administrator.",
        )
    return current_user.school_id


def _audit_context(request: Request, current_user: User) -> AuditContext:
    client_ip = request.client.host if request.client else "0.0.0.0"
    return AuditContext(
        school_id=_school_id(current_user),
        actor_id=current_user.id,
        actor_ip=client_ip,
    )



@router.get(
    "/enrollments/{enrollment_id}/attendance",
    response_model=SuccessResponse[Page[AttendanceRecordResponse]],
)
async def list_enrollment_attendance(
    enrollment_id: UUID,
    academic_term_id: UUID | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await attendance_services.list_enrollment_attendance(
        db,
        _school_id(current_user),
        enrollment_id,
        current_user,
        academic_term_id=academic_term_id,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[Page[AttendanceRecordResponse]](
        data=Page(
            items=[AttendanceRecordResponse.model_validate(item) for item in items],
            meta=meta,
        )
    )


@router.get(
    "/enrollments/{enrollment_id}/attendance-summary",
    response_model=SuccessResponse[AttendanceSummaryResponse],
)
async def get_enrollment_attendance_summary(
    enrollment_id: UUID,
    academic_term_id: UUID = Query(...),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await attendance_services.get_enrollment_attendance_summary(
        db,
        _school_id(current_user),
        enrollment_id,
        academic_term_id,
        current_user,
    )
    return SuccessResponse[AttendanceSummaryResponse](
        data=AttendanceSummaryResponse.model_validate(summary)
    )


@router.patch(
    "/enrollments/{enrollment_id}/attendance-summary",
    response_model=SuccessResponse[AttendanceSummaryResponse],
)
async def update_enrollment_attendance_summary(
    enrollment_id: UUID,
    req: AttendanceSummaryUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await attendance_services.update_enrollment_attendance_summary(
        db,
        _school_id(current_user),
        enrollment_id,
        req,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[AttendanceSummaryResponse](
        data=AttendanceSummaryResponse.model_validate(summary)
    )


# --------------------------------------------------------------------------
# Student Medical Profile (Optional)
# --------------------------------------------------------------------------


