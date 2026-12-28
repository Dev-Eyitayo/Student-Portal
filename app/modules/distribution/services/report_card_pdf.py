"""Server-side PDF generation for verified student report cards."""

from __future__ import annotations

import asyncio
import io
from decimal import Decimal

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader, simpleSplit
from reportlab.pdfgen.canvas import Canvas

from app.modules.common.pdf_utils import (
    BORDER,
    CANVAS_BG,
    EMERALD,
    PETROL,
    PETROL_LIGHT,
    ROSE,
    SLATE_400,
    SLATE_600,
    SLATE_700,
    SLATE_900,
    draw_olive_logo,
    draw_school_badge,
    draw_stylized_qr,
    load_storage_asset_bytes,
    school_initials,
)
from app.modules.distribution.schemas import VerifiedReportCardResponse


def _format_ordinal(pos: int | None) -> str:
    if not pos or pos <= 0:
        return "-"
    mod100 = pos % 100
    if 11 <= mod100 <= 13:
        return f"{pos}th"
    return f"{pos}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(pos % 10, 'th') }"


def _format_promotion_label(decision: str | None) -> str | None:
    if not decision:
        return None
    mapping = {
        "PROMOTED": "Promoted",
        "PROMOTED_ON_TRIAL": "Promoted on Trial",
        "REPEATING": "Repeating",
    }
    return mapping.get(decision.upper(), decision)


def _fmt_num(val: Decimal | str | float | int | None, decimals: int = 0) -> str:
    d = Decimal(str(val or 0))
    if decimals == 0:
        return f"{d:.0f}" if d == d.to_integral_value() else f"{d:.1f}"
    return f"{d:.{decimals}f}"


def _draw_signature_image(
    c: Canvas,
    img_bytes: bytes | None,
    right_x: float,
    bottom_y: float,
    max_w: float = 72,
    max_h: float = 24,
) -> None:
    if not img_bytes:
        return
    try:
        img = ImageReader(io.BytesIO(img_bytes))
        c.drawImage(
            img,
            right_x - max_w,
            bottom_y,
            width=max_w,
            height=max_h,
            preserveAspectRatio=True,
            anchor="se",
            mask="auto",
        )
    except Exception:
        return


def _draw_page_footer(c: Canvas, left_x: float, right_x: float, y: float) -> None:
    center_x = (left_x + right_x) / 2
    c.setFillColor(SLATE_400)
    c.setFont("Helvetica", 7.5)
    pw_w = c.stringWidth("Powered by", "Helvetica", 7.5)
    ol_w = c.stringWidth("Olive", "Helvetica-Bold", 8)
    total_w = pw_w + 4 + 10 + 3 + ol_w
    sx = center_x - total_w / 2
    c.drawString(sx, y, "Powered by")
    draw_olive_logo(c, sx + pw_w + 4, y - 2, 10)
    c.setFillColor(SLATE_700)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(sx + pw_w + 4 + 10 + 3, y, "Olive")


def _draw_table_header(
    c: Canvas,
    x: float,
    top_y: float,
    width: float,
    cols: list[tuple[str, float, str]],
) -> float:
    row_h = 21
    c.setFillColor(PETROL)
    c.rect(x, top_y - row_h, width, row_h, stroke=0, fill=1)
    c.setFillColor(colors.white)
    c.setFont("Helvetica-Bold", 7.8)
    cx = x
    for label, col_w, align in cols:
        if align == "left":
            c.drawString(cx + 7, top_y - 13.5, label)
        elif align == "right":
            c.drawRightString(cx + col_w - 7, top_y - 13.5, label)
        else:
            c.drawCentredString(cx + col_w / 2, top_y - 13.5, label)
        cx += col_w
    return top_y - row_h


