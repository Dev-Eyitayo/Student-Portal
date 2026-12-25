"""Services for public Senior Secondary behavioral ratings, preset comments,
and fast band-based auto-commenting.
"""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import AuditContext
from app.core.exceptions import (
    ConflictException,
    InsufficientPermissionException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.permissions import user_has_permission
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
)
from app.modules.assessments.models import AssessmentDefinition, AssessmentScore
from app.modules.audit.services import record_audit_log
from app.modules.common.schemas import PageMeta
from app.modules.computation.e_report_card_xlsm import AFFECTIVE_KEYS, PSYCHOMOTOR_KEYS
from app.modules.computation.models import TermReportCard
from app.modules.distribution.comment_presets import (
    PRINCIPAL_PROMOTION_COMMENT_PRESETS,
    PRINCIPAL_TERM_COMMENT_PRESETS,
    TUTOR_COMMENT_CATEGORIES,
    pick_principal_comment_for_band,
    pick_tutor_comment_for_band,
)
from app.modules.distribution.models import StudentTermBehavioralRating
from app.modules.distribution.schemas import (
    AutoFillCommentsRequest,
    AutoFillCommentsResponse,
    BehavioralRatingsBulkRequest,
    BehavioralRatingsBulkResponse,
    BehavioralRatingsListResponse,
    BehavioralRatingStudentRow,
    CommentPresetCategoryOut,
    CommentPresetsResponse,
)
from app.modules.identity.models import School, User
from app.modules.students.models import Student, StudentEnrollment
from app.modules.subjects.models import ClassSubject

_ALL_TRAIT_KEYS = (*AFFECTIVE_KEYS, *PSYCHOMOTOR_KEYS)


def get_comment_presets() -> CommentPresetsResponse:
    return CommentPresetsResponse(
        tutor_categories=[
            CommentPresetCategoryOut(
                key=cat.key,
                label=cat.label,
                comments=list(cat.comments),
            )
            for cat in TUTOR_COMMENT_CATEGORIES
        ],
        principal_term_presets=list(PRINCIPAL_TERM_COMMENT_PRESETS),
        principal_promotion_presets=list(PRINCIPAL_PROMOTION_COMMENT_PRESETS),
    )


