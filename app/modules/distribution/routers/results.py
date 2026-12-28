"""Public result verification routes."""

from datetime import date

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_db,
)
from app.core.security import get_client_ip
from app.modules.common.schemas import SuccessResponse
from app.modules.distribution import services
from app.modules.distribution.schemas import (
    QrVerifyResponse,
    VerifiedReportCardResponse,
)


def _client_ip(request: Request) -> str | None:
    return get_client_ip(request)



results_router = APIRouter(prefix="/results", tags=["Result Verification & Delivery"])

@results_router.get(
    "/verify/{token}",
    response_model=SuccessResponse[VerifiedReportCardResponse],
)
async def verify_result_token(
    token: str,
    request: Request,
    dob: date | None = Query(None),
    admission_number: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    payload = await services.verify_result_token(
        db,
        token,
        dob=dob,
        admission_number=admission_number,
        client_ip=_client_ip(request),
    )
    return SuccessResponse[VerifiedReportCardResponse](data=payload)


@results_router.get(
    "/verify-qr",
    response_model=SuccessResponse[QrVerifyResponse],
)
async def verify_qr(payload: str = Query(...)):
    result = services.verify_qr_payload(payload)
    return SuccessResponse[QrVerifyResponse](data=result)


