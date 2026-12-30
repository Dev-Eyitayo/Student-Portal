"""Server-side PDF generation for official school fee receipts."""

from __future__ import annotations

import asyncio
import io
import json
from decimal import Decimal
from zoneinfo import ZoneInfo

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas

from app.modules.common.pdf_utils import (
    BORDER as _BORDER,
)
from app.modules.common.pdf_utils import (
    CANVAS_BG as _CANVAS_BG,
)
from app.modules.common.pdf_utils import (
    EMERALD as _EMERALD,
)
from app.modules.common.pdf_utils import (
    PETROL as _PETROL,
)
from app.modules.common.pdf_utils import (
    SLATE_400 as _SLATE_400,
)
from app.modules.common.pdf_utils import (
    SLATE_600 as _SLATE_600,
)
from app.modules.common.pdf_utils import (
    SLATE_900 as _SLATE_900,
)
from app.modules.common.pdf_utils import (
    draw_olive_logo as _draw_olive_logo,
)
from app.modules.common.pdf_utils import (
    draw_school_badge as _draw_school_badge,
)
from app.modules.common.pdf_utils import (
    draw_stylized_qr as _draw_stylized_qr,
)
from app.modules.common.pdf_utils import (
    load_storage_asset_bytes as load_school_logo_bytes,
)
from app.modules.finances.schemas import PaymentReceiptResponse


def _fmt_ngn(value: Decimal | str | float) -> str:
    amount = Decimal(str(value or "0.00"))
    return f"NGN {amount:,.2f}"


