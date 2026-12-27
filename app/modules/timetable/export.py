"""Server-side XLSX, PDF, and DOCX exporters for school timetables."""

from __future__ import annotations

from html import escape as html_escape
from io import BytesIO
from typing import Any

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Mm, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

DAY_NAMES: dict[int, str] = {
    1: "Monday",
    2: "Tuesday",
    3: "Wednesday",
    4: "Thursday",
    5: "Friday",
    6: "Saturday",
    7: "Sunday",
}

_SLOT_BG_HEX: dict[str, str] = {
    "ASSEMBLY": "F3F1EC",
    "SHORT_BREAK": "FEF3C7",
    "LONG_BREAK": "FDE68A",
    "CLUBS_SPORTS": "EDF5F7",
    "PREP": "F1F5F9",
}

_SLOT_FG_HEX: dict[str, str] = {
    "ASSEMBLY": "475569",
    "SHORT_BREAK": "92400E",
    "LONG_BREAK": "78350F",
    "CLUBS_SPORTS": "0F4C5C",
    "PREP": "475569",
}


def _short_time(value: Any) -> str:
    return str(value)[:5]


def _entry_teachers_text(entry: Any) -> str:
    names = getattr(entry, "teacher_names", None) or []
    if len(names) > 1:
        return ", ".join(names)
    return getattr(entry, "teacher_name", None) or ""


def _entry_subject_text(entry: Any) -> str:
    is_double = bool(getattr(entry, "is_double_period_part", False))
    return f"{entry.subject_code} [2×]" if is_double else entry.subject_code


def _entry_label(entry: Any, *, is_teacher_view: bool = False) -> str:
    lines = [_entry_subject_text(entry)]
    secondary = (
        entry.class_group_name
        if is_teacher_view
        else (_entry_teachers_text(entry) or entry.class_group_name)
    )
    if secondary:
        lines.append(secondary)
    if entry.room_name:
        lines.append(entry.room_name)
    return "\n".join(lines)


def _group_slots_by_day(slots: list[Any]) -> tuple[list[int], dict[int, list[Any]]]:
    days = sorted({s.day_of_week for s in slots})
    by_day = {
        day: sorted((s for s in slots if s.day_of_week == day), key=lambda s: s.period_order)
        for day in days
    }
    return days, by_day


def _apply_xlsx_sheet_header(
    ws: Any,
    *,
    title: str,
    subtitle: str,
    col_count: int,
) -> int:
    """Write title + subtitle rows and return the starting table row (1-indexed)."""
    end_col = max(col_count, 2)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=end_col)
    title_cell = ws.cell(row=1, column=1, value=title)
    title_cell.font = Font(name="Calibri", size=14, bold=True, color="0F4C5C")
    title_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 24

    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=end_col)
    sub_cell = ws.cell(row=2, column=1, value=subtitle)
    sub_cell.font = Font(name="Calibri", size=10, color="475569")
    sub_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[2].height = 18

    ws.row_dimensions[3].height = 8
    return 4


def _configure_xlsx_print(ws: Any, *, landscape: bool = True, paper_a3: bool = False) -> None:
    ws.views.sheetView[0].showGridLines = True
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE if landscape else ws.ORIENTATION_PORTRAIT
    ws.page_setup.paperSize = ws.PAPERSIZE_A3 if paper_a3 else ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0


