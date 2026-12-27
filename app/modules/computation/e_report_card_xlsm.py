"""Pure XML-patching `.xlsm` builder for the Senior Secondary School e-Report Card.

Patches only the target worksheet XML `<sheetData>` and `<dimension>` nodes via
`lxml.etree`, preserving `vbaProject.bin`, drawings, media, Data Validation
extensions, `Tutor's Comment` sheets, and all workbook formulas byte-for-byte.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from lxml import etree

TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "sss_e_report_card.xlsm"
JSS_TEMPLATE_PATH = Path(__file__).resolve().parent / "templates" / "jss_e_report_card.xlsm"

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"

MAX_STUDENTS = 500
MAX_SUBJECTS = 18

_INVALID_XML_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r", "\n")

RATING_LABELS: dict[int, str] = {
    1: "FAIR(1)",
    2: "BELOW AVERAGE(2)",
    3: "AVERAGE(3)",
    4: "GOOD(4)",
    5: "EXCELLENT(5)",
}

AFFECTIVE_KEYS: tuple[str, ...] = (
    "punctuality",
    "neatness",
    "attentiveness",
    "relationship_with_others",
    "politeness",
    "responsiveness",
    "commitment",
    "consistency",
)

PSYCHOMOTOR_KEYS: tuple[str, ...] = (
    "crafts_drawing_painting",
    "technical_skills",
    "ict_skills",
    "gardening_farming_skills",
    "games_sports",
    "creativity_initiative",
    "verbal_fluency",
)


@dataclass(frozen=True)
class EReportCardSubjectScore:
    ca_score: Decimal | None = None
    exam_score: Decimal | None = None


@dataclass(frozen=True)
class EReportCardStudentRow:
    serial_no: int
    full_name: str
    admission_number: str
    gender: str
    class_name: str
    age_label: str
    total_students_in_class: int
    times_school_opened: int
    times_present: int
    subject_scores: tuple[EReportCardSubjectScore, ...]  # up to 18 aligned to subject_names
    affective_ratings: tuple[int | None, ...]  # 8 items
    psychomotor_ratings: tuple[int | None, ...]  # 7 items
    teacher_comment: str = ""
    principal_comment: str = ""
    tutor_name: str = ""


@dataclass(frozen=True)
class EReportCardTermData:
    term_order: int  # 1, 2, or 3
    term_label: str  # FIRST, SECOND, THIRD
    session_name: str
    next_term_begins_text: str
    students: tuple[EReportCardStudentRow, ...]


@dataclass(frozen=True)
class EReportCardWorkbookInput:
    school_name: str
    class_category: str  # Arts, Commercial, Science
    subject_names: tuple[str, ...]  # up to 18
    roster_students: tuple[EReportCardStudentRow, ...]  # union for 1ST TERM Db A..E, CI
    terms: tuple[EReportCardTermData, ...] = field(default_factory=tuple)
    level_category: str = "SENIOR_SECONDARY"


def sanitize_excel_text(value: str | None) -> str:
    """Strip illegal XML 1.0 control characters and neutralize Excel formula injection."""
    if not value:
        return ""
    cleaned = _INVALID_XML_CHARS_RE.sub("", value).strip()
    if not cleaned:
        return ""
    if cleaned.lstrip().startswith(_FORMULA_TRIGGER_CHARS):
        return f"'{cleaned}"
    return cleaned


def sanitize_filename_segment(value: str) -> str:
    """Sanitize a filename component for safe Content-Disposition headers."""
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_")
    return cleaned or "export"


def _col_idx_to_letter(idx: int) -> str:
    letters: list[str] = []
    n = idx
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(65 + rem))
    return "".join(reversed(letters))


def _col_letter_to_idx(col: str) -> int:
    val = 0
    for ch in col:
        if ch.isalpha():
            val = val * 26 + (ord(ch.upper()) - 64)
    return val


def _split_ref(ref: str) -> tuple[int, int]:
    i = 0
    while i < len(ref) and ref[i].isalpha():
        i += 1
    return int(ref[i:]), _col_letter_to_idx(ref[:i])


def _format_affective(rating: int | None) -> str:
    if rating is None:
        return ""
    return RATING_LABELS.get(rating, "")


def _format_psychomotor(rating: int | None) -> str:
    if rating is None:
        return "OPTIONAL"
    return RATING_LABELS.get(rating, "OPTIONAL")


def _format_num(val: Decimal | int | None) -> str | None:
    if val is None:
        return None
    if isinstance(val, int):
        return str(val)
    normalized = val.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _set_inline_str(cell: etree._Element, value: str) -> None:
    if "t" in cell.attrib:
        del cell.attrib["t"]
    for child in list(cell):
        cell.remove(child)
    if not value:
        return
    cell.set("t", "inlineStr")
    is_el = etree.SubElement(cell, f"{{{MAIN_NS}}}is")
    t_el = etree.SubElement(is_el, f"{{{MAIN_NS}}}t")
    t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t_el.text = value


def _set_number(cell: etree._Element, num_str: str | None) -> None:
    if "t" in cell.attrib:
        del cell.attrib["t"]
    for child in list(cell):
        cell.remove(child)
    if num_str is None:
        return
    v_el = etree.SubElement(cell, f"{{{MAIN_NS}}}v")
    v_el.text = num_str


def _clear_cached_formula_value(cell: etree._Element) -> None:
    v_el = cell.find(f"{{{MAIN_NS}}}v")
    if v_el is not None:
        cell.remove(v_el)


def _ensure_row(
    sheet_data: etree._Element,
    row_map: dict[int, etree._Element],
    row_num: int,
    template_row: etree._Element | None,
) -> etree._Element:
    existing = row_map.get(row_num)
    if existing is not None:
        return existing

    new_row = etree.Element(f"{{{MAIN_NS}}}row", r=str(row_num))
    if template_row is not None:
        for k, v in template_row.attrib.items():
            if k != "r":
                new_row.set(k, v)
        for tc in template_row:
            _, col_idx = _split_ref(tc.get("r", "A1"))
            col_let = _col_idx_to_letter(col_idx)
            nc = etree.SubElement(new_row, f"{{{MAIN_NS}}}c", r=f"{col_let}{row_num}")
            if "s" in tc.attrib:
                nc.set("s", tc.attrib["s"])

    # Insert in ascending row order
    inserted = False
    for idx, child in enumerate(sheet_data):
        if int(child.get("r", "0")) > row_num:
            sheet_data.insert(idx, new_row)
            inserted = True
            break
    if not inserted:
        sheet_data.append(new_row)
    row_map[row_num] = new_row
    return new_row


def _get_or_create_cell(
    row_el: etree._Element,
    row_num: int,
    col_idx: int,
    template_styles: dict[int, str],
) -> etree._Element:
    col_let = _col_idx_to_letter(col_idx)
    target_ref = f"{col_let}{row_num}"
    for idx, c in enumerate(row_el):
        ref = c.get("r", "")
        if ref == target_ref:
            return c
        _, c_idx = _split_ref(ref)
        if c_idx > col_idx:
            nc = etree.Element(f"{{{MAIN_NS}}}c", r=target_ref)
            if col_idx in template_styles:
                nc.set("s", template_styles[col_idx])
            row_el.insert(idx, nc)
            return nc
    nc = etree.SubElement(row_el, f"{{{MAIN_NS}}}c", r=target_ref)
    if col_idx in template_styles:
        nc.set("s", template_styles[col_idx])
    return nc


def _write_cell_str(
    row_el: etree._Element,
    row_num: int,
    col_idx: int,
    value: str,
    template_styles: dict[int, str],
    *,
    force: bool = False,
) -> None:
    cell = _get_or_create_cell(row_el, row_num, col_idx, template_styles)
    if not force and cell.find(f"{{{MAIN_NS}}}f") is not None:
        return  # Never overwrite formula cells unless explicitly requested
    _set_inline_str(cell, sanitize_excel_text(value))


def _write_cell_num(
    row_el: etree._Element,
    row_num: int,
    col_idx: int,
    value: Decimal | int | None,
    template_styles: dict[int, str],
) -> None:
    cell = _get_or_create_cell(row_el, row_num, col_idx, template_styles)
    if cell.find(f"{{{MAIN_NS}}}f") is not None:
        return
    _set_number(cell, _format_num(value))


def _patch_report_card_header(xml_bytes: bytes, school_name: str) -> bytes:
    root = etree.fromstring(xml_bytes)
    for c in root.findall(f".//{{{MAIN_NS}}}c"):
        if c.get("r") == "D6":
            _set_inline_str(c, sanitize_excel_text(school_name))
        elif c.find(f"{{{MAIN_NS}}}f") is not None:
            _clear_cached_formula_value(c)
    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def _patch_db_sheet(
    xml_bytes: bytes,
    *,
    term_order: int,
    data: EReportCardWorkbookInput,
    term_data: EReportCardTermData | None,
) -> bytes:
    root = etree.fromstring(xml_bytes)
    sheet_data = root.find(f"{{{MAIN_NS}}}sheetData")
    if sheet_data is None:
        return xml_bytes

    row_map: dict[int, etree._Element] = {
        int(r.get("r")): r for r in sheet_data.findall(f"{{{MAIN_NS}}}row") if r.get("r")
    }
    row4 = row_map.get(4)
    template_styles: dict[int, str] = {}
    if row4 is not None:
        for c in row4:
            _, c_idx = _split_ref(c.get("r", "A4"))
            if "s" in c.attrib:
                template_styles[c_idx] = c.attrib["s"]

    # Patch subject names in Row 2
    row2 = row_map.get(2)
    if row2 is not None:
        row2_styles = {
            _split_ref(c.get("r", "A2"))[1]: c.attrib["s"] for c in row2 if "s" in c.attrib
        }
        step = 6 if term_order == 3 else 3
        for idx in range(MAX_SUBJECTS):
            subj_col = 11 + idx * step  # K2=11, N2=14... or K2=11, Q2=17...
            name = data.subject_names[idx] if idx < len(data.subject_names) else "---"
            # Force-overwrite template Row 2 subject header formulas (e.g. CK6..CK21)
            _write_cell_str(row2, 2, subj_col, name or "---", row2_styles, force=True)

    # Clear cached values on all formula cells in rows 4..503
    for r_num in range(4, 4 + MAX_STUDENTS):
        r_el = row_map.get(r_num)
        if r_el is not None:
            for c in r_el:
                if c.find(f"{{{MAIN_NS}}}f") is not None:
                    _clear_cached_formula_value(c)

    # Populate roster identity in 1ST TERM Db (always needed for VLOOKUPs across all 3 terms)
    students_by_sn: dict[int, EReportCardStudentRow] = {}
    if term_data is not None:
        students_by_sn = {s.serial_no: s for s in term_data.students}
    roster_by_sn = {s.serial_no: s for s in data.roster_students}

    max_written_sn = max(
        max(roster_by_sn.keys(), default=0),
        max(students_by_sn.keys(), default=0),
    )
    existing_sample_sn = max(
        (r - 3 for r in row_map if 4 <= r < 4 + MAX_STUDENTS),
        default=0,
    )
    rows_to_touch = max(max_written_sn, existing_sample_sn, 10)

    for sn in range(1, min(rows_to_touch, MAX_STUDENTS) + 1):
        row_num = 3 + sn
        row_el = _ensure_row(sheet_data, row_map, row_num, row4)
        st = students_by_sn.get(sn)
        roster_st = roster_by_sn.get(sn)

        if term_order == 1 and roster_st is not None:
            _write_cell_num(row_el, row_num, 1, sn, template_styles)
            _write_cell_str(row_el, row_num, 2, roster_st.full_name, template_styles)
            _write_cell_str(row_el, row_num, 3, roster_st.admission_number, template_styles)
            _write_cell_str(row_el, row_num, 4, roster_st.gender, template_styles)
            _write_cell_str(row_el, row_num, 5, roster_st.class_name, template_styles)
            _write_cell_str(row_el, row_num, 87, roster_st.age_label, template_styles)
            if sn == 1 and data.level_category != "JUNIOR_SECONDARY":
                _write_cell_str(row_el, row_num, 90, data.class_category, template_styles)
        elif term_order == 1 and roster_st is None:
            for col_i in (2, 3, 4, 5, 87):
                _write_cell_str(row_el, row_num, col_i, "", template_styles)

        if st is None:
            # Clear any sample values in this row if no student at this S/N
            _write_cell_num(row_el, row_num, 1, sn, template_styles)
            if term_order in (2, 3):
                for col_i in (2, 3, 4, 5):
                    _write_cell_str(row_el, row_num, col_i, "", template_styles)
            for col_i in (6, 7, 8):
                _write_cell_num(row_el, row_num, col_i, None, template_styles)
            step = 6 if term_order == 3 else 3
            for s_idx in range(MAX_SUBJECTS):
                base_col = 10 + s_idx * step
                _write_cell_num(row_el, row_num, base_col, None, template_styles)
                _write_cell_num(row_el, row_num, base_col + 1, None, template_styles)
            aff_start = 120 if term_order == 3 else 66
            psy_start = 130 if term_order == 3 else 76
            meta_cols = (
                (128, 129, 137, 138, 139, 140) if term_order == 3 else (74, 75, 83, 84, 85, 86)
            )
            for c_i in (
                *range(aff_start, aff_start + 8),
                *range(psy_start, psy_start + 7),
                *meta_cols,
            ):
                _write_cell_str(row_el, row_num, c_i, "", template_styles)
            continue

        _write_cell_num(row_el, row_num, 1, sn, template_styles)
        if term_order in (2, 3):
            # Overwrite cross-sheet identity formulas only if student wasn't in row_num of term 1,
            # otherwise preserve formula; actually writing literal is safe for mid-year transfers too.
            _write_cell_str(row_el, row_num, 2, st.full_name, template_styles)
            _write_cell_str(row_el, row_num, 3, st.admission_number, template_styles)
            _write_cell_str(row_el, row_num, 4, st.gender, template_styles)
            _write_cell_str(row_el, row_num, 5, st.class_name, template_styles)
        _write_cell_num(row_el, row_num, 6, st.total_students_in_class, template_styles)
        _write_cell_num(row_el, row_num, 7, st.times_school_opened, template_styles)
        _write_cell_num(row_el, row_num, 8, st.times_present, template_styles)

        step = 6 if term_order == 3 else 3
        for s_idx in range(MAX_SUBJECTS):
            base_col = 10 + s_idx * step
            if s_idx < len(st.subject_scores):
                sc = st.subject_scores[s_idx]
                _write_cell_num(row_el, row_num, base_col, sc.ca_score, template_styles)
                _write_cell_num(row_el, row_num, base_col + 1, sc.exam_score, template_styles)
            else:
                _write_cell_num(row_el, row_num, base_col, None, template_styles)
                _write_cell_num(row_el, row_num, base_col + 1, None, template_styles)

        aff_start = 120 if term_order == 3 else 66
        for i, rating in enumerate(st.affective_ratings[:8]):
            _write_cell_str(
                row_el, row_num, aff_start + i, _format_affective(rating), template_styles
            )

        psy_start = 130 if term_order == 3 else 76
        for i, rating in enumerate(st.psychomotor_ratings[:7]):
            _write_cell_str(
                row_el, row_num, psy_start + i, _format_psychomotor(rating), template_styles
            )

        if term_order == 3:
            _write_cell_str(row_el, row_num, 128, term_data.session_name, template_styles)
            _write_cell_str(row_el, row_num, 129, term_data.term_label, template_styles)
            _write_cell_str(row_el, row_num, 137, st.teacher_comment, template_styles)
            _write_cell_str(row_el, row_num, 138, st.principal_comment, template_styles)
            _write_cell_str(row_el, row_num, 139, st.tutor_name, template_styles)
            _write_cell_str(row_el, row_num, 140, term_data.next_term_begins_text, template_styles)
        else:
            _write_cell_str(row_el, row_num, 74, term_data.session_name, template_styles)
            _write_cell_str(row_el, row_num, 75, term_data.term_label, template_styles)
            _write_cell_str(row_el, row_num, 83, st.teacher_comment, template_styles)
            _write_cell_str(row_el, row_num, 84, st.principal_comment, template_styles)
            _write_cell_str(row_el, row_num, 85, st.tutor_name, template_styles)
            _write_cell_str(row_el, row_num, 86, term_data.next_term_begins_text, template_styles)

    return etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)


def build_e_report_card_xlsm(data: EReportCardWorkbookInput) -> bytes:
    """Build the `.xlsm` e-Report Card workbook by patching the bundled template."""
    if data.level_category not in ("JUNIOR_SECONDARY", "SENIOR_SECONDARY"):
        raise ValueError(
            f"Unsupported level_category '{data.level_category}' for Secondary e-Report Card."
        )
    if len(data.roster_students) > MAX_STUDENTS:
        raise ValueError(f"Class arm exceeds template limit of {MAX_STUDENTS} students.")
    if len(data.subject_names) > MAX_SUBJECTS:
        raise ValueError(f"Class arm exceeds template limit of {MAX_SUBJECTS} subjects.")

    template_path = (
        JSS_TEMPLATE_PATH if data.level_category == "JUNIOR_SECONDARY" else TEMPLATE_PATH
    )
    template_bytes = template_path.read_bytes()
    terms_by_order = {t.term_order: t for t in data.terms}

    with zipfile.ZipFile(io.BytesIO(template_bytes), "r") as zin:
        wb_xml_bytes = zin.read("xl/workbook.xml")
        rels_xml_bytes = zin.read("xl/_rels/workbook.xml.rels")
        ct_xml_bytes = zin.read("[Content_Types].xml")

        wb_root = etree.fromstring(wb_xml_bytes)
        rels_root = etree.fromstring(rels_xml_bytes)
        ct_root = etree.fromstring(ct_xml_bytes)

        rid_to_target: dict[str, str] = {}
        calc_chain_rids: list[etree._Element] = []
        for el in rels_root:
            target = el.get("Target", "")
            if target.lstrip("/") == "calcChain.xml" or target.endswith("/calcChain.xml"):
                calc_chain_rids.append(el)
            rid_to_target[el.get("Id", "")] = "xl/" + target.lstrip("/")

        for el in calc_chain_rids:
            rels_root.remove(el)

        for ov in list(ct_root):
            if ov.get("PartName") == "/xl/calcChain.xml":
                ct_root.remove(ov)

        calc_pr = wb_root.find(f"{{{MAIN_NS}}}calcPr")
        if calc_pr is None:
            calc_pr = etree.SubElement(wb_root, f"{{{MAIN_NS}}}calcPr")
        calc_pr.set("fullCalcOnLoad", "1")

        sheet_map = {
            el.get("name"): rid_to_target[el.get(f"{{{REL_NS}}}id", "")]
            for el in wb_root.findall(f".//{{{MAIN_NS}}}sheet")
        }

        rc_paths = {
            sheet_map["1ST TERM Report Card"],
            sheet_map["2ND TERM Report Card"],
            sheet_map["3RD TERM Report Card"],
        }
        db_paths = {
            sheet_map["1ST TERM Db"]: 1,
            sheet_map["2ND TERM Db "]: 2,
            sheet_map["3RD TERM Db"]: 3,
        }

        out_buf = io.BytesIO()
        with zipfile.ZipFile(out_buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                fname = item.filename
                if fname == "xl/calcChain.xml":
                    continue
                if fname == "xl/workbook.xml":
                    payload = etree.tostring(
                        wb_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
                elif fname == "xl/_rels/workbook.xml.rels":
                    payload = etree.tostring(
                        rels_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
                elif fname == "[Content_Types].xml":
                    payload = etree.tostring(
                        ct_root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
                elif fname in rc_paths:
                    payload = _patch_report_card_header(zin.read(fname), data.school_name)
                elif fname in db_paths:
                    t_ord = db_paths[fname]
                    payload = _patch_db_sheet(
                        zin.read(fname),
                        term_order=t_ord,
                        data=data,
                        term_data=terms_by_order.get(t_ord),
                    )
                else:
                    payload = zin.read(fname)

                zout.writestr(item, payload)

    return out_buf.getvalue()
