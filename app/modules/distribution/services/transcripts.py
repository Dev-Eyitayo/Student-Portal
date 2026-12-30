"""Multi-term student academic transcript builder."""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    InsufficientPermissionException,
    ResourceNotFoundException,
)
from app.core.permissions import user_has_permission
from app.core.storage import storage_service
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore
from app.modules.computation.models import SubjectResult, TermReportCard
from app.modules.distribution.schemas import (
    ReportSchoolInfo,
    StudentTranscriptResponse,
    TranscriptStudentInfo,
    TranscriptTermItem,
)
from app.modules.distribution.services.verification import _assemble_verified_report_card_response
from app.modules.identity.models import School, SchoolConfiguration, StaffProfile, User
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import ClassSubject, Subject, SubjectOffering


async def get_student_transcript(
    db: AsyncSession,
    school_id: UUID,
    student_id: UUID,
    current_user: User,
) -> StudentTranscriptResponse:
    student = (
        await db.execute(
            select(Student).where(
                Student.id == student_id,
                Student.school_id == school_id,
                Student.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if student is None:
        raise ResourceNotFoundException("student", student_id)

    enrollments = list(
        (
            await db.execute(
                select(StudentEnrollment)
                .join(AcademicSession, AcademicSession.id == StudentEnrollment.academic_session_id)
                .where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.student_id == student_id,
                    StudentEnrollment.deleted_at.is_(None),
                )
                .order_by(AcademicSession.start_date.asc())
            )
        )
        .scalars()
        .all()
    )

    has_access = False
    for perm in ("students:register", "students:enroll", "reports:publish", "scores:approve"):
        if await user_has_permission(db, current_user, perm):
            has_access = True
            break
    if not has_access and enrollments:
        cg_ids = [e.class_group_id for e in enrollments]
        ct_match = (
            await db.execute(
                select(ClassGroup.id).where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.id.in_(cg_ids),
                    ClassGroup.class_teacher_id == current_user.id,
                    ClassGroup.deleted_at.is_(None),
                )
            )
        ).first()
        has_access = ct_match is not None
    if not has_access:
        raise InsufficientPermissionException(permission_code="reports:publish")

    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one()
    config = (
        await db.execute(
            select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
        )
    ).scalar_one_or_none()

    current_class_name: str | None = None
    if enrollments:
        latest_cg = (
            await db.execute(
                select(ClassGroup.display_name).where(
                    ClassGroup.id == enrollments[-1].class_group_id
                )
            )
        ).scalar_one_or_none()
        current_class_name = latest_cg

    enrollment_by_id = {e.id: e for e in enrollments}
    terms: list[TranscriptTermItem] = []
    if enrollment_by_id:
        card_rows = (
            (
                await db.execute(
                    select(TermReportCard)
                    .join(AcademicTerm, AcademicTerm.id == TermReportCard.academic_term_id)
                    .join(AcademicSession, AcademicSession.id == AcademicTerm.academic_session_id)
                    .where(
                        TermReportCard.school_id == school_id,
                        TermReportCard.student_enrollment_id.in_(list(enrollment_by_id.keys())),
                        TermReportCard.deleted_at.is_(None),
                    )
                    .order_by(AcademicSession.start_date.asc(), AcademicTerm.term_order.asc())
                )
            )
            .scalars()
            .all()
        )

        now = datetime.now(UTC)
        if card_rows:
            term_ids = list({c.academic_term_id for c in card_rows})
            enr_ids = list({c.student_enrollment_id for c in card_rows})
            cg_ids = list({enrollment_by_id[eid].class_group_id for eid in enr_ids})

            terms_by_id = {
                t.id: t
                for t in (
                    await db.execute(select(AcademicTerm).where(AcademicTerm.id.in_(term_ids)))
                )
                .scalars()
                .all()
            }
            session_ids = list({t.academic_session_id for t in terms_by_id.values()})
            sessions_by_id = {
                s.id: s
                for s in (
                    await db.execute(
                        select(AcademicSession).where(AcademicSession.id.in_(session_ids))
                    )
                )
                .scalars()
                .all()
            }
            cgs_by_id = {
                cg.id: cg
                for cg in (await db.execute(select(ClassGroup).where(ClassGroup.id.in_(cg_ids))))
                .scalars()
                .all()
            }
            level_ids = list({cg.academic_level_id for cg in cgs_by_id.values()})
            levels_by_id = {
                lvl.id: lvl
                for lvl in (
                    await db.execute(select(AcademicLevel).where(AcademicLevel.id.in_(level_ids)))
                )
                .scalars()
                .all()
            }
            dept_ids = list({cg.department_id for cg in cgs_by_id.values() if cg.department_id})
            depts_by_id: dict[UUID, Department] = {}
            if dept_ids:
                depts_by_id = {
                    d.id: d
                    for d in (
                        await db.execute(select(Department).where(Department.id.in_(dept_ids)))
                    )
                    .scalars()
                    .all()
                }

            all_subject_rows = (
                await db.execute(
                    select(SubjectResult, Subject)
                    .join(ClassSubject, ClassSubject.id == SubjectResult.class_subject_id)
                    .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
                    .join(Subject, Subject.id == SubjectOffering.subject_id)
                    .where(
                        SubjectResult.school_id == school_id,
                        SubjectResult.academic_term_id.in_(term_ids),
                        SubjectResult.student_enrollment_id.in_(enr_ids),
                        SubjectResult.deleted_at.is_(None),
                    )
                    .order_by(Subject.name.asc())
                )
            ).all()
            subjects_by_key: dict[tuple[UUID, UUID], list[tuple[SubjectResult, Subject]]] = {}
            for res, subj in all_subject_rows:
                subjects_by_key.setdefault(
                    (res.academic_term_id, res.student_enrollment_id), []
                ).append((res, subj))

            all_score_rows = (
                await db.execute(
                    select(
                        AssessmentDefinition.academic_term_id,
                        AssessmentScore.student_enrollment_id,
                        AssessmentDefinition.class_subject_id,
                        AssessmentDefinition.assessment_type,
                        AssessmentDefinition.max_score,
                        AssessmentDefinition.weight_percentage,
                        AssessmentScore.score_status,
                        AssessmentScore.raw_score,
                    )
                    .join(
                        AssessmentDefinition,
                        AssessmentDefinition.id == AssessmentScore.assessment_definition_id,
                    )
                    .where(
                        AssessmentScore.school_id == school_id,
                        AssessmentScore.student_enrollment_id.in_(enr_ids),
                        AssessmentDefinition.academic_term_id.in_(term_ids),
                    )
                )
            ).all()
            scores_by_key: dict[
                tuple[UUID, UUID], list[tuple[UUID, str, Decimal, Decimal, str, Decimal | None]]
            ] = {}
            for tid, eid, cs_id, atype, max_s, weight_p, s_status, raw_s in all_score_rows:
                scores_by_key.setdefault((tid, eid), []).append(
                    (cs_id, atype, max_s, weight_p, s_status, raw_s)
                )

            teacher_ids = list(
                {cg.class_teacher_id for cg in cgs_by_id.values() if cg.class_teacher_id}
            )
            sig_by_teacher_id: dict[UUID, str | None] = {}
            if teacher_ids:
                sig_rows = (
                    await db.execute(
                        select(StaffProfile.user_id, StaffProfile.signature_image_url).where(
                            StaffProfile.school_id == school_id,
                            StaffProfile.user_id.in_(teacher_ids),
                        )
                    )
                ).all()
                sig_by_teacher_id = {
                    uid: storage_service.public_url(path) for uid, path in sig_rows
                }

            for card in card_rows:
                enrollment = enrollment_by_id[card.student_enrollment_id]
                term = terms_by_id[card.academic_term_id]
                session = sessions_by_id[term.academic_session_id]
                class_group = cgs_by_id[enrollment.class_group_id]
                level = levels_by_id[class_group.academic_level_id]
                dept_name = (
                    depts_by_id[class_group.department_id].name
                    if class_group.department_id and class_group.department_id in depts_by_id
                    else None
                )
                report_card = _assemble_verified_report_card_response(
                    card=card,
                    student=student,
                    school=school,
                    config=config,
                    term=term,
                    session=session,
                    class_group=class_group,
                    level=level,
                    department_name=dept_name,
                    subject_rows=subjects_by_key.get(
                        (card.academic_term_id, card.student_enrollment_id), []
                    ),
                    score_rows=scores_by_key.get(
                        (card.academic_term_id, card.student_enrollment_id), []
                    ),
                    class_teacher_signature_url=sig_by_teacher_id.get(class_group.class_teacher_id)
                    if class_group.class_teacher_id
                    else None,
                    now=now,
                )
                terms.append(
                    TranscriptTermItem(
                        report_card_id=card.id,
                        academic_session_id=session.id,
                        session_name=session.name,
                        academic_term_id=term.id,
                        term_name=term.name,
                        term_order=term.term_order,
                        class_group_name=class_group.display_name,
                        academic_level_name=level.name,
                        department_name=dept_name,
                        publication_status=card.publication_status,
                        report_card=report_card,
                    )
                )

    cumulative_average: Decimal | None = None
    if terms:
        total_pct = sum((t.report_card.summary.percentage for t in terms), Decimal("0.00"))
        cumulative_average = (total_pct / Decimal(len(terms))).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

    full_name = " ".join(
        part for part in (student.first_name, student.middle_name, student.last_name) if part
    )
    return StudentTranscriptResponse(
        school=ReportSchoolInfo(
            name=school.name,
            school_type=school.school_type,
            address=school.address,
            city=school.city,
            state=school.state,
            logo_url=storage_service.public_url(school.logo_storage_path),
            stamp_url=storage_service.public_url(school.stamp_image_url),
            principal_signature_url=storage_service.public_url(school.principal_signature_url),
            report_card_template_id=config.report_card_template_id if config else "default_v1",
        ),
        student=TranscriptStudentInfo(
            id=student.id,
            admission_number=student.admission_number,
            full_name=full_name,
            gender=student.gender,
            status=student.status,
            current_class_name=current_class_name,
        ),
        terms=terms,
        cumulative_average=cumulative_average,
    )
