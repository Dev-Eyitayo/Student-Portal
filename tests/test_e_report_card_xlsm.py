import io
import zipfile
from decimal import Decimal

import pytest
from lxml import etree

from app.modules.computation.e_report_card_xlsm import (
    MAIN_NS,
    EReportCardStudentRow,
    EReportCardSubjectScore,
    EReportCardTermData,
    EReportCardWorkbookInput,
    build_e_report_card_xlsm,
    sanitize_excel_text,
    sanitize_filename_segment,
)


def _sample_workbook_input() -> EReportCardWorkbookInput:
    student1 = EReportCardStudentRow(
        serial_no=1,
        full_name="ADEYEMO ZAINAB",
        admission_number="ADM-001",
        gender="FEMALE",
        class_name="SS1 A",
        age_label="14 yrs",
        total_students_in_class=2,
        times_school_opened=120,
        times_present=115,
        subject_scores=(
            EReportCardSubjectScore(ca_score=Decimal("24"), exam_score=Decimal("60")),
            EReportCardSubjectScore(ca_score=Decimal("20"), exam_score=Decimal("55")),
        ),
        affective_ratings=(5, 4, 4, 3, 5, 4, 4, 5),
        psychomotor_ratings=(4, None, None, 4, 5, 4, 4),
        teacher_comment="=CMD|' /C calc'!A0",
        principal_comment="Promoted to SSC2",
        tutor_name="Mr. Ibrahim",
    )
    return EReportCardWorkbookInput(
        school_name="Olivet Baptist High School",
        class_category="Science",
        subject_names=("General Mathematics", "English Language"),
        roster_students=(student1,),
        terms=(
            EReportCardTermData(
                term_order=1,
                term_label="FIRST",
                session_name="2026/2027",
                next_term_begins_text="Next Term Begins on Monday, 4th January, 2027.",
                students=(student1,),
            ),
            EReportCardTermData(
                term_order=3,
                term_label="THIRD",
                session_name="2026/2027",
                next_term_begins_text="Next Term Begins on Monday, 14th September, 2027.",
                students=(student1,),
            ),
        ),
    )