def _render_receipt_pdf_sync(
    receipt: PaymentReceiptResponse,
    logo_bytes: bytes | None = None,
) -> bytes:
    buf = io.BytesIO()
    page_w, page_h = A4
    c = Canvas(buf, pagesize=A4)
    c.setTitle(f"Official Fee Receipt - {receipt.receipt_number}")

    margin = 20 * mm
    card_x = margin
    card_w = page_w - 2 * margin
    top_y = page_h - margin

    # Estimate dynamic card height so border wraps cleanly
    alloc_rows = len(receipt.allocations)
    table_h = (28 + max(alloc_rows, 0) * 20 + 12) if alloc_rows > 0 else 0
    fee_extra_h = 16 if receipt.platform_fee_amount > Decimal("0.00") else 0
    card_h = 335 + table_h + fee_extra_h
    card_y = top_y - card_h

    # Card container
    c.setFillColor(colors.white)
    c.setStrokeColor(_BORDER)
    c.setLineWidth(1)
    c.roundRect(card_x, card_y, card_w, card_h, 10, stroke=1, fill=1)

    pad = 22
    left_x = card_x + pad
    right_x = card_x + card_w - pad
    y = top_y - pad

    # Header: School logo (or initials badge) + school name + receipt number
    badge_size = 34
    _draw_school_badge(c, left_x, y, badge_size, receipt.school_name, logo_bytes)

    text_x = left_x + badge_size + 12
    c.setFillColor(_PETROL)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(text_x, y - 9, "OFFICIAL FEE RECEIPT")

    c.setFillColor(_SLATE_900)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(text_x, y - 24, receipt.school_name[:60])

    if receipt.school_address:
        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica", 8.5)
        c.drawString(text_x, y - 36, receipt.school_address[:75])

    c.setFillColor(_PETROL)
    c.setFont("Courier-Bold", 10)
    c.drawRightString(right_x, y - 12, receipt.receipt_number)

    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    local_dt = receipt.paid_at.astimezone(ZoneInfo("Africa/Lagos"))
    paid_label = local_dt.strftime("%d %b %Y, %I:%M %p").replace(" 0", " ")
    c.drawRightString(right_x, y - 25, paid_label)

    y -= 50
    c.setStrokeColor(_BORDER)
    c.line(left_x, y, right_x, y)

    # Student & Channel row
    y -= 18
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    c.drawString(left_x, y, "Student")
    c.drawRightString(right_x, y, "Payment Channel")

    y -= 13
    c.setFillColor(_SLATE_900)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(left_x, y, receipt.student_name[:45])
    channel_text = receipt.channel.replace("_", " ")
    if receipt.gateway_provider and receipt.gateway_provider != "SANDBOX":
        channel_text = f"{channel_text} ({receipt.gateway_provider})"
    c.drawRightString(right_x, y, channel_text)

    y -= 12
    c.setFillColor(_SLATE_600)
    c.setFont("Courier", 8.5)
    c.drawString(left_x, y, receipt.admission_number)
    if receipt.reference:
        c.drawRightString(right_x, y, f"Ref: {receipt.reference[:32]}")

    # Allocations table
    if receipt.allocations:
        y -= 20
        tbl_w = right_x - left_x
        tbl_h = 24 + len(receipt.allocations) * 20
        tbl_y = y - tbl_h

        c.setFillColor(colors.white)
        c.setStrokeColor(_BORDER)
        c.roundRect(left_x, tbl_y, tbl_w, tbl_h, 6, stroke=1, fill=1)

        # Header band
        c.setFillColor(_CANVAS_BG)
        c.rect(left_x + 0.5, y - 22, tbl_w - 1, 21.5, stroke=0, fill=1)
        c.setStrokeColor(_BORDER)
        c.line(left_x, y - 22, right_x, y - 22)

        col_inv = left_x + 10
        col_term = left_x + 120
        col_paid = right_x - 105
        col_rem = right_x - 10

        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(col_inv, y - 14, "Invoice")
        c.drawString(col_term, y - 14, "Term")
        c.drawRightString(col_paid, y - 14, "Paid")
        c.drawRightString(col_rem, y - 14, "Remaining")

        row_y = y - 36
        for idx, line in enumerate(receipt.allocations):
            if idx > 0:
                c.setStrokeColor(_BORDER)
                c.line(left_x, row_y + 13, right_x, row_y + 13)
            c.setFillColor(_SLATE_900)
            c.setFont("Courier", 8.5)
            c.drawString(col_inv, row_y, line.invoice_number)
            c.setFont("Helvetica", 8.5)
            c.drawString(col_term, row_y, line.term_name[:28])
            c.setFont("Helvetica-Bold", 8.5)
            c.drawRightString(col_paid, row_y, _fmt_ngn(line.allocated_amount))
            c.setFont("Helvetica", 8.5)
            c.setFillColor(_SLATE_600)
            c.drawRightString(col_rem, row_y, _fmt_ngn(line.remaining_balance))
            row_y -= 20

        y = tbl_y

    # Summary box
    y -= 18
    sum_h = 56 + fee_extra_h
    sum_y = y - sum_h
    c.setFillColor(_CANVAS_BG)
    c.setStrokeColor(_BORDER)
    c.roundRect(left_x, sum_y, right_x - left_x, sum_h, 6, stroke=1, fill=1)

    sy = y - 18
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 9)
    c.drawString(left_x + 12, sy, "This Payment")
    c.setFillColor(_PETROL)
    c.setFont("Helvetica-Bold", 11)
    c.drawRightString(right_x - 12, sy, _fmt_ngn(receipt.tuition_allocated_amount))

    if receipt.platform_fee_amount > Decimal("0.00"):
        sy -= 16
        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica", 8.5)
        c.drawString(left_x + 12, sy, "Online Processing Fee")
        c.drawRightString(right_x - 12, sy, _fmt_ngn(receipt.platform_fee_amount))

    sy -= 12
    c.setStrokeColor(_BORDER)
    c.line(left_x + 12, sy, right_x - 12, sy)
    sy -= 15
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 9)
    c.drawString(left_x + 12, sy, "Current Outstanding Balance")
    if receipt.total_outstanding_balance <= Decimal("0.00"):
        c.setFillColor(_EMERALD)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawRightString(right_x - 12, sy, "NGN 0.00 - Cleared")
    else:
        c.setFillColor(_SLATE_900)
        c.setFont("Helvetica-Bold", 9.5)
        c.drawRightString(right_x - 12, sy, _fmt_ngn(receipt.total_outstanding_balance))

    # Recorded by + Centered QR
    y = sum_y - 20
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    c.drawCentredString(
        card_x + card_w / 2,
        y,
        f"Recorded by: {receipt.recorded_by_name or 'Online Payment'}",
    )

    qr_payload = json.dumps(
        {
            "receipt": receipt.receipt_number,
            "student": receipt.admission_number,
            "amount": str(receipt.tuition_allocated_amount),
            "digest": receipt.verification_digest,
        },
        separators=(",", ":"),
    )
    qr_size = 76
    qr_x = card_x + (card_w - qr_size) / 2
    qr_y = y - 14 - qr_size
    _draw_stylized_qr(c, qr_payload, qr_x, qr_y, qr_size)

    # Footer with exact Olive logo
    footer_y = qr_y - 22
    c.setStrokeColor(_BORDER)
    c.line(left_x, footer_y + 12, right_x, footer_y + 12)
    mid = card_x + card_w / 2
    c.setFillColor(_SLATE_400)
    c.setFont("Helvetica", 8)
    c.drawRightString(mid - 3, footer_y - 3, "Powered by")
    _draw_olive_logo(c, mid + 1, footer_y - 6, 11)
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(mid + 14, footer_y - 3, "Olive")

    c.showPage()
    c.save()
    return buf.getvalue()


