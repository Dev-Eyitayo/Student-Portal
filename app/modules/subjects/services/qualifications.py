"""Teacher subject qualification services."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    InsufficientPermissionException,
    ValidationException,
)
from app.core.permissions import get_permission_scope
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import StaffProfile, User
from app.modules.subjects.models import (
    Subject,
    TeacherSubjectQualification,
)
from app.modules.subjects.schemas import (
    QualifiedTeacherResponse,
    TeacherSubjectQualificationsResponse,
)
from app.modules.subjects.services.helpers import (
    _commit_or_conflict,
    _get_subject,
    _validate_teacher,
)

ASSIGNABLE_TEACHER_ROLES = {"TEACHER", "ACADEMIC_OFFICER", "SCHOOL_ADMIN"}
AUTO_REGISTER_TRADE_SUBJECT = "TRADE_ELECTIVE"
AUTO_REGISTER_FREE_ELECTIVE = "FREE_ELECTIVE"


async def get_teacher_subject_qualifications(
    db: AsyncSession,
    school_id: UUID,
    teacher_id: UUID,
) -> TeacherSubjectQualificationsResponse:
    teacher = await _validate_teacher(db, school_id, teacher_id)
    level_categories_row = (
        await db.execute(
            select(StaffProfile.level_categories).where(
                StaffProfile.school_id == school_id,
                StaffProfile.user_id == teacher.id,
            )
        )
    ).scalar_one_or_none()
    level_categories = list(level_categories_row or [])
    subjects = (
        (
            await db.execute(
                select(Subject)
                .join(
                    TeacherSubjectQualification,
                    TeacherSubjectQualification.subject_id == Subject.id,
                )
                .where(
                    TeacherSubjectQualification.school_id == school_id,
                    TeacherSubjectQualification.teacher_id == teacher.id,
                    TeacherSubjectQualification.deleted_at.is_(None),
                    Subject.deleted_at.is_(None),
                )
                .order_by(Subject.name.asc())
            )
        )
        .scalars()
        .all()
    )
    return TeacherSubjectQualificationsResponse(
        teacher_id=teacher.id,
        level_categories=level_categories,
        subjects=list(subjects),
    )


async def set_teacher_subject_qualifications(
    db: AsyncSession,
    school_id: UUID,
    teacher_id: UUID,
    subject_ids: list[UUID],
    audit: AuditContext,
    *,
    level_categories: list[str] | None = None,
) -> TeacherSubjectQualificationsResponse:
    teacher = await _validate_teacher(db, school_id, teacher_id)

    requested_ids = set(subject_ids)
    if requested_ids:
        valid_count = (
            await db.execute(
                select(func.count()).where(
                    Subject.id.in_(requested_ids),
                    Subject.school_id == school_id,
                    Subject.deleted_at.is_(None),
                )
            )
        ).scalar_one()
        if valid_count != len(requested_ids):
            raise ValidationException(
                "One or more selected subjects could not be found in your school's catalog."
            )

    existing = (
        (
            await db.execute(
                select(TeacherSubjectQualification).where(
                    TeacherSubjectQualification.school_id == school_id,
                    TeacherSubjectQualification.teacher_id == teacher.id,
                    TeacherSubjectQualification.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    existing_by_subject = {q.subject_id: q for q in existing}

    for subject_id, qualification in existing_by_subject.items():
        if subject_id not in requested_ids:
            qualification.deleted_at = datetime.now(UTC)

    newly_added = requested_ids - set(existing_by_subject.keys())
    for subject_id in newly_added:
        db.add(
            TeacherSubjectQualification(
                school_id=school_id,
                teacher_id=teacher.id,
                subject_id=subject_id,
            )
        )

    normalized_categories: list[str] | None = None
    if level_categories is not None:
        normalized_categories = list(dict.fromkeys(level_categories))
        sp = (
            await db.execute(
                select(StaffProfile).where(
                    StaffProfile.school_id == school_id,
                    StaffProfile.user_id == teacher.id,
                )
            )
        ).scalar_one_or_none()
        if sp is not None:
            sp.level_categories = normalized_categories
        else:
            db.add(
                StaffProfile(
                    school_id=school_id,
                    user_id=teacher.id,
                    staff_id_number=f"STAFF-{str(teacher.id)[:8].upper()}",
                    level_categories=normalized_categories,
                )
            )

    diff_after: dict[str, object] = {"subject_ids": [str(sid) for sid in sorted(requested_ids)]}
    if normalized_categories is not None:
        diff_after["level_categories"] = normalized_categories

    record_audit_log(
        db,
        audit,
        action="TEACHER_SUBJECT_QUALIFICATIONS_UPDATED",
        resource_type="TeacherSubjectQualification",
        resource_id=teacher.id,
        diff_payload={"after": diff_after},
    )
    await _commit_or_conflict(
        db,
        message="These subject qualifications could not be saved. Please try again.",
        code="TEACHER_SUBJECT_QUALIFICATION_CONFLICT",
    )
    return await get_teacher_subject_qualifications(db, school_id, teacher.id)


async def get_qualified_teachers_for_subject(
    db: AsyncSession,
    school_id: UUID,
    subject_id: UUID,
    current_user: User,
) -> list[QualifiedTeacherResponse]:
    scope = await get_permission_scope(db, current_user, "subjects:manage")
    if not scope.has_any_access:
        raise InsufficientPermissionException(permission_code="subjects:manage")
    await _get_subject(db, school_id, subject_id)

    rows = (
        await db.execute(
            select(User, StaffProfile.level_categories)
            .join(
                TeacherSubjectQualification,
                TeacherSubjectQualification.teacher_id == User.id,
            )
            .outerjoin(StaffProfile, StaffProfile.user_id == User.id)
            .where(
                TeacherSubjectQualification.school_id == school_id,
                TeacherSubjectQualification.subject_id == subject_id,
                TeacherSubjectQualification.deleted_at.is_(None),
                User.is_active.is_(True),
                User.deleted_at.is_(None),
            )
            .order_by(User.first_name.asc(), User.last_name.asc())
        )
    ).all()
    return [
        QualifiedTeacherResponse(
            teacher_id=u.id,
            first_name=u.first_name,
            last_name=u.last_name,
            email=u.email,
            level_categories=list(level_cats or []),
        )
        for u, level_cats in rows
    ]
