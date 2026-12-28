from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    build_audit_context,
    get_current_authenticated_user,
    get_db,
    get_tenant_db,
    require_school_id,
)
from app.core.permissions import require_permission
from app.core.security import get_client_ip
from app.modules.common.schemas import SuccessResponse
from app.modules.distribution import behavioral_services, scheduling_services, services
from app.modules.distribution.schemas import (
    AutoFillCommentsRequest,
    AutoFillCommentsResponse,
    BehavioralRatingsBulkRequest,
    BehavioralRatingsBulkResponse,
    BehavioralRatingsListResponse,
    BulkReportCardHoldRequest,
    BulkReportCardHoldResponse,
    BulkReportCardRemarksRequest,
    BulkReportCardRemarksResponse,
    CommentPresetsResponse,
    NotifyTermResultsRequest,
    NotifyTermResultsResponse,
    QrVerifyResponse,
    ReportCardListResponse,
    ReportCardRemarksResponse,
    ReportCardRemarksUpdateRequest,
    ResultEmailScheduleCreateRequest,
    ResultEmailScheduleOverviewResponse,
    ResultEmailScheduleRescheduleRequest,
    ResultEmailWebhookResponse,
    StudentTranscriptResponse,
    VerifiedReportCardResponse,
)
from app.modules.identity.models import User

results_router = APIRouter(prefix="/results", tags=["Result Verification & Delivery"])
publication_distribution_router = APIRouter(
    prefix="/publication", tags=["Result Publication & Distribution"]
)
webhooks_router = APIRouter(prefix="/webhooks", tags=["Email Webhooks"])


def _client_ip(request: Request) -> str | None:
    return get_client_ip(request)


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


