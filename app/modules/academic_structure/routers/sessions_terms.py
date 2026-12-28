"""Session and term routes."""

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
    SessionCreateRequest,
    SessionResponse,
    SessionRolloverRequest,
    SessionRolloverResponse,
    SessionUpdateRequest,
    TermCreateRequest,
    TermResponse,
    TermUpdateRequest,
)
from app.modules.common.schemas import MessageResponse, Page, SuccessResponse
from app.modules.identity.models import User

router = APIRouter()

@router.get("/sessions", response_model=SuccessResponse[Page[SessionResponse]])
async def list_sessions(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_sessions(
        db,
        require_school_id(current_user),
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[SessionResponse]](
        data=Page[SessionResponse](items=items, meta=meta)
    )


@router.post(
    "/sessions",
    response_model=SuccessResponse[SessionResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def create_session(
    req: SessionCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    session = await services.create_session(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[SessionResponse](data=SessionResponse.model_validate(session))


@router.get("/sessions/{session_id}", response_model=SuccessResponse[SessionResponse])
async def get_session(
    session_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    session = await services.get_session(db, require_school_id(current_user), session_id)
    return SuccessResponse[SessionResponse](data=SessionResponse.model_validate(session))


@router.patch(
    "/sessions/{session_id}",
    response_model=SuccessResponse[SessionResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def update_session(
    session_id: UUID,
    req: SessionUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    session = await services.update_session(
        db,
        require_school_id(current_user),
        session_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[SessionResponse](data=SessionResponse.model_validate(session))


@router.delete(
    "/sessions/{session_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def retire_session(
    session_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_session(
        db,
        require_school_id(current_user),
        session_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The academic session has been retired. Historical records that reference it "
                "remain available."
            )
        )
    )


@router.post(
    "/sessions/{session_id}/rollover",
    response_model=SuccessResponse[SessionRolloverResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def rollover_session(
    session_id: UUID,
    req: SessionRolloverRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.rollover_session(
        db,
        require_school_id(current_user),
        session_id,
        req,
        current_user.id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[SessionRolloverResponse](data=result)


@router.get(
    "/sessions/{session_id}/terms",
    response_model=SuccessResponse[Page[TermResponse]],
)
async def list_terms(
    session_id: UUID,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    include_retired: bool = Query(False),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    items, meta = await services.list_terms(
        db,
        require_school_id(current_user),
        session_id,
        page=page,
        page_size=page_size,
        include_retired=include_retired,
    )
    return SuccessResponse[Page[TermResponse]](data=Page[TermResponse](items=items, meta=meta))


@router.post(
    "/sessions/{session_id}/terms",
    response_model=SuccessResponse[TermResponse],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def create_term(
    session_id: UUID,
    req: TermCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    term = await services.create_term(
        db,
        require_school_id(current_user),
        session_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[TermResponse](data=TermResponse.model_validate(term))


@router.get("/terms/{term_id}", response_model=SuccessResponse[TermResponse])
async def get_term(
    term_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    term = await services.get_term(db, require_school_id(current_user), term_id)
    return SuccessResponse[TermResponse](data=TermResponse.model_validate(term))


@router.patch(
    "/terms/{term_id}",
    response_model=SuccessResponse[TermResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def update_term(
    term_id: UUID,
    req: TermUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    term = await services.update_term(
        db,
        require_school_id(current_user),
        term_id,
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[TermResponse](data=TermResponse.model_validate(term))


@router.delete(
    "/terms/{term_id}",
    response_model=SuccessResponse[MessageResponse],
    dependencies=[Depends(require_permission("structure:manage"))],
)
async def retire_term(
    term_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    await services.retire_term(
        db,
        require_school_id(current_user),
        term_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[MessageResponse](
        data=MessageResponse(
            message=(
                "The academic term has been retired. Historical records that reference it "
                "remain available."
            )
        )
    )


