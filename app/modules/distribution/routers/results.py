"""Public result verification routes."""

from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_db,
)
from app.core.security import get_client_ip, get_request_host
from app.modules.common.schemas import SuccessResponse
from app.modules.distribution import services
from app.modules.distribution.schemas import (
    QrVerifyResponse,
    StudentPortalOverviewResponse,
    VerifiedReportCardResponse,
)
from app.modules.finances.routers.public_pay import PAY_SESSION_COOKIE_NAME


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
    school_slug: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    payload = await services.verify_result_token(
        db,
        token,
        dob=dob,
        admission_number=admission_number,
        client_ip=_client_ip(request),
        school_slug=school_slug,
        request_host=get_request_host(request),
    )
    return SuccessResponse[VerifiedReportCardResponse](data=payload)


@results_router.get("/verify/{token}/pdf")
async def download_verified_result_pdf(
    token: str,
    request: Request,
    dob: date | None = Query(None),
    admission_number: str | None = Query(None),
    school_slug: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    payload = await services.verify_result_token(
        db,
        token,
        dob=dob,
        admission_number=admission_number,
        client_ip=_client_ip(request),
        school_slug=school_slug,
        request_host=get_request_host(request),
    )
    pdf_bytes = await services.render_verified_report_card_pdf(payload)
    safe_adm = payload.student.admission_number.replace("/", "-")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="report-card-{safe_adm}.pdf"'},
    )


@results_router.get(
    "/verify-qr",
    response_model=SuccessResponse[QrVerifyResponse],
)
async def verify_qr(payload: str = Query(...)):
    result = services.verify_qr_payload(payload)
    return SuccessResponse[QrVerifyResponse](data=result)


@results_router.get(
    "/portal/overview",
    response_model=SuccessResponse[StudentPortalOverviewResponse],
)
async def get_portal_overview(
    request: Request,
    school_slug: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    raw_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    payload = await services.get_student_portal_overview(
        db,
        raw_token,
        school_slug=school_slug,
        request_host=get_request_host(request),
    )
    return SuccessResponse[StudentPortalOverviewResponse](data=payload)


@results_router.get(
    "/portal/report-cards/{report_card_id}",
    response_model=SuccessResponse[VerifiedReportCardResponse],
)
async def get_portal_report_card(
    report_card_id: UUID,
    request: Request,
    school_slug: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    raw_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    payload = await services.get_student_portal_report_card(
        db,
        raw_token,
        report_card_id,
        school_slug=school_slug,
        request_host=get_request_host(request),
    )
    return SuccessResponse[VerifiedReportCardResponse](data=payload)


@results_router.get("/portal/report-cards/{report_card_id}/pdf")
async def download_portal_report_card_pdf(
    report_card_id: UUID,
    request: Request,
    school_slug: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
):
    raw_token = request.cookies.get(PAY_SESSION_COOKIE_NAME)
    payload = await services.get_student_portal_report_card(
        db,
        raw_token,
        report_card_id,
        school_slug=school_slug,
        request_host=get_request_host(request),
    )
    pdf_bytes = await services.render_verified_report_card_pdf(payload)
    safe_adm = payload.student.admission_number.replace("/", "-")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="report-card-{safe_adm}.pdf"'},
    )