def build_timetable_xlsx(
    *,
    school_name: str,
    title: str,
    subtitle: str,
    slots: list[Any],
    entries: list[Any],
    scope: str,
    class_groups: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a formatted XLSX workbook for master, class-arm, or teacher timetables."""
    wb = Workbook()
    # Remove default sheet once we populate real sheets
    default_ws = wb.active

    thin_side = Side(style="thin", color="CBD5E1")
    cell_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    header_fill = PatternFill(start_color="0F4C5C", end_color="0F4C5C", fill_type="solid")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    label_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    label_font = Font(name="Calibri", size=10, bold=True, color="0F172A")
    day_banner_fill = PatternFill(start_color="E2E8F0", end_color="E2E8F0", fill_type="solid")
    day_banner_font = Font(name="Calibri", size=11, bold=True, color="0F4C5C")
    body_font = Font(name="Calibri", size=9.5, color="0F172A")
    empty_font = Font(name="Calibri", size=9.5, color="94A3B8")

    center_wrap = Alignment(horizontal="center", vertical="center", wrap_text=True)
    left_wrap = Alignment(horizontal="left", vertical="center", wrap_text=True)

    days, slots_by_day = _group_slots_by_day(slots)

    if scope == "master":
        groups = class_groups or []
        entry_lookup = {(str(e.class_group_id), str(e.timetable_slot_id)): e for e in entries}

        if not days:
            ws = wb.create_sheet(title="Timetable")
            _apply_xlsx_sheet_header(
                ws,
                title=f"{school_name} — {title}",
                subtitle=subtitle,
                col_count=4,
            )
            empty_c = ws.cell(row=4, column=1, value="No timetable slots found for this selection.")
            empty_c.font = empty_font
            _configure_xlsx_print(ws, landscape=True, paper_a3=True)

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]
            ws = wb.create_sheet(title=day_name[:31])
            col_count = 1 + len(day_slots)
            row_idx = _apply_xlsx_sheet_header(
                ws,
                title=f"{school_name} — {title} ({day_name})",
                subtitle=subtitle,
                col_count=col_count,
            )

            # Column header row
            arm_hdr = ws.cell(row=row_idx, column=1, value="Class Arm")
            arm_hdr.fill = header_fill
            arm_hdr.font = header_font
            arm_hdr.alignment = center_wrap
            arm_hdr.border = cell_border

            for col_offset, slot in enumerate(day_slots, start=2):
                hdr_text = (
                    f"{slot.label}\n{_short_time(slot.start_time)}–{_short_time(slot.end_time)}"
                )
                c = ws.cell(row=row_idx, column=col_offset, value=hdr_text)
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    fg = _SLOT_FG_HEX.get(slot.slot_type, "475569")
                    c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")
                    c.font = Font(name="Calibri", size=9.5, bold=True, color=fg)
                else:
                    c.fill = header_fill
                    c.font = header_font
                c.alignment = center_wrap
                c.border = cell_border
            ws.row_dimensions[row_idx].height = 32
            ws.freeze_panes = ws.cell(row=row_idx + 1, column=2)
            row_idx += 1

            for cg in groups:
                cg_id = str(cg["id"])
                arm_cell = ws.cell(row=row_idx, column=1, value=cg["display_name"])
                arm_cell.fill = label_fill
                arm_cell.font = label_font
                arm_cell.alignment = left_wrap
                arm_cell.border = cell_border
                max_lines = 1

                for col_offset, slot in enumerate(day_slots, start=2):
                    c = ws.cell(row=row_idx, column=col_offset)
                    c.border = cell_border
                    c.alignment = center_wrap
                    if slot.slot_type != "TEACHING":
                        bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                        fg = _SLOT_FG_HEX.get(slot.slot_type, "475569")
                        c.value = "—"
                        c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")
                        c.font = Font(name="Calibri", size=8.5, bold=True, color=fg)
                    else:
                        entry = entry_lookup.get((cg_id, str(slot.id)))
                        if entry:
                            text_val = _entry_label(entry, is_teacher_view=False)
                            c.value = text_val
                            c.font = body_font
                            max_lines = max(max_lines, text_val.count("\n") + 1)
                        else:
                            c.value = "—"
                            c.font = empty_font
                ws.row_dimensions[row_idx].height = max(38, 15 * max_lines + 8)
                row_idx += 1

            ws.column_dimensions["A"].width = 24
            for col_offset in range(2, col_count + 1):
                ws.column_dimensions[get_column_letter(col_offset)].width = 20
            _configure_xlsx_print(ws, landscape=True, paper_a3=True)
    else:
        # Single schedule (class_group or teacher): one sheet with per-day tables
        ws = wb.create_sheet(title="Timetable")
        max_cols = max((len(slots_by_day[d]) for d in days), default=1) + 1
        row_idx = _apply_xlsx_sheet_header(
            ws,
            title=f"{school_name} — {title}",
            subtitle=subtitle,
            col_count=max_cols,
        )
        if not days:
            empty_c = ws.cell(
                row=row_idx, column=1, value="No timetable slots found for this selection."
            )
            empty_c.font = empty_font
        entry_by_slot = {str(slot_entry.timetable_slot_id): slot_entry for slot_entry in entries}
        is_teacher = scope == "teacher"

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]
            end_col = max(1 + len(day_slots), 2)

            ws.merge_cells(start_row=row_idx, start_column=1, end_row=row_idx, end_column=end_col)
            day_hdr = ws.cell(row=row_idx, column=1, value=day_name)
            day_hdr.fill = day_banner_fill
            day_hdr.font = day_banner_font
            day_hdr.alignment = left_wrap
            ws.row_dimensions[row_idx].height = 20
            row_idx += 1

            # Slot header row
            c0 = ws.cell(row=row_idx, column=1, value="Day")
            c0.fill = header_fill
            c0.font = header_font
            c0.alignment = center_wrap
            c0.border = cell_border

            for col_offset, slot in enumerate(day_slots, start=2):
                c = ws.cell(
                    row=row_idx,
                    column=col_offset,
                    value=f"{slot.label}\n{_short_time(slot.start_time)}–{_short_time(slot.end_time)}",
                )
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    fg = _SLOT_FG_HEX.get(slot.slot_type, "475569")
                    c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")
                    c.font = Font(name="Calibri", size=9.5, bold=True, color=fg)
                else:
                    c.fill = header_fill
                    c.font = header_font
                c.alignment = center_wrap
                c.border = cell_border
            ws.row_dimensions[row_idx].height = 28
            row_idx += 1

            # Data row
            d_cell = ws.cell(row=row_idx, column=1, value=day_name)
            d_cell.fill = label_fill
            d_cell.font = label_font
            d_cell.alignment = left_wrap
            d_cell.border = cell_border
            max_lines = 1

            for col_offset, slot in enumerate(day_slots, start=2):
                c = ws.cell(row=row_idx, column=col_offset)
                c.border = cell_border
                c.alignment = center_wrap
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    fg = _SLOT_FG_HEX.get(slot.slot_type, "475569")
                    c.value = slot.label
                    c.fill = PatternFill(start_color=bg, end_color=bg, fill_type="solid")
                    c.font = Font(name="Calibri", size=8.5, bold=True, color=fg)
                else:
                    entry = entry_by_slot.get(str(slot.id))
                    if entry:
                        text_val = _entry_label(entry, is_teacher_view=is_teacher)
                        c.value = text_val
                        c.font = body_font
                        max_lines = max(max_lines, text_val.count("\n") + 1)
                    else:
                        c.value = "—"
                        c.font = empty_font
            ws.row_dimensions[row_idx].height = max(42, 15 * max_lines + 8)
            row_idx += 2  # Blank spacer row between days

        ws.column_dimensions["A"].width = 18
        for col_offset in range(2, max_cols + 1):
            ws.column_dimensions[get_column_letter(col_offset)].width = 20
        _configure_xlsx_print(ws, landscape=True, paper_a3=False)

    if len(wb.worksheets) > 1:
        wb.remove(default_ws)
    else:
        default_ws.title = "Timetable"

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _set_docx_cell_shading(cell: Any, fill_hex: str) -> None:
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_docx_cell_margins(
    cell: Any, top: int = 80, bottom: int = 80, left: int = 90, right: int = 90
) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = OxmlElement("w:tcMar")
    for side, val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        node = OxmlElement(f"w:{side}")
        node.set(qn("w:w"), str(val))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)
    tc_pr.append(tc_mar)


def _set_docx_table_borders(table: Any, color: str = "CBD5E1") -> None:
    tbl_pr = table._tbl.tblPr
    borders = parse_xml(
        f"<w:tblBorders {nsdecls('w')}>"
        f'<w:top w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:left w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:bottom w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:right w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="{color}"/>'
        f"</w:tblBorders>"
    )
    tbl_pr.append(borders)


def _mark_docx_row_header(row: Any) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:tblHeader"))
    tr_pr.append(OxmlElement("w:cantSplit"))


def _mark_docx_row_cant_split(row: Any) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    tr_pr.append(OxmlElement("w:cantSplit"))


def _write_docx_cell(
    cell: Any,
    text: str,
    *,
    bold: bool = False,
    font_size_pt: float = 8.0,
    color_rgb: RGBColor = RGBColor(0x0F, 0x17, 0x2A),
    bg_hex: str | None = None,
    align: WD_ALIGN_PARAGRAPH = WD_ALIGN_PARAGRAPH.CENTER,
) -> None:
    cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    _set_docx_cell_margins(cell)
    if bg_hex:
        _set_docx_cell_shading(cell, bg_hex)
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_before = Pt(0)
    p.paragraph_format.space_after = Pt(0)
    run = p.add_run(text)
    run.bold = bold
    run.font.size = Pt(font_size_pt)
    run.font.color.rgb = color_rgb


def build_timetable_docx(
    *,
    school_name: str,
    title: str,
    subtitle: str,
    slots: list[Any],
    entries: list[Any],
    scope: str,
    class_groups: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a landscape A3 (master) or A4 (single) DOCX timetable."""
    doc = Document()
    section = doc.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    if scope == "master":
        section.page_width = Mm(420)
        section.page_height = Mm(297)
    else:
        section.page_width = Mm(297)
        section.page_height = Mm(210)
    section.top_margin = Mm(12)
    section.bottom_margin = Mm(12)
    section.left_margin = Mm(12)
    section.right_margin = Mm(12)

    title_p = doc.add_paragraph()
    title_p.paragraph_format.space_after = Pt(2)
    r_title = title_p.add_run(f"{school_name} — {title}")
    r_title.bold = True
    r_title.font.size = Pt(14)
    r_title.font.color.rgb = RGBColor(0x0F, 0x4C, 0x5C)

    sub_p = doc.add_paragraph()
    sub_p.paragraph_format.space_after = Pt(8)
    r_sub = sub_p.add_run(subtitle)
    r_sub.font.size = Pt(9.5)
    r_sub.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

    days, slots_by_day = _group_slots_by_day(slots)
    white = RGBColor(0xFF, 0xFF, 0xFF)
    dark = RGBColor(0x0F, 0x17, 0x2A)
    muted = RGBColor(0x94, 0xA3, 0xB8)

    if scope == "master":
        groups = class_groups or []
        entry_lookup = {(str(e.class_group_id), str(e.timetable_slot_id)): e for e in entries}
        printable_w_mm = 420 - 24
        first_col_mm = 36

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]

            h_p = doc.add_paragraph()
            h_p.paragraph_format.space_before = Pt(8)
            h_p.paragraph_format.space_after = Pt(3)
            h_p.paragraph_format.keep_with_next = True
            h_run = h_p.add_run(day_name)
            h_run.bold = True
            h_run.font.size = Pt(11)
            h_run.font.color.rgb = RGBColor(0x0F, 0x4C, 0x5C)

            table = doc.add_table(rows=1 + len(groups), cols=1 + len(day_slots))
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = False
            _set_docx_table_borders(table)

            slot_col_mm = (printable_w_mm - first_col_mm) / max(len(day_slots), 1)
            table.columns[0].width = Mm(first_col_mm)
            for idx in range(1, 1 + len(day_slots)):
                table.columns[idx].width = Mm(slot_col_mm)

            hdr_row = table.rows[0]
            _mark_docx_row_header(hdr_row)
            hdr_row.cells[0].width = Mm(first_col_mm)
            _write_docx_cell(
                hdr_row.cells[0],
                "Class Arm",
                bold=True,
                font_size_pt=8.5,
                color_rgb=white,
                bg_hex="0F4C5C",
            )
            for idx, slot in enumerate(day_slots, start=1):
                hdr_row.cells[idx].width = Mm(slot_col_mm)
                label = f"{slot.label}\n{_short_time(slot.start_time)}–{_short_time(slot.end_time)}"
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    _write_docx_cell(
                        hdr_row.cells[idx],
                        label,
                        bold=True,
                        font_size_pt=8.0,
                        color_rgb=dark,
                        bg_hex=bg,
                    )
                else:
                    _write_docx_cell(
                        hdr_row.cells[idx],
                        label,
                        bold=True,
                        font_size_pt=8.0,
                        color_rgb=white,
                        bg_hex="0F4C5C",
                    )

            for r_idx, cg in enumerate(groups, start=1):
                row = table.rows[r_idx]
                _mark_docx_row_cant_split(row)
                row.cells[0].width = Mm(first_col_mm)
                _write_docx_cell(
                    row.cells[0],
                    cg["display_name"],
                    bold=True,
                    font_size_pt=8.0,
                    color_rgb=dark,
                    bg_hex="F8FAFC",
                    align=WD_ALIGN_PARAGRAPH.LEFT,
                )
                for c_idx, slot in enumerate(day_slots, start=1):
                    row.cells[c_idx].width = Mm(slot_col_mm)
                    if slot.slot_type != "TEACHING":
                        bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                        _write_docx_cell(
                            row.cells[c_idx],
                            "—",
                            bold=True,
                            font_size_pt=7.5,
                            color_rgb=dark,
                            bg_hex=bg,
                        )
                    else:
                        entry = entry_lookup.get((str(cg["id"]), str(slot.id)))
                        if entry:
                            _write_docx_cell(
                                row.cells[c_idx],
                                _entry_label(entry, is_teacher_view=False),
                                font_size_pt=7.5,
                                color_rgb=dark,
                            )
                        else:
                            _write_docx_cell(
                                row.cells[c_idx],
                                "—",
                                font_size_pt=7.5,
                                color_rgb=muted,
                            )
    else:
        entry_by_slot = {str(e.timetable_slot_id): e for e in entries}
        is_teacher = scope == "teacher"
        printable_w_mm = 297 - 24
        first_col_mm = 28

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]

            h_p = doc.add_paragraph()
            h_p.paragraph_format.space_before = Pt(8)
            h_p.paragraph_format.space_after = Pt(3)
            h_p.paragraph_format.keep_with_next = True
            h_run = h_p.add_run(day_name)
            h_run.bold = True
            h_run.font.size = Pt(11)
            h_run.font.color.rgb = RGBColor(0x0F, 0x4C, 0x5C)

            table = doc.add_table(rows=2, cols=1 + len(day_slots))
            table.alignment = WD_TABLE_ALIGNMENT.CENTER
            table.autofit = False
            _set_docx_table_borders(table)

            slot_col_mm = (printable_w_mm - first_col_mm) / max(len(day_slots), 1)
            table.columns[0].width = Mm(first_col_mm)
            for idx in range(1, 1 + len(day_slots)):
                table.columns[idx].width = Mm(slot_col_mm)

            hdr_row = table.rows[0]
            _mark_docx_row_header(hdr_row)
            hdr_row.cells[0].width = Mm(first_col_mm)
            _write_docx_cell(
                hdr_row.cells[0],
                "Day",
                bold=True,
                font_size_pt=8.5,
                color_rgb=white,
                bg_hex="0F4C5C",
            )
            for idx, slot in enumerate(day_slots, start=1):
                hdr_row.cells[idx].width = Mm(slot_col_mm)
                label = f"{slot.label}\n{_short_time(slot.start_time)}–{_short_time(slot.end_time)}"
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    _write_docx_cell(
                        hdr_row.cells[idx],
                        label,
                        bold=True,
                        font_size_pt=8.0,
                        color_rgb=dark,
                        bg_hex=bg,
                    )
                else:
                    _write_docx_cell(
                        hdr_row.cells[idx],
                        label,
                        bold=True,
                        font_size_pt=8.0,
                        color_rgb=white,
                        bg_hex="0F4C5C",
                    )

            data_row = table.rows[1]
            _mark_docx_row_cant_split(data_row)
            data_row.cells[0].width = Mm(first_col_mm)
            _write_docx_cell(
                data_row.cells[0],
                day_name,
                bold=True,
                font_size_pt=8.5,
                color_rgb=dark,
                bg_hex="F8FAFC",
                align=WD_ALIGN_PARAGRAPH.LEFT,
            )
            for c_idx, slot in enumerate(day_slots, start=1):
                data_row.cells[c_idx].width = Mm(slot_col_mm)
                if slot.slot_type != "TEACHING":
                    bg = _SLOT_BG_HEX.get(slot.slot_type, "F1F5F9")
                    _write_docx_cell(
                        data_row.cells[c_idx],
                        slot.label,
                        bold=True,
                        font_size_pt=7.5,
                        color_rgb=dark,
                        bg_hex=bg,
                    )
                else:
                    entry = entry_by_slot.get(str(slot.id))
                    if entry:
                        _write_docx_cell(
                            data_row.cells[c_idx],
                            _entry_label(entry, is_teacher_view=is_teacher),
                            font_size_pt=8.0,
                            color_rgb=dark,
                        )
                    else:
                        _write_docx_cell(
                            data_row.cells[c_idx],
                            "—",
                            font_size_pt=8.0,
                            color_rgb=muted,
                        )

    buf = BytesIO()
    doc.save(buf)
    return buf.getvalue()


