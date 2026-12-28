"""Student subject registration routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_authenticated_user, get_tenant_db
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import MessageResponse, Page, SuccessResponse
from app.modules.identity.models import User
from app.modules.subjects import services
from app.modules.subjects.schemas import (
    SubjectRegistrationCreateRequest,
    SubjectRegistrationResponse,
)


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


# --------------------------------------------------------------------------
# Subject catalog
# --------------------------------------------------------------------------


enrollment_registrations_router = APIRouter(
    prefix="/enrollments", tags=["Student Subject Registrations"]
)


@enrollment_registrations_router.get(
    "/{enrollment_id}/subject-registrations",
    response_model=SuccessResponse[Page[SubjectRegistrationResponse]],
)
async def list_subject_registrations(
    enrollment_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_inactive: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_subject_registrations(
        db,
        _school_id(current_user),
        enrollment_id,
        current_user,
        page=page,
        page_size=page_size,
        include_inactive=include_inactive,
    )
    return SuccessResponse[Page[SubjectRegistrationResponse]](
        data=Page[SubjectRegistrationResponse](items=items, meta=meta)
    )


@enrollment_registrations_router.post(
    "/{enrollment_id}/subject-registrations",
    response_model=SuccessResponse[SubjectRegistrationResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_subject_registration(
    enrollment_id: UUID,
    req: SubjectRegistrationCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    registration = await services.create_subject_registration(
        db,
        _school_id(current_user),
        enrollment_id,
        req.class_subject_id,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[SubjectRegistrationResponse](
        data=SubjectRegistrationResponse.model_validate(registration)
    )


@enrollment_registrations_router.delete(
    "/{enrollment_id}/subject-registrations/{registration_id}",
    response_model=SuccessResponse[MessageResponse],
)
async def deactivate_subject_registration(
    enrollment_id: UUID,
    registration_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.deactivate_subject_registration(
        db,
        _school_id(current_user),
        enrollment_id,
        registration_id,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="The student's subject registration has been removed.")
    )
