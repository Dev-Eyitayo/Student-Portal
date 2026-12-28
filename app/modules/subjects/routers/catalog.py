"""Subject catalog and offering routes."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import get_current_authenticated_user, get_tenant_db
from app.core.permissions import require_permission
from app.modules.audit.services import AuditContext
from app.modules.common.schemas import MessageResponse, Page, SuccessResponse
from app.modules.identity.models import User
from app.modules.subjects import services
from app.modules.subjects.schemas import (
    CanonicalSubjectResponse,
    OfferingCreateRequest,
    OfferingResponse,
    OfferingUpdateRequest,
    QualifiedTeacherResponse,
    SubjectBulkFromCanonicalRequest,
    SubjectBulkFromCanonicalResponse,
    SubjectCreateRequest,
    SubjectResponse,
    SubjectSummaryResponse,
    SubjectUpdateRequest,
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



router = APIRouter(prefix="/subjects", tags=["Subjects"])

@router.get(
    "/canonical",
    response_model=SuccessResponse[list[CanonicalSubjectResponse]],
)
async def list_canonical_subjects(
    level_band: str | None = Query(None),
    is_trade_subject: bool | None = Query(None),
    q: str | None = Query(None, max_length=64),
    _current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items = await services.list_canonical_subjects(
        db,
        level_band=level_band,
        is_trade_subject=is_trade_subject,
        q=q,
    )
    return SuccessResponse[list[CanonicalSubjectResponse]](data=items)


@router.post(
    "/from-canonical",
    response_model=SuccessResponse[SubjectBulkFromCanonicalResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def bulk_create_subjects_from_canonical(
    req: SubjectBulkFromCanonicalRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    created, skipped_codes = await services.bulk_create_subjects_from_canonical(
        db,
        _school_id(current_user),
        req.canonical_subject_ids,
        _audit_context(request, current_user),
    )
    return SuccessResponse[SubjectBulkFromCanonicalResponse](
        data=SubjectBulkFromCanonicalResponse(created=created, skipped_codes=skipped_codes)
    )


@router.get(
    "",
    response_model=SuccessResponse[Page[SubjectResponse]],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def list_subjects(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_subjects(
        db,
        _school_id(current_user),
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[SubjectResponse]](
        data=Page[SubjectResponse](items=items, meta=meta)
    )


@router.post(
    "",
    response_model=SuccessResponse[SubjectResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def create_subject(
    req: SubjectCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    subject = await services.create_subject(
        db, _school_id(current_user), req, _audit_context(request, current_user)
    )
    return SuccessResponse[SubjectResponse](data=SubjectResponse.model_validate(subject))


@router.get(
    "/summary",
    response_model=SuccessResponse[SubjectSummaryResponse],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def get_subjects_summary(
    academic_session_id: UUID | None = Query(None),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    summary = await services.get_subjects_summary(
        db, _school_id(current_user), academic_session_id=academic_session_id
    )
    return SuccessResponse[SubjectSummaryResponse](
        data=SubjectSummaryResponse.model_validate(summary)
    )


# --------------------------------------------------------------------------


@router.get(
    "/offerings",
    response_model=SuccessResponse[Page[OfferingResponse]],
)
async def list_offerings(
    subject_id: UUID | None = Query(None),
    academic_session_id: UUID | None = Query(None),
    academic_level_id: UUID | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_offerings(
        db,
        _school_id(current_user),
        current_user,
        subject_id=subject_id,
        academic_session_id=academic_session_id,
        academic_level_id=academic_level_id,
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[OfferingResponse]](
        data=Page[OfferingResponse](items=items, meta=meta)
    )


@router.post(
    "/offerings",
    response_model=SuccessResponse[OfferingResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_offering(
    req: OfferingCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    # Authorization is resource-scoped in services.create_offering, not a router dependency.
    offering = await services.create_offering(
        db, _school_id(current_user), req, current_user, _audit_context(request, current_user)
    )
    return SuccessResponse[OfferingResponse](data=OfferingResponse.model_validate(offering))


@router.get("/offerings/{offering_id}", response_model=SuccessResponse[OfferingResponse])
async def get_offering(
    offering_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    offering = await services.get_offering(db, _school_id(current_user), offering_id, current_user)
    return SuccessResponse[OfferingResponse](data=OfferingResponse.model_validate(offering))


@router.patch("/offerings/{offering_id}", response_model=SuccessResponse[OfferingResponse])
async def update_offering(
    offering_id: UUID,
    req: OfferingUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    offering = await services.update_offering(
        db,
        _school_id(current_user),
        offering_id,
        req,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[OfferingResponse](data=OfferingResponse.model_validate(offering))


@router.delete("/offerings/{offering_id}", response_model=SuccessResponse[MessageResponse])
async def retire_offering(
    offering_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_offering(
        db,
        _school_id(current_user),
        offering_id,
        current_user,
        _audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(message="The subject offering has been retired.")
    )


@router.get(
    "/{subject_id}",
    response_model=SuccessResponse[SubjectResponse],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def get_subject(
    subject_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    subject = await services.get_subject(db, _school_id(current_user), subject_id)
    return SuccessResponse[SubjectResponse](data=SubjectResponse.model_validate(subject))


@router.get(
    "/{subject_id}/qualified-teachers",
    response_model=SuccessResponse[list[QualifiedTeacherResponse]],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def get_qualified_teachers(
    subject_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    teachers = await services.get_qualified_teachers_for_subject(
        db, _school_id(current_user), subject_id, current_user
    )
    return SuccessResponse[list[QualifiedTeacherResponse]](data=teachers)


@router.patch(
    "/{subject_id}",
    response_model=SuccessResponse[SubjectResponse],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def update_subject(
    subject_id: UUID,
    req: SubjectUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    subject = await services.update_subject(
        db, _school_id(current_user), subject_id, req, _audit_context(request, current_user)
    )
    return SuccessResponse[SubjectResponse](data=SubjectResponse.model_validate(subject))


@router.delete(
    "/{subject_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("subjects:manage"))],
)
async def retire_subject(
    subject_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_subject(
        db, _school_id(current_user), subject_id, _audit_context(request, current_user)
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message="The subject has been retired. Existing offerings remain available."
        )
    )


# --------------------------------------------------------------------------
# Subject offerings
# --------------------------------------------------------------------------
# Class subjects
# --------------------------------------------------------------------------


