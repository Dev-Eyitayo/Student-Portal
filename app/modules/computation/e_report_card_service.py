"""Service layer for exporting the public Senior Secondary e-Report Card (.xlsm)."""

from __future__ import annotations

import asyncio
import io
import zipfile
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import user_has_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore
from app.modules.computation.e_report_card_xlsm import (
    AFFECTIVE_KEYS,
    MAX_STUDENTS,
    MAX_SUBJECTS,
    PSYCHOMOTOR_KEYS,
    EReportCardStudentRow,
    EReportCardSubjectScore,
    EReportCardTermData,
    EReportCardWorkbookInput,
    build_e_report_card_xlsm,
    sanitize_filename_segment,
)
from app.modules.computation.models import TermReportCard
from app.modules.distribution.models import StudentTermBehavioralRating
from app.modules.identity.models import School, User
from app.modules.students.models import (
    AttendanceSummary,
    Student,
    StudentEnrollment,
)
from app.modules.subjects.models import (
    ClassSubject,
    StudentSubjectRegistration,
    Subject,
    SubjectOffering,
)

_TERM_LABELS = {1: "FIRST", 2: "SECOND", 3: "THIRD"}


def _ordinal_day(day: int) -> str:
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _format_next_term_text(next_date: date | None) -> str:
    if next_date is None:
        return ""
    return f"Next Term Begins on {next_date.strftime('%A')}, {_ordinal_day(next_date.day)} {next_date.strftime('%B, %Y')}."


def _compute_age_label(dob: date | None, ref_date: date) -> str:
    if dob is None:
        return ""
    years = ref_date.year - dob.year - ((ref_date.month, ref_date.day) < (dob.month, dob.day))
    if years < 0:
        return ""
    return f"{years} yrs"


def _map_class_category(dept_name: str | None) -> str:
    if not dept_name:
        return "General"
    lowered = dept_name.lower()
    if "sci" in lowered:
        return "Science"
    if "comm" in lowered or "bus" in lowered:
        return "Commercial"
    return "Arts"


def _normalize_gender(gender: str | None) -> str:
    g = (gender or "").strip().upper()
    if g in ("M", "MALE"):
        return "MALE"
    if g in ("F", "FEMALE"):
        return "FEMALE"
    return g


