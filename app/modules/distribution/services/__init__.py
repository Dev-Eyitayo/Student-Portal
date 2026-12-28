"""Modular domain services for Result Distribution & Verification."""

from app.modules.distribution.services.portal import (
    get_student_portal_overview,
    get_student_portal_report_card,
)
from app.modules.distribution.services.remarks_holds import (
    bulk_update_report_card_holds,
    bulk_update_report_card_remarks,
    list_report_cards,
    queue_term_result_notifications,
    update_report_card_remarks,
)
from app.modules.distribution.services.report_card_pdf import render_verified_report_card_pdf
from app.modules.distribution.services.transcripts import get_student_transcript
from app.modules.distribution.services.verification import (
    _build_verified_report_card_response,
    get_staff_report_card_payload,
    verify_qr_payload,
    verify_result_token,
)

__all__ = [
    "_build_verified_report_card_response",
    "bulk_update_report_card_holds",
    "bulk_update_report_card_remarks",
    "get_staff_report_card_payload",
    "get_student_portal_overview",
    "get_student_portal_report_card",
    "get_student_transcript",
    "list_report_cards",
    "queue_term_result_notifications",
    "render_verified_report_card_pdf",
    "update_report_card_remarks",
    "verify_qr_payload",
    "verify_result_token",
]