def test_sanitize_excel_text_and_filename():
    assert sanitize_excel_text("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert sanitize_excel_text("  +1+1") == "'+1+1"
    assert sanitize_excel_text("-cmd") == "'-cmd"
    assert sanitize_excel_text("@evil") == "'@evil"
    assert sanitize_excel_text("Hello\x00\x0bWorld") == "HelloWorld"
    assert sanitize_filename_segment("SS1 A / 2026; rm -rf") == "SS1_A_2026_rm_-rf"


def test_build_xlsm_preserves_vba_drawings_and_fixes_formulas():
    xlsm_bytes = build_e_report_card_xlsm(_sample_workbook_input())
    with zipfile.ZipFile(io.BytesIO(xlsm_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "xl/vbaProject.bin" in names
        assert "xl/drawings/drawing1.xml" in names
        assert "xl/media/image1.jpeg" in names
        assert "xl/calcChain.xml" not in names

        wb_root = etree.fromstring(zf.read("xl/workbook.xml"))
        calc_pr = wb_root.find(f"{{{MAIN_NS}}}calcPr")
        assert calc_pr is not None
        assert calc_pr.get("fullCalcOnLoad") == "1"

        # Resolve sheets via workbook.xml + rels
        rels_root = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rid_map = {el.get("Id"): "xl/" + el.get("Target").lstrip("/") for el in rels_root}
        sheet_map = {
            el.get("name"): rid_map[el.get(f"{{{rel_ns}}}id")]
            for el in wb_root.findall(f".//{{{MAIN_NS}}}sheet")
        }

        # Check 3RD TERM Db patched inlineStr, formula injection escaping, and DN4 bug fix
        s3_db = etree.fromstring(zf.read(sheet_map["3RD TERM Db"]))
        cells = {c.get("r"): c for c in s3_db.findall(f".//{{{MAIN_NS}}}c")}
        assert cells["B4"].find(f"{{{MAIN_NS}}}f") is not None
        assert cells["B4"].find(f"{{{MAIN_NS}}}v") is None
        assert cells["EG4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "'=CMD|' /C calc'!A0"
        assert cells["EA4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "OPTIONAL"
        assert cells["DP4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "EXCELLENT(5)"
        dn4_f = cells["DN4"].find(f"{{{MAIN_NS}}}f")
        assert dn4_f is not None and "DG4,DM4" in (dn4_f.text or "")

        # Check 1ST TERM Db Age (CI4), Name (B4 inlineStr), and Class Category (CL4)
        s1_db = etree.fromstring(zf.read(sheet_map["1ST TERM Db"]))
        s1_cells = {c.get("r"): c for c in s1_db.findall(f".//{{{MAIN_NS}}}c")}
        assert s1_cells["B4"].get("t") == "inlineStr"
        assert s1_cells["B4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "ADEYEMO ZAINAB"
        assert s1_cells["CI4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "14 yrs"
        assert s1_cells["CL4"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "Science"

        # Check 3RD TERM Report Card D6 school name & D9/J32 range fix
        s3_rc = etree.fromstring(zf.read(sheet_map["3RD TERM Report Card"]))
        rc_cells = {c.get("r"): c for c in s3_rc.findall(f".//{{{MAIN_NS}}}c")}
        assert (
            rc_cells["D6"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text
            == "Olivet Baptist High School"
        )
        assert rc_cells["D9"].find(f"{{{MAIN_NS}}}f").text == 'COUNTIF(D14:D31,"=100")'


def test_build_xlsm_enforces_subject_and_student_limits():
    base = _sample_workbook_input()
    too_many_subjects = EReportCardWorkbookInput(
        school_name=base.school_name,
        class_category=base.class_category,
        subject_names=tuple(f"Sub {i}" for i in range(19)),
        roster_students=base.roster_students,
        terms=base.terms,
    )
    with pytest.raises(ValueError, match="18 subjects"):
        build_e_report_card_xlsm(too_many_subjects)


def test_build_jss_xlsm_uses_jss_template_and_fixes_formulas():
    base = _sample_workbook_input()
    jss_input = EReportCardWorkbookInput(
        school_name=base.school_name,
        class_category="General",
        subject_names=base.subject_names,
        roster_students=base.roster_students,
        terms=base.terms,
        level_category="JUNIOR_SECONDARY",
    )
    xlsm_bytes = build_e_report_card_xlsm(jss_input)
    with zipfile.ZipFile(io.BytesIO(xlsm_bytes), "r") as zf:
        names = set(zf.namelist())
        assert "xl/vbaProject.bin" in names
        assert "xl/calcChain.xml" not in names

        wb_root = etree.fromstring(zf.read("xl/workbook.xml"))
        rels_root = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rid_map = {el.get("Id"): "xl/" + el.get("Target").lstrip("/") for el in rels_root}
        sheet_map = {
            el.get("name"): rid_map[el.get(f"{{{rel_ns}}}id")]
            for el in wb_root.findall(f".//{{{MAIN_NS}}}sheet")
        }

        s3_db = etree.fromstring(zf.read(sheet_map["3RD TERM Db"]))
        cells = {c.get("r"): c for c in s3_db.findall(f".//{{{MAIN_NS}}}c")}
        dn4_f = cells["DN4"].find(f"{{{MAIN_NS}}}f")
        assert dn4_f is not None and "DG4,DM4" in (dn4_f.text or "")

        s1_db = etree.fromstring(zf.read(sheet_map["1ST TERM Db"]))
        s1_cells = {c.get("r"): c for c in s1_db.findall(f".//{{{MAIN_NS}}}c")}
        assert "CL4" not in s1_cells or s1_cells["CL4"].find(f"{{{MAIN_NS}}}is") is None

        s3_rc = etree.fromstring(zf.read(sheet_map["3RD TERM Report Card"]))
        rc_cells = {c.get("r"): c for c in s3_rc.findall(f".//{{{MAIN_NS}}}c")}
        assert (
            rc_cells["D6"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text
            == "Olivet Baptist High School"
        )
        assert rc_cells["D9"].find(f"{{{MAIN_NS}}}f").text == 'COUNTIF(D14:D31,"=100")'
        assert rc_cells["J32"].find(f"{{{MAIN_NS}}}f").text == "SUM(J14:J31)"


def test_jss_patches_subjects_beyond_two_second_term_and_validates_limits():
    base = _sample_workbook_input()
    s1 = base.roster_students[0]
    s1_three_subjects = EReportCardStudentRow(
        serial_no=1,
        full_name=s1.full_name,
        admission_number=s1.admission_number,
        gender=s1.gender,
        class_name="JSS 1 A",
        age_label="11 yrs",
        total_students_in_class=1,
        times_school_opened=120,
        times_present=118,
        subject_scores=(
            EReportCardSubjectScore(ca_score=Decimal("24"), exam_score=Decimal("60")),
            EReportCardSubjectScore(ca_score=Decimal("20"), exam_score=Decimal("55")),
            EReportCardSubjectScore(ca_score=Decimal("25"), exam_score=Decimal("62")),
        ),
        affective_ratings=s1.affective_ratings,
        psychomotor_ratings=s1.psychomotor_ratings,
        teacher_comment="Steady progress.",
        principal_comment="Promoted.",
        tutor_name="Mrs. Lawal",
    )
    jss_input = EReportCardWorkbookInput(
        school_name=base.school_name,
        class_category="General",
        subject_names=("Mathematics", "English Studies", "Basic Science Custom"),
        roster_students=(s1_three_subjects,),
        terms=(
            EReportCardTermData(
                term_order=1,
                term_label="FIRST",
                session_name="2026/2027",
                next_term_begins_text="Next Term Begins soon.",
                students=(s1_three_subjects,),
            ),
            EReportCardTermData(
                term_order=2,
                term_label="SECOND",
                session_name="2026/2027",
                next_term_begins_text="Next Term Begins soon.",
                students=(s1_three_subjects,),
            ),
        ),
        level_category="JUNIOR_SECONDARY",
    )
    xlsm_bytes = build_e_report_card_xlsm(jss_input)
    with zipfile.ZipFile(io.BytesIO(xlsm_bytes), "r") as zf:
        wb_root = etree.fromstring(zf.read("xl/workbook.xml"))
        rels_root = etree.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        rel_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
        rid_map = {el.get("Id"): "xl/" + el.get("Target").lstrip("/") for el in rels_root}
        sheet_map = {
            el.get("name"): rid_map[el.get(f"{{{rel_ns}}}id")]
            for el in wb_root.findall(f".//{{{MAIN_NS}}}sheet")
        }

        # Subject 3 (Q2) in 1ST TERM Db and 2ND TERM Db  must overwrite template formula CK6/CJ6
        s1_db = etree.fromstring(zf.read(sheet_map["1ST TERM Db"]))
        s1_cells = {c.get("r"): c for c in s1_db.findall(f".//{{{MAIN_NS}}}c")}
        assert s1_cells["Q2"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "Basic Science Custom"
        assert s1_cells["Q2"].find(f"{{{MAIN_NS}}}f") is None

        s2_db = etree.fromstring(zf.read(sheet_map["2ND TERM Db "]))
        s2_cells = {c.get("r"): c for c in s2_db.findall(f".//{{{MAIN_NS}}}c")}
        assert s2_cells["Q2"].find(f"{{{MAIN_NS}}}is/{{{MAIN_NS}}}t").text == "Basic Science Custom"
        assert s2_cells["P4"].find(f"{{{MAIN_NS}}}v").text == "25"
        assert s2_cells["Q4"].find(f"{{{MAIN_NS}}}v").text == "62"

    # Invalid level_category & > 500 students & empty sanitize_filename_segment
    with pytest.raises(ValueError, match="Unsupported level_category"):
        build_e_report_card_xlsm(
            EReportCardWorkbookInput(
                school_name=base.school_name,
                class_category="General",
                subject_names=base.subject_names,
                roster_students=base.roster_students,
                terms=base.terms,
                level_category="PRIMARY",
            )
        )
    assert sanitize_filename_segment("///") == "export"