async def export_e_report_card(
    db: AsyncSession,
    school_id: UUID,
    *,
    class_group_id: UUID | None = None,
    academic_term_id: UUID,
    academic_level_id: UUID | None = None,
    department_id: UUID | None = None,
    next_term_begins: date | None = None,
    current_user: User,
) -> tuple[bytes, str, str]:
    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one_or_none()
    if not school:
        raise ResourceNotFoundException("school", school_id)
    if school.school_sector != "PUBLIC" or school.school_type not in ("SECONDARY", "COMBINED"):
        raise ValidationException(
            "Secondary e-Report Card (.xlsm) export is only enabled for public secondary schools."
        )

    target_term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not target_term:
        raise ResourceNotFoundException("academic term", academic_term_id)
    if target_term.term_order not in (1, 2, 3):
        raise ValidationException("e-Report Card export supports terms 1, 2, and 3 only.")

    session = (
        await db.execute(
            select(AcademicSession).where(
                AcademicSession.id == target_term.academic_session_id,
                AcademicSession.school_id == school_id,
            )
        )
    ).scalar_one()

    if class_group_id is not None:
        cg = (
            await db.execute(
                select(ClassGroup).where(
                    ClassGroup.id == class_group_id,
                    ClassGroup.school_id == school_id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not cg:
            raise ResourceNotFoundException("class group", class_group_id)
        level = (
            await db.execute(
                select(AcademicLevel).where(
                    AcademicLevel.id == cg.academic_level_id,
                    AcademicLevel.school_id == school_id,
                    AcademicLevel.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if not level or level.category not in ("JUNIOR_SECONDARY", "SENIOR_SECONDARY"):
            raise ValidationException(
                "This e-Report Card export is only supported for Secondary class arms."
            )
        if cg.academic_session_id != target_term.academic_session_id:
            raise ValidationException(
                "The selected class arm does not belong to the selected academic term's session."
            )
        xlsm_bytes, filename = await _export_single_arm_xlsm(
            db,
            school=school,
            cg=cg,
            level_category=level.category,
            target_term=target_term,
            session=session,
            next_term_begins=next_term_begins,
            current_user=current_user,
        )
        return xlsm_bytes, filename, "application/vnd.ms-excel.sheet.macroEnabled.12"

    # Multi-arm ZIP export for "All arms"
    cg_stmt = (
        select(ClassGroup, AcademicLevel.category)
        .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
        .where(
            ClassGroup.school_id == school_id,
            ClassGroup.academic_session_id == target_term.academic_session_id,
            ClassGroup.deleted_at.is_(None),
            AcademicLevel.deleted_at.is_(None),
            AcademicLevel.category.in_(("JUNIOR_SECONDARY", "SENIOR_SECONDARY")),
        )
        .order_by(AcademicLevel.level_order, ClassGroup.display_name)
    )
    if academic_level_id is not None:
        cg_stmt = cg_stmt.where(ClassGroup.academic_level_id == academic_level_id)
    if department_id is not None:
        cg_stmt = cg_stmt.where(ClassGroup.department_id == department_id)

    arms = list((await db.execute(cg_stmt)).all())
    if not arms:
        raise ValidationException("No secondary class arms found for the selected filters.")

    permitted_arms: list[tuple[ClassGroup, str]] = []
    for arm, arm_category in arms:
        can_pub = await user_has_permission(
            db,
            current_user,
            "reports:publish",
            department_id=arm.department_id,
            academic_level_id=arm.academic_level_id,
            class_group_id=arm.id,
        )
        can_app = await user_has_permission(
            db,
            current_user,
            "scores:approve",
            department_id=arm.department_id,
            academic_level_id=arm.academic_level_id,
            class_group_id=arm.id,
        )
        if can_pub or can_app:
            permitted_arms.append((arm, arm_category))

    if not permitted_arms:
        raise InsufficientPermissionException("reports:publish")

    zip_buf = io.BytesIO()
    seen_filenames: set[str] = set()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for arm, arm_category in permitted_arms:
            xlsm_bytes, filename = await _export_single_arm_xlsm(
                db,
                school=school,
                cg=arm,
                level_category=arm_category,
                target_term=target_term,
                session=session,
                next_term_begins=next_term_begins,
                current_user=current_user,
            )
            if filename in seen_filenames:
                stem, dot, ext = filename.rpartition(".")
                filename = (
                    f"{stem}_{arm.id.hex[:6]}.{ext}" if dot else f"{filename}_{arm.id.hex[:6]}"
                )
            seen_filenames.add(filename)
            zf.writestr(filename, xlsm_bytes)

    safe_term = sanitize_filename_segment(target_term.name)
    safe_sess = sanitize_filename_segment(session.name)
    return zip_buf.getvalue(), f"E_REPORT_CARDS_{safe_term}_{safe_sess}.zip", "application/zip"


async def _export_single_arm_xlsm(
    db: AsyncSession,
    *,
    school: School,
    cg: ClassGroup,
    level_category: str,
    target_term: AcademicTerm,
    session: AcademicSession,
    next_term_begins: date | None,
    current_user: User,
) -> tuple[bytes, str]:
    school_id = school.id
    can_publish = await user_has_permission(
        db,
        current_user,
        "reports:publish",
        department_id=cg.department_id,
        academic_level_id=cg.academic_level_id,
        class_group_id=cg.id,
    )
    can_approve = await user_has_permission(
        db,
        current_user,
        "scores:approve",
        department_id=cg.department_id,
        academic_level_id=cg.academic_level_id,
        class_group_id=cg.id,
    )
    if not (can_publish or can_approve):
        raise InsufficientPermissionException("reports:publish")

    session_terms = (
        (
            await db.execute(
                select(AcademicTerm)
                .where(
                    AcademicTerm.school_id == school_id,
                    AcademicTerm.academic_session_id == session.id,
                    AcademicTerm.deleted_at.is_(None),
                )
                .order_by(AcademicTerm.term_order)
            )
        )
        .scalars()
        .all()
    )

    terms_up_to_target = [t for t in session_terms if t.term_order <= target_term.term_order]
    target_term_ids = [t.id for t in terms_up_to_target]

    dept_name = None
    if cg.department_id is not None:
        dept_name = (
            await db.execute(
                select(Department.name).where(
                    Department.id == cg.department_id,
                    Department.school_id == school_id,
                    Department.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()

    tutor_name = ""
    if cg.class_teacher_id is not None:
        tutor_row = (
            await db.execute(
                select(User.first_name, User.last_name).where(
                    User.id == cg.class_teacher_id,
                    User.school_id == school_id,
                    User.deleted_at.is_(None),
                )
            )
        ).one_or_none()
        if tutor_row:
            tutor_name = f"{tutor_row.first_name} {tutor_row.last_name}".strip()

    # Load subjects assigned to this ClassGroup (max 18)
    cs_rows = (
        await db.execute(
            select(
                ClassSubject.id,
                Subject.id,
                Subject.name,
                Subject.is_elective,
                Subject.is_trade_subject,
            )
            .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                ClassSubject.school_id == school_id,
                ClassSubject.class_group_id == cg.id,
                ClassSubject.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
            )
            .order_by(Subject.is_elective, Subject.is_trade_subject, Subject.name)
        )
    ).all()
    if len(cs_rows) > MAX_SUBJECTS:
        raise ValidationException(
            f"This class arm has {len(cs_rows)} subjects, which exceeds the 18-subject limit of the e-Report Card template."
        )
    cs_ids = [r[0] for r in cs_rows]
    subject_names = tuple(r[2] for r in cs_rows)
    compulsory_cs_ids = {r[0] for r in cs_rows if not (r[3] or r[4])}

    # Load enrollments for this arm & session
    enrollment_rows = (
        await db.execute(
            select(StudentEnrollment, Student)
            .join(Student, Student.id == StudentEnrollment.student_id)
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.class_group_id == cg.id,
                StudentEnrollment.academic_session_id == session.id,
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
            )
            .order_by(Student.last_name, Student.first_name, Student.admission_number)
        )
    ).all()
    all_enrollment_ids = [e.id for e, _ in enrollment_rows]

    # Bulk-load cards, attendance summaries, behavioral ratings, registrations, and scores
    cards_by_term_enr: dict[tuple[UUID, UUID], TermReportCard] = {}
    attendance_by_term_enr: dict[tuple[UUID, UUID], AttendanceSummary] = {}
    ratings_by_term_enr: dict[tuple[UUID, UUID], StudentTermBehavioralRating] = {}
    registered_pairs: set[tuple[UUID, UUID]] = set()
    # (term_id, enrollment_id, cs_id) -> [ca_obtained, ca_max, exam_obtained, exam_max]
    score_acc: dict[tuple[UUID, UUID, UUID], list[Decimal]] = {}

    if all_enrollment_ids:
        for card in (
            (
                await db.execute(
                    select(TermReportCard).where(
                        TermReportCard.school_id == school_id,
                        TermReportCard.academic_term_id.in_(target_term_ids),
                        TermReportCard.student_enrollment_id.in_(all_enrollment_ids),
                        TermReportCard.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        ):
            cards_by_term_enr[(card.academic_term_id, card.student_enrollment_id)] = card

        for att in (
            (
                await db.execute(
                    select(AttendanceSummary).where(
                        AttendanceSummary.school_id == school_id,
                        AttendanceSummary.academic_term_id.in_(target_term_ids),
                        AttendanceSummary.student_enrollment_id.in_(all_enrollment_ids),
                        AttendanceSummary.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        ):
            attendance_by_term_enr[(att.academic_term_id, att.student_enrollment_id)] = att

        for beh in (
            (
                await db.execute(
                    select(StudentTermBehavioralRating).where(
                        StudentTermBehavioralRating.school_id == school_id,
                        StudentTermBehavioralRating.academic_term_id.in_(target_term_ids),
                        StudentTermBehavioralRating.student_enrollment_id.in_(all_enrollment_ids),
                        StudentTermBehavioralRating.deleted_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        ):
            ratings_by_term_enr[(beh.academic_term_id, beh.student_enrollment_id)] = beh

        if cs_ids:
            for reg_eid, reg_csid in (
                await db.execute(
                    select(
                        StudentSubjectRegistration.student_enrollment_id,
                        StudentSubjectRegistration.class_subject_id,
                    ).where(
                        StudentSubjectRegistration.school_id == school_id,
                        StudentSubjectRegistration.student_enrollment_id.in_(all_enrollment_ids),
                        StudentSubjectRegistration.class_subject_id.in_(cs_ids),
                        StudentSubjectRegistration.is_active.is_(True),
                        StudentSubjectRegistration.deleted_at.is_(None),
                    )
                )
            ).all():
                registered_pairs.add((reg_eid, reg_csid))

            score_rows = (
                await db.execute(
                    select(
                        AssessmentDefinition.academic_term_id,
                        AssessmentScore.student_enrollment_id,
                        AssessmentDefinition.class_subject_id,
                        AssessmentScore.raw_score,
                        AssessmentDefinition.max_score,
                        AssessmentDefinition.weight_percentage,
                        AssessmentDefinition.assessment_type,
                        AssessmentDefinition.code,
                    )
                    .join(
                        AssessmentDefinition,
                        AssessmentDefinition.id == AssessmentScore.assessment_definition_id,
                    )
                    .where(
                        AssessmentScore.school_id == school_id,
                        AssessmentDefinition.academic_term_id.in_(target_term_ids),
                        AssessmentScore.student_enrollment_id.in_(all_enrollment_ids),
                        AssessmentDefinition.class_subject_id.in_(cs_ids),
                        AssessmentScore.score_status == "SCORED",
                        AssessmentScore.deleted_at.is_(None),
                    )
                )
            ).all()
            for (
                t_id,
                e_id,
                cs_id,
                obtained,
                max_sc,
                weight_pct,
                assess_type,
                comp_code,
            ) in score_rows:
                if obtained is None or not max_sc or Decimal(max_sc) <= 0:
                    continue
                bucket = score_acc.setdefault(
                    (t_id, e_id, cs_id),
                    [Decimal("0"), Decimal("0"), Decimal("0"), Decimal("0")],
                )
                w = Decimal(weight_pct) if weight_pct is not None else Decimal("0")
                weighted_val = (Decimal(obtained) / Decimal(max_sc)) * w
                is_exam = (assess_type or "").upper() == "EXAMINATION" or (
                    comp_code or ""
                ).upper() == "EXAM"
                if is_exam:
                    bucket[2] += weighted_val
                    bucket[3] += w
                else:
                    bucket[0] += weighted_val
                    bucket[1] += w

    # Filter roster: active enrollments or enrollments with historical card/scores
    active_roster: list[tuple[int, StudentEnrollment, Student]] = []
    sn = 1
    for enr, st in enrollment_rows:
        is_active = enr.enrollment_status not in ("WITHDRAWN", "TRANSFERRED") and st.status not in (
            "WITHDRAWN",
            "TRANSFERRED",
        )
        has_hist = any((t_id, enr.id) in cards_by_term_enr for t_id in target_term_ids)
        if not (is_active or has_hist):
            continue
        active_roster.append((sn, enr, st))
        sn += 1

    if len(active_roster) > MAX_STUDENTS:
        raise ValidationException(
            f"This class arm has {len(active_roster)} students, exceeding the 500-student limit of the e-Report Card template."
        )

    roster_rows = tuple(
        EReportCardStudentRow(
            serial_no=s_no,
            full_name=" ".join(p for p in (st.last_name, st.first_name, st.middle_name) if p),
            admission_number=st.admission_number,
            gender=_normalize_gender(st.gender),
            class_name=cg.display_name,
            age_label=_compute_age_label(st.date_of_birth, target_term.end_date),
            total_students_in_class=len(active_roster),
            times_school_opened=0,
            times_present=0,
            subject_scores=(),
            affective_ratings=(None,) * 8,
            psychomotor_ratings=(None,) * 7,
        )
        for s_no, enr, st in active_roster
    )

    term_datas: list[EReportCardTermData] = []
    for t in terms_up_to_target:
        # Determine next term date
        next_date = next_term_begins if t.id == target_term.id and next_term_begins else None
        if next_date is None:
            following = [st_t for st_t in session_terms if st_t.term_order == t.term_order + 1]
            if following:
                next_date = following[0].start_date
        next_term_text = _format_next_term_text(next_date)

        term_active_count = sum(
            1
            for _s_no, enr, st in active_roster
            if (t.id, enr.id) in cards_by_term_enr
            or (
                enr.enrollment_status not in ("WITHDRAWN", "TRANSFERRED")
                and st.status not in ("WITHDRAWN", "TRANSFERRED")
            )
        )
        term_students: list[EReportCardStudentRow] = []
        for s_no, enr, st in active_roster:
            card = cards_by_term_enr.get((t.id, enr.id))
            att = attendance_by_term_enr.get((t.id, enr.id))
            beh = ratings_by_term_enr.get((t.id, enr.id))
            in_term_count = (
                card.total_students_in_arm
                if card and card.total_students_in_arm
                else term_active_count
            )

            if card and card.publication_status == "PUBLISHED":
                opened = card.times_school_opened
                present = card.times_present
            elif att is not None:
                opened = att.times_school_opened
                present = att.times_present
            elif card is not None:
                opened = card.times_school_opened
                present = card.times_present
            else:
                opened = 0
                present = 0

            subj_scores: list[EReportCardSubjectScore] = []
            for cs_id in cs_ids:
                is_offered = cs_id in compulsory_cs_ids or (enr.id, cs_id) in registered_pairs
                bucket = score_acc.get((t.id, enr.id, cs_id))
                if not is_offered or bucket is None:
                    subj_scores.append(EReportCardSubjectScore(ca_score=None, exam_score=None))
                    continue
                ca_obt, ca_max, ex_obt, ex_max = bucket
                ca_norm = (
                    (ca_obt / ca_max * Decimal("30")).quantize(
                        Decimal("0.1"), rounding=ROUND_HALF_UP
                    )
                    if ca_max > 0
                    else Decimal("0")
                )
                ex_norm = (
                    (ex_obt / ex_max * Decimal("70")).quantize(
                        Decimal("0.1"), rounding=ROUND_HALF_UP
                    )
                    if ex_max > 0
                    else Decimal("0")
                )
                subj_scores.append(EReportCardSubjectScore(ca_score=ca_norm, exam_score=ex_norm))

            aff = tuple(getattr(beh, k) if beh else None for k in AFFECTIVE_KEYS)
            psy = tuple(getattr(beh, k) if beh else None for k in PSYCHOMOTOR_KEYS)
            t_comment = (
                card.teacher_comment
                if card and card.teacher_comment
                else (beh.teacher_comment if beh and beh.teacher_comment else "")
            )
            p_comment = (
                card.principal_comment
                if card and card.principal_comment
                else (beh.principal_comment if beh and beh.principal_comment else "")
            )

            term_students.append(
                EReportCardStudentRow(
                    serial_no=s_no,
                    full_name=" ".join(
                        p for p in (st.last_name, st.first_name, st.middle_name) if p
                    ),
                    admission_number=st.admission_number,
                    gender=_normalize_gender(st.gender),
                    class_name=cg.display_name,
                    age_label=_compute_age_label(st.date_of_birth, t.end_date),
                    total_students_in_class=in_term_count,
                    times_school_opened=opened,
                    times_present=present,
                    subject_scores=tuple(subj_scores),
                    affective_ratings=aff,
                    psychomotor_ratings=psy,
                    teacher_comment=t_comment,
                    principal_comment=p_comment,
                    tutor_name=tutor_name,
                )
            )

        term_datas.append(
            EReportCardTermData(
                term_order=t.term_order,
                term_label=_TERM_LABELS[t.term_order],
                session_name=session.name,
                next_term_begins_text=next_term_text,
                students=tuple(term_students),
            )
        )

    workbook_input = EReportCardWorkbookInput(
        school_name=school.name,
        class_category=_map_class_category(dept_name),
        subject_names=subject_names,
        roster_students=roster_rows,
        terms=tuple(term_datas),
        level_category=level_category,
    )

    xlsm_bytes = await asyncio.to_thread(build_e_report_card_xlsm, workbook_input)
    safe_cg = sanitize_filename_segment(cg.display_name)
    safe_term = sanitize_filename_segment(target_term.name)
    safe_sess = sanitize_filename_segment(session.name)
    filename = f"E_REPORT_CARD_{safe_cg}_{safe_term}_{safe_sess}.xlsm"
    return xlsm_bytes, filename