def build_report_card_pdf(
    report: VerifiedReportCardResponse,
    *,
    school_logo_bytes: bytes | None = None,
    stamp_bytes: bytes | None = None,
    principal_sig_bytes: bytes | None = None,
    teacher_sig_bytes: bytes | None = None,
    next_term_begins: str | None = None,
) -> bytes:
    """Renders an official A4 report card PDF matching Olive's design language."""
    buf = io.BytesIO()
    page_w, page_h = A4
    c = Canvas(buf, pagesize=A4)
    c.setTitle(
        f"Report Card - {report.student.full_name} ({report.student.academic_session} {report.student.term})"
    )

    margin = 16 * mm
    left_x = margin
    right_x = page_w - margin
    content_w = right_x - left_x
    top_y = page_h - margin

    is_primary = report.school.school_type.upper() == "PRIMARY"
    show_subject_pos = any(s.subject_position is not None for s in report.subject_breakdown)
    promotion_label = _format_promotion_label(report.summary.promotion_decision)

    # ── School Header ────────────────────────────────────────────────────────
    y = top_y
    badge_size = 38
    draw_school_badge(c, left_x, y, badge_size, report.school.name, school_logo_bytes)

    # Student initials badge on right
    c.setFillColor(CANVAS_BG)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.roundRect(right_x - badge_size, y - badge_size, badge_size, badge_size, 6, stroke=1, fill=1)
    c.setFillColor(SLATE_700)
    c.setFont("Helvetica-Bold", 11)
    c.drawCentredString(
        right_x - badge_size / 2,
        y - badge_size / 2 - 4,
        school_initials(report.student.full_name),
    )

    center_x = (left_x + right_x) / 2
    c.setFillColor(PETROL)
    c.setFont("Helvetica-Bold", 14)
    c.drawCentredString(center_x, y - 13, report.school.name[:68])

    addr_parts = [p for p in (report.school.address, report.school.city, report.school.state) if p]
    if addr_parts:
        c.setFillColor(SLATE_600)
        c.setFont("Helvetica", 8)
        c.drawCentredString(center_x, y - 24, ", ".join(addr_parts)[:85])

    c.setFillColor(SLATE_900)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawCentredString(
        center_x,
        y - 36,
        f"{report.student.term.upper()} REPORT CARD · {report.student.academic_session}",
    )

    y -= badge_size + 10
    c.setStrokeColor(PETROL)
    c.setLineWidth(1.6)
    c.line(left_x, y, right_x, y)
    y -= 12

    # ── Student Metadata Grid (3x2) ──────────────────────────────────────────
    meta_h = 64
    meta_bottom = y - meta_h
    c.setFillColor(colors.white)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.roundRect(left_x, meta_bottom, content_w, meta_h, 6, stroke=1, fill=1)

    col_w3 = content_w / 3
    mid_y = y - meta_h / 2
    c.line(left_x, mid_y, right_x, mid_y)
    c.line(left_x + col_w3, meta_bottom, left_x + col_w3, y)
    c.line(left_x + 2 * col_w3, meta_bottom, left_x + 2 * col_w3, y)

    class_arm_val = report.student.class_group
    if not is_primary and report.student.department:
        class_arm_val = f"{class_arm_val} · {report.student.department}"

    att_val = (
        f"Opened: {report.attendance.times_school_opened} · "
        f"Present: {report.attendance.times_present} · "
        f"Absent: {report.attendance.times_absent}"
    )

    meta_cells = [
        (0, 0, "PUPIL NAME" if is_primary else "STUDENT NAME", report.student.full_name),
        (0, 1, "ADMISSION NUMBER", report.student.admission_number),
        (0, 2, "CLASS ARM", class_arm_val),
        (1, 0, "LEVEL", report.student.academic_level),
        (1, 1, "SESSION / TERM", f"{report.student.academic_session} · {report.student.term}"),
        (1, 2, "ATTENDANCE", att_val),
    ]
    for r_idx, c_idx, lbl, val in meta_cells:
        cx = left_x + c_idx * col_w3 + 9
        cy = (y if r_idx == 0 else mid_y) - 11
        c.setFillColor(SLATE_400)
        c.setFont("Helvetica-Bold", 6.5)
        c.drawString(cx, cy, lbl)
        c.setFillColor(SLATE_900)
        c.setFont("Helvetica-Bold", 8.2)
        c.drawString(cx, cy - 12, str(val)[:34])

    y = meta_bottom - 12

    # ── Subject Breakdown Table ──────────────────────────────────────────────
    fixed_cols: list[tuple[str, float, str]] = [
        ("CA", 36, "center"),
        ("Exam", 38, "center"),
        ("Total /100", 52, "center"),
        ("Grade", 36, "center"),
    ]
    if show_subject_pos:
        fixed_cols.append(("Pos", 38, "center"))
    fixed_cols.append(("Class Avg", 48, "center"))
    fixed_cols.append(("Remark", 76, "right"))

    fixed_w = sum(w for _, w, _ in fixed_cols)
    subj_w = content_w - fixed_w
    cols: list[tuple[str, float, str]] = [("Subject", subj_w, "left"), *fixed_cols]

    y = _draw_table_header(c, left_x, y, content_w, cols)

    total_ca = Decimal("0")
    total_exam = Decimal("0")
    total_class_avg = Decimal("0")

    for idx, subj in enumerate(report.subject_breakdown):
        total_ca += Decimal(str(subj.test_score or 0))
        total_exam += Decimal(str(subj.exam_score or 0))
        total_class_avg += Decimal(str(subj.class_average or 0))

        name_lines = simpleSplit(subj.subject_name, "Helvetica-Bold", 8, subj_w - 14) or [
            subj.subject_name
        ]
        row_h = max(19, 9 + len(name_lines) * 10)

        if y - row_h < margin + 52:
            _draw_page_footer(c, left_x, right_x, margin - 4)
            c.showPage()
            y = page_h - margin
            c.setFillColor(PETROL)
            c.setFont("Helvetica-Bold", 9)
            c.drawString(
                left_x,
                y - 10,
                f"{report.student.full_name} ({report.student.admission_number}) — Continued",
            )
            y -= 18
            y = _draw_table_header(c, left_x, y, content_w, cols)

        c.setFillColor(CANVAS_BG if idx % 2 == 1 else colors.white)
        c.rect(left_x, y - row_h, content_w, row_h, stroke=0, fill=1)
        c.setStrokeColor(BORDER)
        c.setLineWidth(0.5)
        c.line(left_x, y - row_h, right_x, y - row_h)
        c.line(left_x, y - row_h, left_x, y)
        c.line(right_x, y - row_h, right_x, y)

        # Subject name
        c.setFillColor(SLATE_900)
        c.setFont("Helvetica-Bold", 8)
        for l_i, line_txt in enumerate(name_lines):
            c.drawString(left_x + 7, y - 12.5 - l_i * 10, line_txt)

        # Numeric & text columns
        row_vals: list[tuple[str, str, str]] = [
            (_fmt_num(subj.test_score), "Helvetica", "SLATE_700"),
            (_fmt_num(subj.exam_score), "Helvetica", "SLATE_700"),
            (_fmt_num(subj.total_score), "Helvetica-Bold", "SLATE_900"),
            (subj.grade, "Helvetica-Bold", "SLATE_900"),
        ]
        if show_subject_pos:
            row_vals.append((_format_ordinal(subj.subject_position), "Helvetica", "SLATE_700"))
        row_vals.append((f"{Decimal(str(subj.class_average or 0)):.1f}", "Helvetica", "SLATE_600"))
        row_vals.append((subj.remark[:18], "Helvetica", "SLATE_700"))

        cx = left_x + subj_w
        text_y = y - 12.5
        for (_, col_w, align), (val_txt, font_name, tone) in zip(fixed_cols, row_vals, strict=True):
            c.setFont(font_name, 8)
            c.setFillColor(
                SLATE_900
                if tone == "SLATE_900"
                else SLATE_600
                if tone == "SLATE_600"
                else SLATE_700
            )
            if align == "right":
                c.drawRightString(cx + col_w - 7, text_y, val_txt)
            else:
                c.drawCentredString(cx + col_w / 2, text_y, val_txt)
            cx += col_w

        y -= row_h

    # Term summary footer row
    sum_row_h = 21
    c.setFillColor(PETROL_LIGHT)
    c.rect(left_x, y - sum_row_h, content_w, sum_row_h, stroke=0, fill=1)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.rect(left_x, y - sum_row_h, content_w, sum_row_h, stroke=1, fill=0)

    avg_class_score = (
        f"{(total_class_avg / len(report.subject_breakdown)):.1f}%"
        if report.subject_breakdown
        else "-"
    )
    c.setFillColor(SLATE_900)
    c.setFont("Helvetica-Bold", 8)
    c.drawString(left_x + 7, y - 13.5, "Term summary")

    sum_vals: list[str] = [
        _fmt_num(total_ca),
        _fmt_num(total_exam),
        f"{_fmt_num(report.summary.total_obtained)} / {_fmt_num(report.summary.total_obtainable)}",
        "-",
    ]
    if show_subject_pos:
        sum_vals.append("-")
    sum_vals.append(avg_class_score)
    sum_vals.append(f"Avg: {Decimal(str(report.summary.percentage or 0)):.1f}%")

    cx = left_x + subj_w
    for (_, col_w, align), val_txt in zip(fixed_cols, sum_vals, strict=True):
        if align == "right":
            c.drawRightString(cx + col_w - 7, y - 13.5, val_txt)
        else:
            c.drawCentredString(cx + col_w / 2, y - 13.5, val_txt)
        cx += col_w

    y -= sum_row_h + 12

    # Ensure enough vertical space for summary cards + remarks + verification footer
    if y < margin + 215:
        _draw_page_footer(c, left_x, right_x, margin - 4)
        c.showPage()
        y = page_h - margin

    # ── Summary Metric Boxes ─────────────────────────────────────────────────
    metrics: list[tuple[str, str, colors.Color]] = [
        ("CLASS AVERAGE", avg_class_score, SLATE_900),
        (
            "PUPIL AVERAGE" if is_primary else "STUDENT AVERAGE",
            f"{Decimal(str(report.summary.percentage or 0)):.1f}%",
            SLATE_900,
        ),
    ]

    promo_color = (
        EMERALD
        if promotion_label == "Promoted"
        else ROSE
        if promotion_label == "Repeating"
        else SLATE_900
    )
    metrics.append(
        (
            "PROMOTION STATUS" if promotion_label else "SUBJECTS TAKEN",
            promotion_label or str(report.summary.total_subjects),
            promo_color,
        )
    )

    m_h = 40
    m_bottom = y - m_h
    c.setFillColor(colors.white)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.roundRect(left_x, m_bottom, content_w, m_h, 6, stroke=1, fill=1)

    m_w = content_w / len(metrics)
    for m_i, (m_lbl, m_val, m_col) in enumerate(metrics):
        mx = left_x + m_i * m_w
        if m_i > 0:
            c.setStrokeColor(BORDER)
            c.line(mx, m_bottom, mx, y)
        c.setFillColor(SLATE_400)
        c.setFont("Helvetica-Bold", 6.3)
        c.drawCentredString(mx + m_w / 2, y - 13, m_lbl)
        c.setFillColor(m_col)
        c.setFont("Helvetica-Bold", 11)
        c.drawCentredString(mx + m_w / 2, y - 29, m_val)

    y = m_bottom - 12

    # ── Remarks & Signatures ─────────────────────────────────────────────────
    half_w = content_w / 2
    teacher_text = report.summary.class_teacher_comment or "No remark recorded."
    principal_text = report.summary.principal_comment or "No remark recorded."
    t_lines = simpleSplit(teacher_text, "Helvetica-Oblique", 8.2, half_w - 20)[:4]
    p_lines = simpleSplit(principal_text, "Helvetica-Oblique", 8.2, half_w - 20)[:4]
    rem_h = max(66, 36 + max(len(t_lines), len(p_lines)) * 11)
    rem_bottom = y - rem_h

    c.setFillColor(colors.white)
    c.setStrokeColor(BORDER)
    c.setLineWidth(0.8)
    c.roundRect(left_x, rem_bottom, content_w, rem_h, 6, stroke=1, fill=1)
    c.line(left_x + half_w, rem_bottom, left_x + half_w, y)

    # Teacher remark
    c.setFillColor(SLATE_400)
    c.setFont("Helvetica-Bold", 6.5)
    c.drawString(left_x + 10, y - 12, "CLASS TEACHER'S REMARK")
    c.setFillColor(SLATE_700)
    c.setFont("Helvetica-Oblique", 8.2)
    for l_i, line_txt in enumerate(t_lines):
        c.drawString(left_x + 10, y - 25 - l_i * 11, line_txt)
    _draw_signature_image(c, teacher_sig_bytes, left_x + half_w - 10, rem_bottom + 6)

    # Principal remark
    c.setFillColor(SLATE_400)
    c.setFont("Helvetica-Bold", 6.5)
    c.drawString(
        left_x + half_w + 10,
        y - 12,
        "HEAD TEACHER'S REMARK" if is_primary else "PRINCIPAL'S REMARK",
    )
    c.setFillColor(SLATE_700)
    c.setFont("Helvetica-Oblique", 8.2)
    for l_i, line_txt in enumerate(p_lines):
        c.drawString(left_x + half_w + 10, y - 25 - l_i * 11, line_txt)
    _draw_signature_image(c, principal_sig_bytes, right_x - 10, rem_bottom + 6)

    y = rem_bottom - 14

    # ── Verification Footer ──────────────────────────────────────────────────
    qr_size = 50
    qr_y = y - qr_size - 5
    draw_stylized_qr(c, report.verification.qr_payload, left_x + 5, qr_y, qr_size)

    vx = left_x + qr_size + 18
    c.setFillColor(EMERALD)
    c.setFont("Helvetica-Bold", 8.5)
    c.drawString(vx, y - 16, "Authenticity verification")
    c.setFillColor(SLATE_600)
    c.setFont("Helvetica", 7.8)
    c.drawString(vx, y - 28, "Scan this QR code to verify this official school record.")
    c.setFillColor(SLATE_400)
    c.setFont("Courier", 6.8)
    c.drawString(vx, y - 40, report.verification.qr_payload[:46])

    if next_term_begins:
        c.setFillColor(SLATE_400)
        c.setFont("Helvetica-Bold", 6.5)
        c.drawCentredString(right_x - 145, y - 20, "NEXT TERM BEGINS")
        c.setFillColor(SLATE_900)
        c.setFont("Helvetica-Bold", 8.5)
        c.drawCentredString(right_x - 145, y - 32, next_term_begins[:24])

    if stamp_bytes:
        _draw_signature_image(c, stamp_bytes, right_x, qr_y + 4, max_w=86, max_h=44)
    else:
        c.saveState()
        c.translate(right_x - 52, qr_y + 24)
        c.rotate(3)
        c.setStrokeColor(PETROL)
        c.setLineWidth(1.4)
        c.rect(-48, -12, 96, 24, stroke=1, fill=0)
        c.setFillColor(PETROL)
        c.setFont("Helvetica-Bold", 7)
        c.drawCentredString(0, -2.5, "OFFICIAL SCHOOL RECORD")
        c.restoreState()

    _draw_page_footer(c, left_x, right_x, margin - 4)

    c.showPage()
    c.save()
    return buf.getvalue()


async def render_verified_report_card_pdf(
    report: VerifiedReportCardResponse,
    *,
    next_term_begins: str | None = None,
) -> bytes:
    """Fetches school/signature assets concurrently and renders the report card PDF."""
    logo_bytes, stamp_bytes, principal_sig_bytes, teacher_sig_bytes = await asyncio.gather(
        load_storage_asset_bytes(report.school.logo_url),
        load_storage_asset_bytes(report.school.stamp_url),
        load_storage_asset_bytes(report.school.principal_signature_url),
        load_storage_asset_bytes(report.summary.class_teacher_signature_url),
    )
    return await asyncio.to_thread(
        build_report_card_pdf,
        report,
        school_logo_bytes=logo_bytes,
        stamp_bytes=stamp_bytes,
        principal_sig_bytes=principal_sig_bytes,
        teacher_sig_bytes=teacher_sig_bytes,
        next_term_begins=next_term_begins,
    )