@publication_distribution_router.get(
    "/report-cards",
    response_model=SuccessResponse[ReportCardListResponse],
)
async def list_report_cards(
    academic_term_id: UUID = Query(...),
    class_group_id: UUID | None = Query(None),
    academic_level_id: UUID | None = Query(None),
    department_id: UUID | None = Query(None),
    promotion_decision: str | None = Query(None, max_length=32),
    hold_status: Literal["cleared", "withheld"] | None = Query(None),
    remark_status: Literal["missing_teacher", "missing_principal", "complete"] | None = Query(None),
    score_band: Literal["distinction", "credit", "pass", "fail"] | None = Query(None),
    withheld_reason: str | None = Query(None, max_length=255),
    search: str | None = Query(None, max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.list_report_cards(
        db,
        require_school_id(current_user),
        academic_term_id,
        class_group_id,
        current_user,
        academic_level_id=academic_level_id,
        department_id=department_id,
        promotion_decision=promotion_decision,
        hold_status=hold_status,
        remark_status=remark_status,
        score_band=score_band,
        withheld_reason=withheld_reason,
        search=search,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[ReportCardListResponse](data=result)


@publication_distribution_router.post(
    "/report-cards/bulk-hold",
    response_model=SuccessResponse[BulkReportCardHoldResponse],
)
async def bulk_update_report_card_holds(
    req: BulkReportCardHoldRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.bulk_update_report_card_holds(
        db,
        require_school_id(current_user),
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[BulkReportCardHoldResponse](data=result)


@publication_distribution_router.post(
    "/report-cards/bulk-remarks",
    response_model=SuccessResponse[BulkReportCardRemarksResponse],
)
async def bulk_update_report_card_remarks(
    req: BulkReportCardRemarksRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.bulk_update_report_card_remarks(
        db,
        require_school_id(current_user),
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[BulkReportCardRemarksResponse](data=result)


@publication_distribution_router.patch(
    "/report-cards/{report_card_id}/remarks",
    response_model=SuccessResponse[ReportCardRemarksResponse],
)
async def update_report_card_remarks(
    report_card_id: UUID,
    req: ReportCardRemarksUpdateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.update_report_card_remarks(
        db,
        require_school_id(current_user),
        report_card_id,
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ReportCardRemarksResponse](data=result)


@publication_distribution_router.get(
    "/students/{student_id}/transcript",
    response_model=SuccessResponse[StudentTranscriptResponse],
)
async def get_student_transcript(
    student_id: UUID,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    result = await services.get_student_transcript(
        db,
        require_school_id(current_user),
        student_id,
        current_user,
    )
    return SuccessResponse[StudentTranscriptResponse](data=result)


@publication_distribution_router.post(
    "/notify-term",
    response_model=SuccessResponse[NotifyTermResultsResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def notify_term_results(
    req: NotifyTermResultsRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    scheduling_services.ensure_result_email_dispatch_enabled()
    result = await services.queue_term_result_notifications(
        db,
        require_school_id(current_user),
        req,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[NotifyTermResultsResponse](data=result)


@publication_distribution_router.get(
    "/comment-presets",
    response_model=SuccessResponse[CommentPresetsResponse],
)
async def get_comment_presets(
    current_user: User = Depends(get_current_authenticated_user),
):
    _ = current_user
    return SuccessResponse[CommentPresetsResponse](data=behavioral_services.get_comment_presets())


@publication_distribution_router.get(
    "/behavioral-ratings",
    response_model=SuccessResponse[BehavioralRatingsListResponse],
)
async def list_behavioral_ratings(
    academic_term_id: UUID = Query(...),
    class_group_id: UUID | None = Query(None),
    filter_mode: Literal[
        "all", "missing_tutor", "missing_principal", "unrated", "high", "low"
    ] = Query("all"),
    search: str | None = Query(None, max_length=120),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await behavioral_services.list_behavioral_ratings(
        db,
        require_school_id(current_user),
        class_group_id,
        academic_term_id,
        current_user,
        filter_mode=filter_mode,
        search=search,
        page=page,
        page_size=page_size,
    )
    return SuccessResponse[BehavioralRatingsListResponse](data=data)


@publication_distribution_router.post(
    "/behavioral-ratings/bulk",
    response_model=SuccessResponse[BehavioralRatingsBulkResponse],
)
async def bulk_save_behavioral_ratings(
    req: BehavioralRatingsBulkRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await behavioral_services.bulk_save_behavioral_ratings(
        db,
        require_school_id(current_user),
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[BehavioralRatingsBulkResponse](data=data)


@publication_distribution_router.post(
    "/behavioral-ratings/auto-fill-comments",
    response_model=SuccessResponse[AutoFillCommentsResponse],
)
async def auto_fill_behavioral_comments(
    req: AutoFillCommentsRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await behavioral_services.auto_fill_comments(
        db,
        require_school_id(current_user),
        req,
        current_user,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[AutoFillCommentsResponse](data=data)


@publication_distribution_router.get(
    "/result-email-schedules",
    response_model=SuccessResponse[ResultEmailScheduleOverviewResponse],
)
async def get_result_email_schedules(
    academic_term_id: UUID = Query(...),
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await scheduling_services.get_result_email_schedule_overview(
        db, require_school_id(current_user), academic_term_id
    )
    return SuccessResponse[ResultEmailScheduleOverviewResponse](data=data)


@publication_distribution_router.post(
    "/result-email-schedules",
    response_model=SuccessResponse[ResultEmailScheduleOverviewResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_result_email_schedule(
    req: ResultEmailScheduleCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await scheduling_services.create_result_email_schedule(
        db,
        require_school_id(current_user),
        req,
        current_user.id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ResultEmailScheduleOverviewResponse](data=data)


@publication_distribution_router.patch(
    "/result-email-schedules/{schedule_id}",
    response_model=SuccessResponse[ResultEmailScheduleOverviewResponse],
)
async def reschedule_result_email_schedule(
    schedule_id: UUID,
    req: ResultEmailScheduleRescheduleRequest,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await scheduling_services.reschedule_result_email_schedule(
        db,
        require_school_id(current_user),
        schedule_id,
        req.scheduled_for,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ResultEmailScheduleOverviewResponse](data=data)


@publication_distribution_router.delete(
    "/result-email-schedules/{schedule_id}",
    response_model=SuccessResponse[ResultEmailScheduleOverviewResponse],
)
async def cancel_result_email_schedule(
    schedule_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await scheduling_services.cancel_result_email_schedule(
        db,
        require_school_id(current_user),
        schedule_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ResultEmailScheduleOverviewResponse](data=data)


@publication_distribution_router.post(
    "/result-email-schedules/{schedule_id}/send-now",
    response_model=SuccessResponse[ResultEmailScheduleOverviewResponse],
    status_code=status.HTTP_202_ACCEPTED,
)
async def send_now_result_email_schedule(
    schedule_id: UUID,
    request: Request,
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    data = await scheduling_services.send_now_result_email_schedule(
        db,
        require_school_id(current_user),
        schedule_id,
        build_audit_context(request, current_user),
    )
    return SuccessResponse[ResultEmailScheduleOverviewResponse](data=data)


@publication_distribution_router.post("/result-links-export")
async def export_result_links_csv_route(
    request: Request,
    academic_term_id: UUID = Query(...),
    current_user: User = Depends(get_current_authenticated_user),
    _: bool = Depends(require_permission("reports:publish")),
    db: AsyncSession = Depends(get_tenant_db),
):
    filename, csv_bytes = await scheduling_services.export_result_links_csv(
        db,
        require_school_id(current_user),
        academic_term_id,
        build_audit_context(request, current_user),
    )
    return Response(
        content=csv_bytes,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@webhooks_router.post(
    "/senviok",
    response_model=SuccessResponse[ResultEmailWebhookResponse],
)
async def receive_senviok_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()
    updated, event_name = await scheduling_services.process_senviok_webhook_event(
        db,
        raw_body=raw_body,
        signature_header=request.headers.get("svk-signature"),
        event_id=request.headers.get("svk-event-id"),
    )
    return SuccessResponse[ResultEmailWebhookResponse](
        data=ResultEmailWebhookResponse(received=True, updated=updated, event=event_name)
    )
