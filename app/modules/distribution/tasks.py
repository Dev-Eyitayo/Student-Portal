import logging
from typing import Any

from app.core.celery_app import celery_app
from app.core.config import get_settings
from app.core.email_templates import build_term_result_email
from app.core.mail import mail_client

logger = logging.getLogger(__name__)


@celery_app.task(
    bind=True,
    name="app.modules.distribution.tasks.send_term_result_notifications",
)
def send_term_result_notifications(
    self,
    *,
    school_name: str,
    term_name: str,
    session_name: str,
    recipients: list[dict[str, str]],
) -> dict[str, Any]:
    settings = get_settings()
    app_url = settings.APP_URL.rstrip("/")
    frontend_url = settings.FRONTEND_APP_URL.rstrip("/")
    sent = 0
    failed = 0
    for item in recipients:
        token = item["token"]
        guardian_email = item["guardian_email"]
        guardian_name = item.get("guardian_name", "")
        student_name = item.get("student_name", "your ward")
        magic_link = f"{frontend_url}/results/verify?token={token}"
        subject, html = build_term_result_email(
            school_name=school_name,
            term_name=term_name,
            session_name=session_name,
            guardian_name=guardian_name,
            student_name=student_name,
            magic_link=magic_link,
            app_url=app_url,
        )
        try:
            mail_client.send_sync(
                to_email=guardian_email,
                to_name=guardian_name,
                subject=subject,
                html=html,
            )
            sent += 1
        except Exception:
            failed += 1
            logger.exception("Failed sending result notification to %s", guardian_email)

    return {"sent": sent, "failed": failed}
