"""Student enrollment, electives, and attendance routes."""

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
from app.modules.students import attendance_services, services
from app.modules.students.schemas import (
    AttendanceRecordResponse,
    EnrollmentAttendanceMarkRequest,
    EnrollmentCreateRequest,
    EnrollmentElectivesUpdateRequest,
    EnrollmentResponse,
    EnrollmentSubjectsResponse,
    EnrollmentUpdateRequest,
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
    "/students/{student_id}/enrollments",
    response_model=SuccessResponse[Page[EnrollmentResponse]],
)
async def list_student_enrollments(
    student_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_student_enrollments(
        db,
        _school_id(current_user),
        student_id,
        current_user,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[Page[EnrollmentResponse]](
        data=Page[EnrollmentResponse](items=items, meta=meta)
    )


@router.post(
    "/students/{student_id}/enrollments",
    response_model=SuccessResponse[EnrollmentResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_enrollment(
    student_id: UUID,
    req: EnrollmentCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    # Authorization is resource-scoped in services.create_enrollment, not a router dependency.
    enrollment = await services.create_enrollment(
        db,
        _school_id(current_user),
        student_id,
        req,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[EnrollmentResponse](data=EnrollmentResponse.model_validate(enrollment))


@router.get(
    "/enrollments/{enrollment_id}",
    response_model=SuccessResponse[EnrollmentResponse],
)
async def get_enrollment(
    enrollment_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    enrollment = await services.get_enrollment(
        db,
        _school_id(current_user),
        enrollment_id,
        current_user,
    )
    return SuccessResponse[EnrollmentResponse](data=EnrollmentResponse.model_validate(enrollment))


@router.patch(
    "/enrollments/{enrollment_id}",
    response_model=SuccessResponse[EnrollmentResponse],
)
async def update_enrollment(
    enrollment_id: UUID,
    req: EnrollmentUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    enrollment = await services.update_enrollment(
        db,
        _school_id(current_user),
        enrollment_id,
        req,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[EnrollmentResponse](data=EnrollmentResponse.model_validate(enrollment))


@router.get(
    "/enrollments/{enrollment_id}/subjects",
    response_model=SuccessResponse[EnrollmentSubjectsResponse],
)
async def get_enrollment_subjects(
    enrollment_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.get_enrollment_subjects(
        db,
        _school_id(current_user),
        enrollment_id,
        current_user,
    )
    return SuccessResponse[EnrollmentSubjectsResponse](data=data)


@router.put(
    "/enrollments/{enrollment_id}/electives",
    response_model=SuccessResponse[EnrollmentSubjectsResponse],
)
async def update_enrollment_electives(
    enrollment_id: UUID,
    req: EnrollmentElectivesUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await services.update_enrollment_electives(
        db,
        _school_id(current_user),
        enrollment_id,
        req.class_subject_ids,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[EnrollmentSubjectsResponse](data=data)


@router.post(
    "/enrollments/{enrollment_id}/attendance",
    response_model=SuccessResponse[AttendanceRecordResponse],
)
async def mark_enrollment_attendance(
    enrollment_id: UUID,
    req: EnrollmentAttendanceMarkRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    record = await attendance_services.mark_enrollment_attendance(
        db,
        _school_id(current_user),
        enrollment_id,
        req,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[AttendanceRecordResponse](
        data=AttendanceRecordResponse.model_validate(record)
    )