async def build_payment_receipt_pdf(
    receipt: PaymentReceiptResponse,
    *,
    logo_bytes: bytes | None = None,
) -> bytes:
    """Renders an official fee receipt PDF in a worker thread."""
    if logo_bytes is None and receipt.school_logo_url:
        logo_bytes = await load_school_logo_bytes(receipt.school_logo_url)
    return await asyncio.to_thread(_render_receipt_pdf_sync, receipt, logo_bytes)


def _render_term_statement_pdf_sync(
    *,
    school_name: str,
    school_address: str | None,
    student_name: str,
    admission_number: str,
    term_name: str,
    invoice_number: str,
    total_due: Decimal,
    amount_paid: Decimal,
    balance_due: Decimal,
    items: list[tuple[str, Decimal, Decimal]],
    payments: list[tuple[str, str, str, str | None, Decimal]],
    prior_arrears: list[tuple[str, str, str, Decimal]] | None = None,
    logo_bytes: bytes | None = None,
) -> bytes:
    """Renders a consolidated single-term receipt PDF containing all payments made so far."""
    buf = io.BytesIO()
    page_w, page_h = A4
    c = Canvas(buf, pagesize=A4)
    c.setTitle(f"Term Fee Receipt - {invoice_number}")

    margin = 18 * mm
    left_x = margin
    right_x = page_w - margin
    w = right_x - left_x
    y = page_h - margin

    # Header
    badge_size = 34
    _draw_school_badge(c, left_x, y, badge_size, school_name, logo_bytes)

    text_x = left_x + badge_size + 12
    c.setFillColor(_PETROL)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(text_x, y - 9, "CONSOLIDATED TERM FEE RECEIPT")
    c.setFillColor(_SLATE_900)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(text_x, y - 24, school_name[:60])
    if school_address:
        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica", 8.5)
        c.drawString(text_x, y - 36, school_address[:75])

    c.setFillColor(_PETROL)
    c.setFont("Courier-Bold", 10)
    c.drawRightString(right_x, y - 12, invoice_number)
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    c.drawRightString(right_x, y - 25, term_name[:32])

    y -= 48
    c.setStrokeColor(_BORDER)
    c.line(left_x, y, right_x, y)

    # Student metadata
    y -= 18
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    c.drawString(left_x, y, "Student")
    c.drawRightString(right_x, y, "Status")
    y -= 13
    c.setFillColor(_SLATE_900)
    c.setFont("Helvetica-Bold", 10)
    c.drawString(left_x, y, student_name[:50])
    if balance_due <= Decimal("0.00"):
        c.setFillColor(_EMERALD)
        c.drawRightString(right_x, y, "PAID IN FULL")
    else:
        c.setFillColor(_PETROL)
        c.drawRightString(right_x, y, "PARTIALLY PAID" if amount_paid > 0 else "UNPAID")
    y -= 12
    c.setFillColor(_SLATE_600)
    c.setFont("Courier", 8.5)
    c.drawString(left_x, y, admission_number)

    # Fee Items Breakdown
    if items:
        y -= 22
        c.setFillColor(_SLATE_900)
        c.setFont("Helvetica-Bold", 9)
        c.drawString(left_x, y, "Fee Breakdown")
        y -= 8
        tbl_h = 22 + len(items) * 18
        tbl_y = y - tbl_h
        c.setFillColor(colors.white)
        c.setStrokeColor(_BORDER)
        c.roundRect(left_x, tbl_y, w, tbl_h, 6, stroke=1, fill=1)
        c.setFillColor(_CANVAS_BG)
        c.rect(left_x + 0.5, y - 20, w - 1, 19.5, stroke=0, fill=1)
        c.line(left_x, y - 20, right_x, y - 20)

        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica-Bold", 8)
        c.drawString(left_x + 10, y - 13, "Fee Item")
        c.drawRightString(right_x - 165, y - 13, "Billed")
        c.drawRightString(right_x - 85, y - 13, "Paid")
        c.drawRightString(right_x - 10, y - 13, "Balance")

        ry = y - 33
        for idx, (desc, billed, paid) in enumerate(items):
            if idx > 0:
                c.setStrokeColor(_BORDER)
                c.line(left_x, ry + 12, right_x, ry + 12)
            bal = max(Decimal("0.00"), billed - paid)
            c.setFillColor(_SLATE_900)
            c.setFont("Helvetica", 8.5)
            c.drawString(left_x + 10, ry, desc[:42])
            c.drawRightString(right_x - 165, ry, _fmt_ngn(billed))
            c.drawRightString(right_x - 85, ry, _fmt_ngn(paid))
            c.setFont("Helvetica-Bold", 8.5)
            c.drawRightString(right_x - 10, ry, _fmt_ngn(bal))
            ry -= 18
        y = tbl_y

    # Payments Made So Far
    y -= 22
    c.setFillColor(_SLATE_900)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(left_x, y, "Payments Applied to This Term")
    y -= 8
    if not payments:
        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica", 8.5)
        c.drawString(left_x, y - 10, "No payments have been recorded for this term yet.")
        y -= 22
    else:
        pt_h = 22 + len(payments) * 18
        pt_y = y - pt_h
        c.setFillColor(colors.white)
        c.setStrokeColor(_BORDER)
        c.roundRect(left_x, pt_y, w, pt_h, 6, stroke=1, fill=1)
        c.setFillColor(_CANVAS_BG)
        c.rect(left_x + 0.5, y - 20, w - 1, 19.5, stroke=0, fill=1)
        c.line(left_x, y - 20, right_x, y - 20)

        c.setFillColor(_SLATE_600)
        c.setFont("Helvetica-Bold", 8)
        c.drawString(left_x + 10, y - 13, "Receipt #")
        c.drawString(left_x + 95, y - 13, "Date")
        c.drawString(left_x + 185, y - 13, "Channel")
        c.drawString(left_x + 275, y - 13, "Reference")
        c.drawRightString(right_x - 10, y - 13, "Amount")

        ry = y - 33
        for idx, (rcp, dt_str, chan, ref, amt) in enumerate(payments):
            if idx > 0:
                c.setStrokeColor(_BORDER)
                c.line(left_x, ry + 12, right_x, ry + 12)
            c.setFillColor(_SLATE_900)
            c.setFont("Courier", 8)
            c.drawString(left_x + 10, ry, rcp)
            c.setFont("Helvetica", 8)
            c.drawString(left_x + 95, ry, dt_str)
            c.drawString(left_x + 185, ry, chan.replace("_", " ")[:16])
            c.setFont("Courier", 7.5)
            c.drawString(left_x + 275, ry, (ref or "-")[:22])
            c.setFont("Helvetica-Bold", 8.5)
            c.drawRightString(right_x - 10, ry, _fmt_ngn(amt))
            ry -= 18
        y = pt_y

    # Prior-term / Prior-session Arrears (if any)
    if prior_arrears:
        y -= 18
        arr_h = 26 + len(prior_arrears) * 15
        arr_y = y - arr_h
        c.setFillColor(colors.HexColor("#FFFBEB"))
        c.setStrokeColor(colors.HexColor("#FDE68A"))
        c.roundRect(left_x, arr_y, w, arr_h, 6, stroke=1, fill=1)
        c.setFillColor(colors.HexColor("#92400E"))
        c.setFont("Helvetica-Bold", 8.5)
        c.drawString(left_x + 12, y - 16, "Outstanding from Previous Terms / Sessions")
        ay = y - 31
        c.setFont("Helvetica", 8)
        for sess_name, p_term, p_inv, p_bal in prior_arrears:
            c.drawString(left_x + 12, ay, f"{sess_name} - {p_term} ({p_inv})"[:58])
            c.setFont("Helvetica-Bold", 8)
            c.drawRightString(right_x - 12, ay, _fmt_ngn(p_bal))
            c.setFont("Helvetica", 8)
            ay -= 15
        y = arr_y

    # Summary Box
    y -= 18
    sum_h = 62
    sum_y = y - sum_h
    c.setFillColor(_CANVAS_BG)
    c.setStrokeColor(_BORDER)
    c.roundRect(left_x, sum_y, w, sum_h, 6, stroke=1, fill=1)

    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 8.5)
    c.drawString(left_x + 12, y - 16, "Total Term Bill")
    c.drawRightString(right_x - 12, y - 16, _fmt_ngn(total_due))
    c.drawString(left_x + 12, y - 31, "Total Paid So Far")
    c.setFillColor(_PETROL)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawRightString(right_x - 12, y - 31, _fmt_ngn(amount_paid))
    c.setStrokeColor(_BORDER)
    c.line(left_x + 12, y - 39, right_x - 12, y - 39)
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica", 9)
    c.drawString(left_x + 12, y - 53, "Remaining Balance")
    c.setFillColor(_EMERALD if balance_due <= Decimal("0.00") else _SLATE_900)
    c.setFont("Helvetica-Bold", 9.5)
    c.drawRightString(
        right_x - 12,
        y - 53,
        "NGN 0.00 - Cleared" if balance_due <= Decimal("0.00") else _fmt_ngn(balance_due),
    )

    # Centered QR + Footer
    qr_payload = json.dumps(
        {
            "invoice": invoice_number,
            "student": admission_number,
            "paid": str(amount_paid),
            "balance": str(balance_due),
        },
        separators=(",", ":"),
    )
    qr_size = 72
    qr_y = sum_y - 18 - qr_size
    _draw_stylized_qr(c, qr_payload, (page_w - qr_size) / 2, qr_y, qr_size)

    footer_y = qr_y - 24
    mid = page_w / 2
    c.setFillColor(_SLATE_400)
    c.setFont("Helvetica", 8)
    c.drawRightString(mid - 3, footer_y, "Powered by")
    _draw_olive_logo(c, mid + 1, footer_y - 3, 11)
    c.setFillColor(_SLATE_600)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(mid + 14, footer_y, "Olive")

    c.showPage()
    c.save()
    return buf.getvalue()


async def build_term_statement_pdf(
    *,
    school_name: str,
    school_address: str | None,
    student_name: str,
    admission_number: str,
    term_name: str,
    invoice_number: str,
    total_due: Decimal,
    amount_paid: Decimal,
    balance_due: Decimal,
    items: list[tuple[str, Decimal, Decimal]],
    payments: list[tuple[str, str, str, str | None, Decimal]],
    prior_arrears: list[tuple[str, str, str, Decimal]] | None = None,
    school_logo_path: str | None = None,
    logo_bytes: bytes | None = None,
) -> bytes:
    """Renders a consolidated term receipt PDF in a worker thread."""
    if logo_bytes is None and school_logo_path:
        logo_bytes = await load_school_logo_bytes(school_logo_path)
    return await asyncio.to_thread(
        _render_term_statement_pdf_sync,
        school_name=school_name,
        school_address=school_address,
        student_name=student_name,
        admission_number=admission_number,
        term_name=term_name,
        invoice_number=invoice_number,
        total_due=total_due,
        amount_paid=amount_paid,
        balance_due=balance_due,
        items=items,
        payments=payments,
        prior_arrears=prior_arrears,
        logo_bytes=logo_bytes,
    )