async def _validate_public_secondary_context(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID | None,
    academic_term_id: UUID,
    current_user: User,
) -> tuple[School, list[tuple[ClassGroup, AcademicLevel]], AcademicTerm, bool]:
    school = (
        await db.execute(select(School).where(School.id == school_id))
    ).scalar_one_or_none()
    if not school:
        raise ResourceNotFoundException("school", school_id)
    if school.school_sector != "PUBLIC" or school.school_type not in ("SECONDARY", "COMBINED"):
        raise ValidationException(
            "Behavioral ratings are only enabled for public secondary schools."
        )

    term = (
        await db.execute(
            select(AcademicTerm).where(
                AcademicTerm.id == academic_term_id,
                AcademicTerm.school_id == school_id,
                AcademicTerm.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not term:
        raise ResourceNotFoundException("academic term", academic_term_id)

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
                "This workspace is only available for Secondary class arms."
            )
        if cg.academic_session_id != term.academic_session_id:
            raise ValidationException(
                "The selected class arm does not belong to the selected academic term's session."
            )

        is_class_teacher = cg.class_teacher_id == current_user.id
        can_publish = await user_has_permission(
            db,
            current_user,
            "reports:publish",
            department_id=cg.department_id,
            academic_level_id=cg.academic_level_id,
            class_group_id=cg.id,
        )
        if not (is_class_teacher or can_publish):
            raise InsufficientPermissionException("reports:publish")
        return school, [(cg, level)], term, can_publish

    # All accessible secondary class arms in this session
    arm_rows = (
        await db.execute(
            select(ClassGroup, AcademicLevel)
            .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
            .where(
                ClassGroup.school_id == school_id,
                ClassGroup.academic_session_id == term.academic_session_id,
                ClassGroup.deleted_at.is_(None),
                AcademicLevel.deleted_at.is_(None),
                AcademicLevel.category.in_(("JUNIOR_SECONDARY", "SENIOR_SECONDARY")),
            )
            .order_by(AcademicLevel.level_order, ClassGroup.display_name)
        )
    ).all()

    accessible: list[tuple[ClassGroup, AcademicLevel]] = []
    can_publish_all = True
    for cg, level in arm_rows:
        is_ct = cg.class_teacher_id == current_user.id
        can_pub = await user_has_permission(
            db,
            current_user,
            "reports:publish",
            department_id=cg.department_id,
            academic_level_id=cg.academic_level_id,
            class_group_id=cg.id,
        )
        if is_ct or can_pub:
            accessible.append((cg, level))
            if not can_pub:
                can_publish_all = False

    if not accessible:
        raise InsufficientPermissionException("reports:publish")

    return school, accessible, term, can_publish_all


async def _load_arm_averages(
    db: AsyncSession,
    school_id: UUID,
    class_group_ids: list[UUID],
    academic_term_id: UUID,
    enrollment_ids: list[UUID],
    cards_by_enrollment: dict[UUID, TermReportCard],
) -> dict[UUID, Decimal | None]:
    """Return TermReportCard overall_percentage where computed, or provisional live averages."""
    avgs: dict[UUID, Decimal | None] = {}
    missing_ids: list[UUID] = []
    for eid in enrollment_ids:
        card = cards_by_enrollment.get(eid)
        if card is not None:
            avgs[eid] = card.overall_percentage
        else:
            missing_ids.append(eid)

    if not missing_ids:
        return avgs

    # Weighted provisional average per subject, then averaged per student
    rows = (
        await db.execute(
            select(
                AssessmentScore.student_enrollment_id,
                AssessmentDefinition.class_subject_id,
                AssessmentScore.raw_score,
                AssessmentDefinition.max_score,
                AssessmentDefinition.weight_percentage,
            )
            .join(
                AssessmentDefinition,
                AssessmentDefinition.id == AssessmentScore.assessment_definition_id,
            )
            .join(
                ClassSubject,
                ClassSubject.id == AssessmentDefinition.class_subject_id,
            )
            .where(
                AssessmentScore.school_id == school_id,
                AssessmentDefinition.academic_term_id == academic_term_id,
                AssessmentScore.student_enrollment_id.in_(missing_ids),
                AssessmentScore.score_status == "SCORED",
                AssessmentScore.deleted_at.is_(None),
                ClassSubject.class_group_id.in_(class_group_ids),
            )
        )
    ).all()

    subj_totals: dict[tuple[UUID, UUID], list[Decimal]] = {}
    for eid, cs_id, raw_score, max_score, weight_pct in rows:
        if raw_score is None or not max_score or Decimal(max_score) <= 0:
            continue
        w = Decimal(weight_pct) if weight_pct is not None else Decimal("0")
        bucket = subj_totals.setdefault((eid, cs_id), [Decimal("0"), Decimal("0")])
        bucket[0] += (Decimal(raw_score) / Decimal(max_score)) * w
        bucket[1] += w

    student_subjs: dict[UUID, list[Decimal]] = {}
    for (eid, _cs_id), (weighted_obt, weighted_max) in subj_totals.items():
        if weighted_max > 0:
            subj_pct = (weighted_obt / weighted_max) * Decimal("100")
            student_subjs.setdefault(eid, []).append(subj_pct)

    for eid in missing_ids:
        pcts = student_subjs.get(eid)
        if pcts:
            avg = (sum(pcts) / Decimal(len(pcts))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            avgs[eid] = avg
        else:
            avgs[eid] = None
    return avgs


async def _build_student_rows(
    db: AsyncSession,
    school_id: UUID,
    arm_pairs: list[tuple[ClassGroup, AcademicLevel]],
    term: AcademicTerm,
) -> tuple[list[BehavioralRatingStudentRow], bool]:
    cg_map = {cg.id: cg for cg, _ in arm_pairs}
    cg_ids = list(cg_map.keys())
    enrollments = (
        await db.execute(
            select(StudentEnrollment, Student)
            .join(Student, Student.id == StudentEnrollment.student_id)
            .where(
                StudentEnrollment.school_id == school_id,
                StudentEnrollment.class_group_id.in_(cg_ids),
                StudentEnrollment.academic_session_id == term.academic_session_id,
                StudentEnrollment.deleted_at.is_(None),
                Student.deleted_at.is_(None),
                StudentEnrollment.enrollment_status.notin_(("WITHDRAWN", "TRANSFERRED")),
                Student.status.notin_(("WITHDRAWN", "TRANSFERRED")),
            )
            .order_by(Student.last_name, Student.first_name, Student.admission_number)
        )
    ).all()

    enrollment_ids = [e.id for e, _ in enrollments]
    if not enrollment_ids:
        return [], bool(term.is_locked_for_scoring)

    ratings_map = {
        r.student_enrollment_id: r
        for r in (
            await db.execute(
                select(StudentTermBehavioralRating).where(
                    StudentTermBehavioralRating.school_id == school_id,
                    StudentTermBehavioralRating.academic_term_id == term.id,
                    StudentTermBehavioralRating.student_enrollment_id.in_(enrollment_ids),
                    StudentTermBehavioralRating.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    }

    cards_map = {
        c.student_enrollment_id: c
        for c in (
            await db.execute(
                select(TermReportCard).where(
                    TermReportCard.school_id == school_id,
                    TermReportCard.academic_term_id == term.id,
                    TermReportCard.student_enrollment_id.in_(enrollment_ids),
                    TermReportCard.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    }

    avgs = await _load_arm_averages(db, school_id, cg_ids, term.id, enrollment_ids, cards_map)
    any_published = any(c.publication_status == "PUBLISHED" for c in cards_map.values())
    is_locked = bool(term.is_locked_for_scoring or any_published)

    rows: list[BehavioralRatingStudentRow] = []
    for enrollment, student in enrollments:
        rating = ratings_map.get(enrollment.id)
        card = cards_map.get(enrollment.id)
        avg_pct = avgs.get(enrollment.id)
        full_name = " ".join(
            part for part in (student.last_name, student.first_name, student.middle_name) if part
        )
        teacher_comment = (
            card.teacher_comment
            if card and card.teacher_comment
            else (rating.teacher_comment if rating else None)
        )
        principal_comment = (
            card.principal_comment
            if card and card.principal_comment
            else (rating.principal_comment if rating else None)
        )
        row_kwargs = {
            key: getattr(rating, key) if rating else None for key in _ALL_TRAIT_KEYS
        }
        cg = cg_map[enrollment.class_group_id]
        rows.append(
            BehavioralRatingStudentRow(
                student_enrollment_id=enrollment.id,
                student_id=student.id,
                class_group_id=cg.id,
                class_group_name=cg.display_name,
                admission_number=student.admission_number,
                full_name=full_name,
                avg_percentage=avg_pct,
                has_passed=(avg_pct >= Decimal("40")) if avg_pct is not None else None,
                teacher_comment=teacher_comment,
                principal_comment=principal_comment,
                is_published=bool(card and card.publication_status == "PUBLISHED"),
                **row_kwargs,
            )
        )
    return rows, is_locked


def _filter_behavioral_rows(
    rows: list[BehavioralRatingStudentRow],
    *,
    filter_mode: str = "all",
    search: str | None = None,
) -> list[BehavioralRatingStudentRow]:
    q = (search or "").strip().lower()
    out: list[BehavioralRatingStudentRow] = []
    for s in rows:
        if q:
            if (
                q not in s.full_name.lower()
                and q not in s.admission_number.lower()
                and q not in s.class_group_name.lower()
            ):
                continue
        if filter_mode == "missing_tutor" and (s.teacher_comment and s.teacher_comment.strip()):
            continue
        if filter_mode == "missing_principal" and (
            s.principal_comment and s.principal_comment.strip()
        ):
            continue
        if filter_mode == "unrated" and any(getattr(s, k) is not None for k in _ALL_TRAIT_KEYS):
            continue
        if filter_mode == "high" and (s.avg_percentage is None or s.avg_percentage < Decimal("70")):
            continue
        if filter_mode == "low" and (s.avg_percentage is None or s.avg_percentage >= Decimal("40")):
            continue
        out.append(s)
    return out


async def list_behavioral_ratings(
    db: AsyncSession,
    school_id: UUID,
    class_group_id: UUID | None,
    academic_term_id: UUID,
    current_user: User,
    *,
    filter_mode: str = "all",
    search: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> BehavioralRatingsListResponse:
    _, arm_pairs, term, can_publish = await _validate_public_secondary_context(
        db, school_id, class_group_id, academic_term_id, current_user
    )
    all_rows, is_locked = await _build_student_rows(db, school_id, arm_pairs, term)
    filtered = _filter_behavioral_rows(all_rows, filter_mode=filter_mode, search=search)
    total = len(filtered)
    total_pages = max(1, (total + page_size - 1) // page_size) if total > 0 else 0
    start = (page - 1) * page_size
    paged_rows = filtered[start : start + page_size]

    single_cg = arm_pairs[0][0] if class_group_id is not None else None
    return BehavioralRatingsListResponse(
        class_group_id=single_cg.id if single_cg else None,
        class_group_name=single_cg.display_name if single_cg else "All class arms",
        academic_term_id=term.id,
        academic_term_name=term.name,
        term_order=term.term_order,
        is_locked=is_locked,
        can_edit_principal_comment=can_publish,
        total_students=len(all_rows),
        meta=PageMeta(page=page, page_size=page_size, total=total, total_pages=total_pages),
        students=paged_rows,
    )


async def bulk_save_behavioral_ratings(
    db: AsyncSession,
    school_id: UUID,
    req: BehavioralRatingsBulkRequest,
    current_user: User,
    audit: AuditContext,
) -> BehavioralRatingsBulkResponse:
    _, arm_pairs, term, can_publish = await _validate_public_secondary_context(
        db, school_id, req.class_group_id, req.academic_term_id, current_user
    )

    if term.is_locked_for_scoring:
        raise ConflictException(
            "This academic term is locked for scoring, so behavioral ratings and remarks cannot be edited."
        )

    if req.apply_to_filter:
        if "principal_comment" in req.model_fields_set and not can_publish:
            raise InsufficientPermissionException("reports:publish")
        all_rows, is_locked = await _build_student_rows(db, school_id, arm_pairs, term)
        if is_locked:
            raise ConflictException(
                "Remarks cannot be edited because results for this class arm are already published."
            )
        matching = _filter_behavioral_rows(
            all_rows, filter_mode=req.filter_mode, search=req.search
        )
        if not matching:
            return BehavioralRatingsBulkResponse(
                updated_count=0,
                message="No matching students found for the selected filter.",
            )
        req_enrollment_ids = [r.student_enrollment_id for r in matching]
        items_to_apply: list[tuple[UUID, str | None, str | None]] = [
            (
                r.student_enrollment_id,
                req.teacher_comment.strip() if req.teacher_comment else None,
                req.principal_comment.strip() if req.principal_comment else None,
            )
            for r in matching
        ]
        existing_ratings = {
            r.student_enrollment_id: r
            for r in (
                await db.execute(
                    select(StudentTermBehavioralRating)
                    .where(
                        StudentTermBehavioralRating.school_id == school_id,
                        StudentTermBehavioralRating.academic_term_id == term.id,
                        StudentTermBehavioralRating.student_enrollment_id.in_(req_enrollment_ids),
                        StudentTermBehavioralRating.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        }
        cards_map = {
            c.student_enrollment_id: c
            for c in (
                await db.execute(
                    select(TermReportCard)
                    .where(
                        TermReportCard.school_id == school_id,
                        TermReportCard.academic_term_id == term.id,
                        TermReportCard.student_enrollment_id.in_(req_enrollment_ids),
                        TermReportCard.deleted_at.is_(None),
                    )
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        }
        if any(c.publication_status == "PUBLISHED" for c in cards_map.values()):
            raise ConflictException(
                "Remarks cannot be edited because results for this class arm are already published."
            )
        for eid, tc_val, pc_val in items_to_apply:
            rating = existing_ratings.get(eid)
            if not rating:
                rating = StudentTermBehavioralRating(
                    school_id=school_id,
                    academic_term_id=term.id,
                    student_enrollment_id=eid,
                )
                db.add(rating)
                existing_ratings[eid] = rating
            if "teacher_comment" in req.model_fields_set:
                rating.teacher_comment = tc_val or None
            if "principal_comment" in req.model_fields_set and can_publish:
                rating.principal_comment = pc_val or None
            rating.updated_by_id = current_user.id
            card = cards_map.get(eid)
            if card and card.publication_status != "PUBLISHED":
                if "teacher_comment" in req.model_fields_set:
                    card.teacher_comment = rating.teacher_comment
                if "principal_comment" in req.model_fields_set and can_publish:
                    card.principal_comment = rating.principal_comment
        record_audit_log(
            db,
            audit,
            action="BEHAVIORAL_RATINGS_BULK_UPDATED",
            resource_type="StudentTermBehavioralRating",
            resource_id=req.class_group_id or term.id,
            diff_payload={"academic_term_id": str(term.id), "updated_count": len(items_to_apply)},
        )
        try:
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictException(
                "A concurrent update occurred while saving behavioral ratings. Please retry."
            ) from exc
        return BehavioralRatingsBulkResponse(
            updated_count=len(items_to_apply),
            message=f"Saved remarks for {len(items_to_apply)} matching student(s).",
        )

    if not req.items:
        raise ValidationException("Please provide at least one student rating to save.")
    if len({item.student_enrollment_id for item in req.items}) != len(req.items):
        raise ValidationException("Duplicate student enrollment entries in bulk request.")
    req_enrollment_ids = [item.student_enrollment_id for item in req.items]
    cg_ids = [cg.id for cg, _ in arm_pairs]
    valid_enrollments = set(
        (
            await db.execute(
                select(StudentEnrollment.id).where(
                    StudentEnrollment.id.in_(req_enrollment_ids),
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.class_group_id.in_(cg_ids),
                    StudentEnrollment.academic_session_id == term.academic_session_id,
                    StudentEnrollment.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    for eid in req_enrollment_ids:
        if eid not in valid_enrollments:
            raise ResourceNotFoundException("student enrollment", eid)

    # Check if any TermReportCard in this arm/term is PUBLISHED (locking against concurrent publish)
    published_exists = (
        await db.execute(
            select(TermReportCard.id)
            .join(StudentEnrollment, StudentEnrollment.id == TermReportCard.student_enrollment_id)
            .where(
                TermReportCard.school_id == school_id,
                TermReportCard.academic_term_id == term.id,
                StudentEnrollment.class_group_id.in_(cg_ids),
                TermReportCard.publication_status == "PUBLISHED",
                TermReportCard.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if published_exists:
        raise ConflictException(
            "Remarks and behavioral ratings cannot be edited because results for this class arm are already published."
        )

    # Partial-update guard on principal_comment
    if not can_publish:
        for item in req.items:
            if "principal_comment" in item.model_fields_set:
                raise InsufficientPermissionException("reports:publish")

    existing_ratings = {
        r.student_enrollment_id: r
        for r in (
            await db.execute(
                select(StudentTermBehavioralRating)
                .where(
                    StudentTermBehavioralRating.school_id == school_id,
                    StudentTermBehavioralRating.academic_term_id == term.id,
                    StudentTermBehavioralRating.student_enrollment_id.in_(req_enrollment_ids),
                    StudentTermBehavioralRating.deleted_at.is_(None),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }

    cards_map = {
        c.student_enrollment_id: c
        for c in (
            await db.execute(
                select(TermReportCard)
                .where(
                    TermReportCard.school_id == school_id,
                    TermReportCard.academic_term_id == term.id,
                    TermReportCard.student_enrollment_id.in_(req_enrollment_ids),
                    TermReportCard.deleted_at.is_(None),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }
    if any(c.publication_status == "PUBLISHED" for c in cards_map.values()):
        raise ConflictException(
            "Remarks and behavioral ratings cannot be edited because results for this class arm are already published."
        )

    for item in req.items:
        rating = existing_ratings.get(item.student_enrollment_id)
        if not rating:
            rating = StudentTermBehavioralRating(
                school_id=school_id,
                academic_term_id=term.id,
                student_enrollment_id=item.student_enrollment_id,
            )
            db.add(rating)
            existing_ratings[item.student_enrollment_id] = rating

        for key in _ALL_TRAIT_KEYS:
            if key in item.model_fields_set:
                setattr(rating, key, getattr(item, key))

        if "teacher_comment" in item.model_fields_set:
            cleaned_tc = item.teacher_comment.strip() if item.teacher_comment else None
            rating.teacher_comment = cleaned_tc or None
        if "principal_comment" in item.model_fields_set and can_publish:
            cleaned_pc = item.principal_comment.strip() if item.principal_comment else None
            rating.principal_comment = cleaned_pc or None

        rating.updated_by_id = current_user.id

        # Mirror to TermReportCard if present and not PUBLISHED
        card = cards_map.get(item.student_enrollment_id)
        if card and card.publication_status != "PUBLISHED":
            if "teacher_comment" in item.model_fields_set:
                card.teacher_comment = rating.teacher_comment
            if "principal_comment" in item.model_fields_set and can_publish:
                card.principal_comment = rating.principal_comment

    record_audit_log(
        db,
        audit,
        action="BEHAVIORAL_RATINGS_BULK_UPDATED",
        resource_type="StudentTermBehavioralRating",
        resource_id=req.class_group_id or term.id,
        diff_payload={
            "academic_term_id": str(term.id),
            "updated_count": len(req.items),
        },
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(
            "A concurrent update occurred while saving behavioral ratings. Please retry."
        ) from exc
    return BehavioralRatingsBulkResponse(
        updated_count=len(req.items),
        message=f"Saved behavioral ratings and remarks for {len(req.items)} student(s).",
    )


async def auto_fill_comments(
    db: AsyncSession,
    school_id: UUID,
    req: AutoFillCommentsRequest,
    current_user: User,
    audit: AuditContext,
) -> AutoFillCommentsResponse:
    _, arm_pairs, term, can_publish = await _validate_public_secondary_context(
        db, school_id, req.class_group_id, req.academic_term_id, current_user
    )
    level_by_cg = {cg.id: level for cg, level in arm_pairs}

    if req.target in ("principal", "both") and not can_publish:
        raise InsufficientPermissionException("reports:publish")

    if term.is_locked_for_scoring:
        raise ConflictException(
            "This academic term is locked for scoring, so comments cannot be auto-filled."
        )

    rows, is_locked = await _build_student_rows(db, school_id, arm_pairs, term)
    if is_locked:
        raise ConflictException(
            "Comments cannot be edited because results for this class arm are already published."
        )
    if not rows:
        return AutoFillCommentsResponse(
            updated_count=0,
            message="No active students found in this class arm.",
            students=[],
        )

    enrollment_ids = [r.student_enrollment_id for r in rows]
    existing_ratings = {
        r.student_enrollment_id: r
        for r in (
            await db.execute(
                select(StudentTermBehavioralRating)
                .where(
                    StudentTermBehavioralRating.school_id == school_id,
                    StudentTermBehavioralRating.academic_term_id == term.id,
                    StudentTermBehavioralRating.student_enrollment_id.in_(enrollment_ids),
                    StudentTermBehavioralRating.deleted_at.is_(None),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }
    cards_map = {
        c.student_enrollment_id: c
        for c in (
            await db.execute(
                select(TermReportCard)
                .where(
                    TermReportCard.school_id == school_id,
                    TermReportCard.academic_term_id == term.id,
                    TermReportCard.student_enrollment_id.in_(enrollment_ids),
                    TermReportCard.deleted_at.is_(None),
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    }
    if any(c.publication_status == "PUBLISHED" for c in cards_map.values()):
        raise ConflictException(
            "Comments cannot be edited because results for this class arm are already published."
        )

    updated_count = 0
    for idx, row in enumerate(rows):
        changed = False
        rating = existing_ratings.get(row.student_enrollment_id)
        card = cards_map.get(row.student_enrollment_id)

        new_tc = row.teacher_comment
        new_pc = row.principal_comment

        if req.target in ("teacher", "both"):
            if req.mode == "overwrite" or not (row.teacher_comment and row.teacher_comment.strip()):
                new_tc = pick_tutor_comment_for_band(row.avg_percentage, idx)
                changed = True

        if req.target in ("principal", "both"):
            if req.mode == "overwrite" or not (row.principal_comment and row.principal_comment.strip()):
                level = level_by_cg.get(row.class_group_id)
                new_pc = pick_principal_comment_for_band(
                    row.avg_percentage,
                    term_order=term.term_order,
                    level_code=level.code if level else None,
                )
                changed = True

        if not changed:
            continue

        updated_count += 1
        if not rating:
            rating = StudentTermBehavioralRating(
                school_id=school_id,
                academic_term_id=term.id,
                student_enrollment_id=row.student_enrollment_id,
            )
            db.add(rating)
            existing_ratings[row.student_enrollment_id] = rating

        rating.teacher_comment = new_tc
        rating.principal_comment = new_pc
        rating.updated_by_id = current_user.id

        if card and card.publication_status != "PUBLISHED":
            card.teacher_comment = new_tc
            card.principal_comment = new_pc

    record_audit_log(
        db,
        audit,
        action="BEHAVIORAL_AUTO_COMMENTS_APPLIED",
        resource_type="StudentTermBehavioralRating",
        resource_id=req.class_group_id or term.id,
        diff_payload={
            "academic_term_id": str(term.id),
            "target": req.target,
            "mode": req.mode,
            "updated_count": updated_count,
        },
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(
            "A concurrent update occurred while auto-filling comments. Please retry."
        ) from exc

    refreshed_rows, _ = await _build_student_rows(db, school_id, arm_pairs, term)
    return AutoFillCommentsResponse(
        updated_count=updated_count,
        message=f"Auto-filled remarks for {updated_count} student(s).",
        students=refreshed_rows,
    )