def build_timetable_pdf(
    *,
    school_name: str,
    title: str,
    subtitle: str,
    slots: list[Any],
    entries: list[Any],
    scope: str,
    class_groups: list[dict[str, Any]] | None = None,
) -> bytes:
    """Build a landscape A3 (master) or A4 (single) PDF timetable via ReportLab."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A3, A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    buf = BytesIO()
    pagesize = landscape(A3) if scope == "master" else landscape(A4)
    margin = 12 * mm
    doc = SimpleDocTemplate(
        buf,
        pagesize=pagesize,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin,
        title=f"{school_name} — {title}",
    )

    title_style = ParagraphStyle(
        "TimetableTitle",
        fontName="Helvetica-Bold",
        fontSize=14,
        leading=17,
        textColor=colors.HexColor("#0F4C5C"),
        spaceAfter=2,
    )
    subtitle_style = ParagraphStyle(
        "TimetableSubtitle",
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#475569"),
        spaceAfter=8,
    )
    day_heading_style = ParagraphStyle(
        "TimetableDayHeading",
        fontName="Helvetica-Bold",
        fontSize=11,
        leading=14,
        textColor=colors.HexColor("#0F4C5C"),
        spaceBefore=8,
        spaceAfter=4,
        keepWithNext=True,
    )
    hdr_white_style = ParagraphStyle(
        "HdrWhite",
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9.5,
        alignment=TA_CENTER,
        textColor=colors.white,
    )
    hdr_dark_style = ParagraphStyle(
        "HdrDark",
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9.5,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#0F172A"),
    )
    label_cell_style = ParagraphStyle(
        "LabelCell",
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=9.5,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#0F172A"),
    )
    body_cell_style = ParagraphStyle(
        "BodyCell",
        fontName="Helvetica",
        fontSize=7.2,
        leading=9.0,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#0F172A"),
    )
    empty_cell_style = ParagraphStyle(
        "EmptyCell",
        fontName="Helvetica",
        fontSize=7.2,
        leading=9.0,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#94A3B8"),
    )

    def _entry_para(entry: Any, *, is_teacher_view: bool) -> Paragraph:
        secondary = (
            entry.class_group_name
            if is_teacher_view
            else (_entry_teachers_text(entry) or entry.class_group_name)
        )
        parts = [f"<b>{html_escape(_entry_subject_text(entry))}</b>"]
        if secondary:
            parts.append(f"<font size='6.5' color='#475569'>{html_escape(secondary)}</font>")
        if entry.room_name:
            parts.append(f"<font size='6.2' color='#0F4C5C'>{html_escape(entry.room_name)}</font>")
        return Paragraph("<br/>".join(parts), body_cell_style)

    story: list[Any] = [
        Paragraph(html_escape(f"{school_name} — {title}"), title_style),
        Paragraph(html_escape(subtitle), subtitle_style),
    ]

    days, slots_by_day = _group_slots_by_day(slots)
    petrol = colors.HexColor("#0F4C5C")
    border_color = colors.HexColor("#CBD5E1")
    label_bg = colors.HexColor("#F8FAFC")

    if scope == "master":
        groups = class_groups or []
        entry_lookup = {(str(e.class_group_id), str(e.timetable_slot_id)): e for e in entries}
        first_col_w = 34 * mm

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]
            story.append(Paragraph(html_escape(day_name), day_heading_style))

            slot_col_w = (doc.width - first_col_w) / max(len(day_slots), 1)
            col_widths = [first_col_w] + [slot_col_w] * len(day_slots)

            header_row: list[Any] = [Paragraph("Class Arm", hdr_white_style)]
            style_cmds: list[Any] = [
                ("GRID", (0, 0), (-1, -1), 0.5, border_color),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 4),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("BACKGROUND", (0, 0), (0, 0), petrol),
            ]

            for c_idx, slot in enumerate(day_slots, start=1):
                hdr_html = (
                    f"{html_escape(slot.label)}<br/>"
                    f"<font size='6.2'>{_short_time(slot.start_time)}–{_short_time(slot.end_time)}</font>"
                )
                if slot.slot_type != "TEACHING":
                    bg = colors.HexColor(f"#{_SLOT_BG_HEX.get(slot.slot_type, 'F1F5F9')}")
                    header_row.append(Paragraph(hdr_html, hdr_dark_style))
                    style_cmds.append(("BACKGROUND", (c_idx, 0), (c_idx, -1), bg))
                else:
                    header_row.append(Paragraph(hdr_html, hdr_white_style))
                    style_cmds.append(("BACKGROUND", (c_idx, 0), (c_idx, 0), petrol))

            rows: list[list[Any]] = [header_row]
            for r_idx, cg in enumerate(groups, start=1):
                row: list[Any] = [Paragraph(html_escape(cg["display_name"]), label_cell_style)]
                style_cmds.append(("BACKGROUND", (0, r_idx), (0, r_idx), label_bg))
                for slot in day_slots:
                    if slot.slot_type != "TEACHING":
                        row.append(Paragraph("—", hdr_dark_style))
                    else:
                        entry = entry_lookup.get((str(cg["id"]), str(slot.id)))
                        if entry:
                            row.append(_entry_para(entry, is_teacher_view=False))
                        else:
                            row.append(Paragraph("—", empty_cell_style))
                rows.append(row)

            tbl = Table(rows, colWidths=col_widths, repeatRows=1)
            tbl.setStyle(TableStyle(style_cmds))
            story.append(tbl)
            story.append(Spacer(1, 4))
    else:
        entry_by_slot = {str(e.timetable_slot_id): e for e in entries}
        is_teacher = scope == "teacher"
        first_col_w = 26 * mm

        for day in days:
            day_name = DAY_NAMES.get(day, f"Day {day}")
            day_slots = slots_by_day[day]
            story.append(Paragraph(html_escape(day_name), day_heading_style))

            slot_col_w = (doc.width - first_col_w) / max(len(day_slots), 1)
            col_widths = [first_col_w] + [slot_col_w] * len(day_slots)

            header_row = [Paragraph("Day", hdr_white_style)]
            data_row: list[Any] = [Paragraph(html_escape(day_name), label_cell_style)]
            style_cmds = [
                ("GRID", (0, 0), (-1, -1), 0.5, border_color),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 4),
                ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ("BACKGROUND", (0, 0), (0, 0), petrol),
                ("BACKGROUND", (0, 1), (0, 1), label_bg),
            ]

            for c_idx, slot in enumerate(day_slots, start=1):
                hdr_html = (
                    f"{html_escape(slot.label)}<br/>"
                    f"<font size='6.2'>{_short_time(slot.start_time)}–{_short_time(slot.end_time)}</font>"
                )
                if slot.slot_type != "TEACHING":
                    bg = colors.HexColor(f"#{_SLOT_BG_HEX.get(slot.slot_type, 'F1F5F9')}")
                    header_row.append(Paragraph(hdr_html, hdr_dark_style))
                    data_row.append(Paragraph(html_escape(slot.label), hdr_dark_style))
                    style_cmds.append(("BACKGROUND", (c_idx, 0), (c_idx, 1), bg))
                else:
                    header_row.append(Paragraph(hdr_html, hdr_white_style))
                    style_cmds.append(("BACKGROUND", (c_idx, 0), (c_idx, 0), petrol))
                    entry = entry_by_slot.get(str(slot.id))
                    if entry:
                        data_row.append(_entry_para(entry, is_teacher_view=is_teacher))
                    else:
                        data_row.append(Paragraph("—", empty_cell_style))

            tbl = Table([header_row, data_row], colWidths=col_widths, repeatRows=1)
            tbl.setStyle(TableStyle(style_cmds))
            story.append(tbl)
            story.append(Spacer(1, 4))

    doc.build(story)
    return buf.getvalue()
