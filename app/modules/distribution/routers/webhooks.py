"""Email delivery webhook routes."""


from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import (
    get_db,
)
from app.core.security import get_client_ip
from app.modules.common.schemas import SuccessResponse
from app.modules.distribution import scheduling_services
from app.modules.distribution.schemas import (
    ResultEmailWebhookResponse,
)


def _client_ip(request: Request) -> str | None:
    return get_client_ip(request)



webhooks_router = APIRouter(prefix="/webhooks", tags=["Email Webhooks"])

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
