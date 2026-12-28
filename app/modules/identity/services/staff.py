"""Staff invitations, batch provisioning, directory, profiles, and lifecycle."""

import asyncio
import hashlib
import logging
import secrets
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.redis import get_redis
from app.core.security import (
    decode_token,
    hash_password,
)
from app.core.storage import storage_service
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    ClassGroup,
    Department,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.models import generate_uuid7
from app.modules.common.schemas import PageMeta
from app.modules.identity.bulk_import import ParsedStaffRow, StaffBulkImportRow
from app.modules.identity.models import (
    School,
    StaffProfile,
    User,
)
from app.modules.identity.schemas import (
    AcceptInvitationRequest,
    StaffInviteRequest,
    StaffInviteResponse,
    StaffVerifyInviteResponse,
    TokenResponse,
)
from app.modules.identity.services.auth import create_tokens_for_user
from app.modules.identity.services.helpers import (
    StaffBulkProvisionResult,
    _assert_can_assign_role,
    _assert_can_manage_target_user,
    _build_staff_invitation,
    _commit_or_conflict,
    _get_actor_user,
    _scope_audit_to_school,
)
from app.modules.identity.services.rbac import (
    _validate_school_role_code,
    list_user_permission_grants,
)

logger = logging.getLogger(__name__)

async def invite_staff_member(
    db: AsyncSession,
    school_id: UUID,
    granter_id: UUID,
    req: StaffInviteRequest,
    actor_ip: str = "0.0.0.0",
) -> StaffInviteResponse:
    # Verify school exists
    school = await db.get(School, school_id)
    if not school:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The school associated with this request could not be found.",
        )

    # Check email uniqueness
    existing_user = await db.execute(select(User).where(User.email == req.email.lower().strip()))
    if existing_user.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A user with email address '{req.email}' is already registered.",
        )

    # Check staff_id_number uniqueness within school
    existing_staff_num = await db.execute(
        select(StaffProfile).where(
            and_(
                StaffProfile.school_id == school_id,
                StaffProfile.staff_id_number == req.staff_id_number.strip(),
            )
        )
    )
    if existing_staff_num.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A staff member with ID '{req.staff_id_number}' already exists in your school.",
        )

    # Create inactive user waiting for invitation acceptance with a cryptographically random unusable hash
    validated_role = await _validate_school_role_code(db, school_id, req.role)
    actor = await _get_actor_user(db, granter_id)
    _assert_can_assign_role(actor, validated_role)
    unusable_random_secret = secrets.token_urlsafe(64)
    temporary_hash = await asyncio.to_thread(hash_password, unusable_random_secret)
    user = User(
        school_id=school_id,
        email=req.email.lower().strip(),
        password_hash=temporary_hash,
        first_name=req.first_name.strip(),
        last_name=req.last_name.strip(),
        phone_number=req.phone_number.strip() if req.phone_number else None,
        role=validated_role,
        is_active=False,
    )
    db.add(user)
    await db.flush()

    staff_profile = StaffProfile(
        school_id=school_id,
        user_id=user.id,
        staff_id_number=req.staff_id_number.strip(),
        employment_status="INVITED",
        specialization=req.specialization.strip() if req.specialization else None,
    )
    db.add(staff_profile)
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=granter_id, actor_ip=actor_ip),
        action="STAFF_INVITED",
        resource_type="User",
        resource_id=user.id,
        diff_payload={"after": {"email": user.email, "role": user.role}},
    )
    await _commit_or_conflict(
        db,
        message=(
            "This staff invitation could not be sent because the email address or staff ID "
            "conflicts with an existing record."
        ),
        code="STAFF_INVITE_CONFLICT",
    )

    return _build_staff_invitation(user, school_id)


async def provision_staff_batch(
    db: AsyncSession,
    school_id: UUID,
    granter_id: UUID,
    rows: list[ParsedStaffRow],
    actor_ip: str = "0.0.0.0",
) -> StaffBulkProvisionResult:
    """Validates and provisions a staff roster atomically.

    All rows are checked before any account is created. If any row fails,
    no users or staff profiles are committed and the caller receives a
    row-by-row error report.
    """
    school = await db.get(School, school_id)
    if not school:
        return StaffBulkProvisionResult(
            school_name="",
            created=0,
            invitations=[],
            errors=[
                {
                    "row": 0,
                    "message": (
                        "The school associated with this import could not be found. "
                        "Please check that you are signed in to the right school."
                    ),
                }
            ],
        )

    from app.modules.identity.models import SchoolRole

    custom_role_codes = set(
        (
            await db.execute(
                select(SchoolRole.code).where(
                    SchoolRole.school_id == school_id,
                    SchoolRole.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    valid_roles = {"SCHOOL_ADMIN", "ACADEMIC_OFFICER", "BURSAR", "TEACHER"} | custom_role_codes

    errors: list[dict[str, Any]] = []
    seen_emails: dict[str, int] = {}
    seen_staff_ids: dict[str, int] = {}
    normalized_rows: list[tuple[int, StaffBulkImportRow, str, str]] = []

    for parsed in rows:
        row = parsed.data
        email = row.email.lower()
        staff_id = row.staff_id_number
        if row.role not in valid_roles:
            errors.append(
                {
                    "row": parsed.row_number,
                    "message": f"Role '{row.role}' does not exist in your school.",
                }
            )

        if email in seen_emails:
            errors.append(
                {
                    "row": parsed.row_number,
                    "message": (
                        f"The email address {email} appears more than once in this "
                        f"file. It was first used on row {seen_emails[email]}."
                    ),
                }
            )
        else:
            seen_emails[email] = parsed.row_number

        if staff_id in seen_staff_ids:
            errors.append(
                {
                    "row": parsed.row_number,
                    "message": (
                        f"The staff ID {staff_id} appears more than once in this "
                        f"file. It was first used on row {seen_staff_ids[staff_id]}."
                    ),
                }
            )
        else:
            seen_staff_ids[staff_id] = parsed.row_number

        normalized_rows.append((parsed.row_number, row, email, staff_id))

    existing_emails = set(
        (await db.execute(select(User.email).where(User.email.in_(seen_emails)))).scalars().all()
    )
    existing_staff_ids = set(
        (
            await db.execute(
                select(StaffProfile.staff_id_number).where(
                    and_(
                        StaffProfile.school_id == school_id,
                        StaffProfile.staff_id_number.in_(seen_staff_ids),
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    for row_number, _, email, staff_id in normalized_rows:
        if email in existing_emails:
            errors.append(
                {
                    "row": row_number,
                    "message": (
                        f"An account with the email address {email} already exists. "
                        "Please use a different email address."
                    ),
                }
            )
        if staff_id in existing_staff_ids:
            errors.append(
                {
                    "row": row_number,
                    "message": (
                        f"A staff member with ID {staff_id} already exists in your "
                        "school. Please check the staff ID and try again."
                    ),
                }
            )

    if errors:
        return StaffBulkProvisionResult(
            school_name=school.name,
            created=0,
            invitations=[],
            errors=errors,
        )

    # One random unusable hash is enough for the whole batch: every account
    # remains inactive until the invitee sets a real password.
    unusable_hash = await asyncio.to_thread(hash_password, secrets.token_urlsafe(64))
    created_users: list[tuple[int, User, StaffBulkImportRow]] = []

    try:
        for row_number, row, email, _ in normalized_rows:
            user = User(
                school_id=school_id,
                email=email,
                password_hash=unusable_hash,
                first_name=row.first_name,
                last_name=row.last_name,
                phone_number=row.phone_number,
                role=row.role,
                is_active=False,
            )
            db.add(user)
            created_users.append((row_number, user, row))

        await db.flush()

        for _, user, row in created_users:
            db.add(
                StaffProfile(
                    school_id=school_id,
                    user_id=user.id,
                    staff_id_number=row.staff_id_number,
                    employment_status="INVITED",
                    specialization=row.specialization,
                )
            )

        record_audit_log(
            db,
            AuditContext(school_id=school_id, actor_id=granter_id, actor_ip=actor_ip),
            action="STAFF_BATCH_PROVISIONED",
            resource_type="StaffBulkImport",
            resource_id=generate_uuid7(),
            diff_payload={"created": len(created_users)},
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return StaffBulkProvisionResult(
            school_name=school.name,
            created=0,
            invitations=[],
            errors=[
                {
                    "row": 0,
                    "message": (
                        "We couldn't save this staff list because one or more "
                        "details conflict with existing records. Please review the "
                        "file and try again."
                    ),
                }
            ],
        )

    invitations = [_build_staff_invitation(user, school_id) for _, user, _ in created_users]
    return StaffBulkProvisionResult(
        school_name=school.name,
        created=len(invitations),
        invitations=invitations,
        errors=[],
    )


async def verify_staff_invitation(
    db: AsyncSession, invitation_token: str
) -> StaffVerifyInviteResponse:
    try:
        payload = decode_token(invitation_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation link is invalid or has expired. Please ask your school administrator to send a new invitation.",
        ) from None

    if payload.get("type") != "invitation":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The provided token is not a valid staff invitation token.",
        )

    user_id_str = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid invitation token payload.",
        )

    user_id = UUID(user_id_str)
    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or user.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The invited staff account could not be found.",
        )

    if user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation has already been accepted. You can log in directly.",
        )

    school_name = user.school.name if user.school else "Your School"
    return StaffVerifyInviteResponse(
        email=user.email,
        first_name=user.first_name,
        last_name=user.last_name,
        school_name=school_name,
        role=user.role,
    )


async def accept_staff_invitation(
    db: AsyncSession, req: AcceptInvitationRequest, actor_ip: str = "0.0.0.0"
) -> tuple[User, TokenResponse]:
    try:
        payload = decode_token(req.invitation_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation link is invalid or has expired. Please ask your school administrator to send a new invitation.",
        ) from None

    if payload.get("type") != "invitation":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The provided token is not a valid staff invitation token.",
        )

    user_id = UUID(payload.get("sub"))
    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or user.deleted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The invited staff account could not be found.",
        )

    if user.is_active:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This invitation has already been used. Please sign in with your email and password.",
        )

    user.password_hash = await asyncio.to_thread(hash_password, req.password)
    user.is_active = True
    user.email_verified_at = user.email_verified_at or datetime.now(UTC)
    user.token_valid_after = datetime.now(UTC)
    if req.accept_terms:
        user.terms_accepted_at = datetime.now(UTC)
        user.terms_version = req.terms_version or settings.CURRENT_TERMS_VERSION
        user.privacy_version = req.privacy_version or settings.CURRENT_PRIVACY_VERSION
    if user.staff_profile:
        user.staff_profile.employment_status = "ACTIVE"

    await db.flush()
    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            AuditContext(school_id=user.school_id, actor_id=user.id, actor_ip=actor_ip),
            action="STAFF_INVITATION_ACCEPTED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={"after": {"is_active": True}},
        )
    await db.commit()
    await db.refresh(user)

    tokens = await create_tokens_for_user(user)
    return user, tokens



async def deactivate_user(
    db: AsyncSession,
    school_id: UUID,
    target_user_id: UUID,
    actor_id: UUID,
    actor_ip: str = "0.0.0.0",
) -> User:
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile))
        .where(and_(User.id == target_user_id, User.school_id == school_id))
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The specified user could not be found in your school.",
        )
    actor = await _get_actor_user(db, actor_id)
    _assert_can_manage_target_user(actor, user)
    if user.id == actor_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="You cannot deactivate your own account.",
        )

    user.is_active = False
    user.token_valid_after = datetime.now(UTC)
    if user.staff_profile:
        user.staff_profile.employment_status = "INACTIVE"

    from app.modules.academic_structure.models import ClassGroup
    from app.modules.subjects.models import TeacherAssignment

    active_assignments = await db.execute(
        select(TeacherAssignment).where(
            and_(
                TeacherAssignment.teacher_id == user.id,
                TeacherAssignment.school_id == school_id,
                TeacherAssignment.is_active.is_(True),
            )
        )
    )
    deactivated_assignment_ids = []
    for assignment in active_assignments.scalars().all():
        assignment.is_active = False
        assignment.end_date = date.today()
        deactivated_assignment_ids.append(str(assignment.id))

    form_master_groups = await db.execute(
        select(ClassGroup).where(
            and_(
                ClassGroup.school_id == school_id,
                ClassGroup.class_teacher_id == user.id,
                ClassGroup.deleted_at.is_(None),
            )
        )
    )
    cleared_class_group_ids = []
    for class_group in form_master_groups.scalars().all():
        class_group.class_teacher_id = None
        cleared_class_group_ids.append(str(class_group.id))

    await db.flush()
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=actor_id, actor_ip=actor_ip),
        action="USER_DEACTIVATED",
        resource_type="User",
        resource_id=user.id,
        diff_payload={
            "after": {"is_active": False},
            "deactivated_teacher_assignment_ids": deactivated_assignment_ids,
            "cleared_form_master_class_group_ids": cleared_class_group_ids,
        },
    )
    await db.commit()
    await db.refresh(user)
    return user


async def reactivate_user(
    db: AsyncSession,
    school_id: UUID,
    target_user_id: UUID,
    actor_id: UUID,
    actor_ip: str = "0.0.0.0",
) -> User:
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile))
        .where(
            and_(
                User.id == target_user_id,
                User.school_id == school_id,
                User.deleted_at.is_(None),
            )
        )
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The specified user could not be found in your school.",
        )
    actor = await _get_actor_user(db, actor_id)
    _assert_can_manage_target_user(actor, user)

    user.is_active = True
    if user.staff_profile:
        user.staff_profile.employment_status = "ACTIVE"

    await db.flush()
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=actor_id, actor_ip=actor_ip),
        action="USER_REACTIVATED",
        resource_type="User",
        resource_id=user.id,
        diff_payload={"after": {"is_active": True}},
    )
    await db.commit()
    await db.refresh(user)
    return user


async def admin_send_password_reset(
    db: AsyncSession,
    school_id: UUID,
    target_user_id: UUID,
    actor_id: UUID,
    actor_ip: str = "0.0.0.0",
) -> User:
    stmt = select(User).where(
        and_(
            User.id == target_user_id,
            User.school_id == school_id,
            User.deleted_at.is_(None),
        )
    )
    user = (await db.execute(stmt)).scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The specified user could not be found in your school.",
        )
    actor = await _get_actor_user(db, actor_id)
    _assert_can_manage_target_user(actor, user)

    if not user.is_active:
        raise ValidationException(
            "This account is currently inactive. Please reactivate the account before sending a password reset link."
        )

    from app.core.config import get_settings

    settings = get_settings()
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    ttl_seconds = settings.PASSWORD_RESET_TOKEN_EXPIRE_MINUTES * 60

    try:
        redis = get_redis()
        user_key = f"pwd_reset:user:{user.id}"
        old_token_hash = await redis.get(user_key)
        if old_token_hash:
            await redis.delete(f"pwd_reset:token:{old_token_hash}")

        token_key = f"pwd_reset:token:{token_hash}"
        await redis.set(token_key, str(user.id), ex=ttl_seconds)
        await redis.set(user_key, token_hash, ex=ttl_seconds)
    except Exception as exc:
        logger.exception("Failed to persist admin password reset token for user %s", user.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="We couldn't generate a password reset link right now. Please try again in a moment.",
        ) from exc

    from app.modules.identity.tasks import send_password_reset_email

    send_password_reset_email.delay(user.email, user.first_name, raw_token)
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=actor_id, actor_ip=actor_ip),
        action="ADMIN_PASSWORD_RESET_SENT",
        resource_type="User",
        resource_id=user.id,
        diff_payload={"after": {"email": user.email}},
    )
    await db.commit()
    return user



async def get_staff_profile_detail(
    db: AsyncSession,
    school_id: UUID,
    user_id: UUID,
) -> dict[str, Any]:
    from app.modules.academic_structure.models import AcademicTerm
    from app.modules.assessments.models import ScoreSheetStatus
    from app.modules.students.models import StudentEnrollment
    from app.modules.subjects.models import (
        ClassSubject,
        StudentSubjectRegistration,
        Subject,
        SubjectOffering,
        TeacherAssignment,
        TeacherSubjectQualification,
    )

    user = (
        await db.execute(
            select(User)
            .options(selectinload(User.staff_profile))
            .where(
                User.id == user_id,
                User.school_id == school_id,
                User.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if not user:
        raise ResourceNotFoundException("staff member", user_id)

    profile = user.staff_profile

    # 1. Qualified subjects
    qual_rows = (
        await db.execute(
            select(Subject.id, Subject.code, Subject.name)
            .join(
                TeacherSubjectQualification,
                TeacherSubjectQualification.subject_id == Subject.id,
            )
            .where(
                TeacherSubjectQualification.school_id == school_id,
                TeacherSubjectQualification.teacher_id == user_id,
                TeacherSubjectQualification.deleted_at.is_(None),
                Subject.deleted_at.is_(None),
            )
            .order_by(Subject.name)
        )
    ).all()
    qualified_subjects = [
        {"subject_id": r.id, "subject_code": r.code, "subject_name": r.name} for r in qual_rows
    ]

    # 2. Class teacher (form master) groups
    cg_rows = (
        await db.execute(
            select(
                ClassGroup.id,
                ClassGroup.display_name,
                AcademicSession.name.label("session_name"),
                AcademicLevel.name.label("level_name"),
                Department.name.label("dept_name"),
            )
            .join(AcademicSession, AcademicSession.id == ClassGroup.academic_session_id)
            .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
            .outerjoin(Department, Department.id == ClassGroup.department_id)
            .where(
                ClassGroup.school_id == school_id,
                ClassGroup.class_teacher_id == user_id,
                ClassGroup.deleted_at.is_(None),
            )
            .order_by(
                AcademicSession.start_date.desc(),
                AcademicLevel.level_order,
                ClassGroup.display_name,
            )
        )
    ).all()
    cg_ids = [r.id for r in cg_rows]
    cg_student_counts: dict[UUID, int] = {}
    if cg_ids:
        cnt_rows = (
            await db.execute(
                select(StudentEnrollment.class_group_id, func.count(StudentEnrollment.id))
                .where(
                    StudentEnrollment.school_id == school_id,
                    StudentEnrollment.class_group_id.in_(cg_ids),
                    StudentEnrollment.deleted_at.is_(None),
                )
                .group_by(StudentEnrollment.class_group_id)
            )
        ).all()
        cg_student_counts = {cid: int(cnt) for cid, cnt in cnt_rows}
    class_teacher_groups = [
        {
            "class_group_id": r.id,
            "display_name": r.display_name,
            "academic_session_name": r.session_name,
            "academic_level_name": r.level_name,
            "department_name": r.dept_name,
            "student_count": cg_student_counts.get(r.id, 0),
        }
        for r in cg_rows
    ]

    # 3. Active teaching assignments + current term score sheet status
    current_term_id = (
        await db.execute(
            select(AcademicTerm.id)
            .where(
                AcademicTerm.school_id == school_id,
                AcademicTerm.is_current.is_(True),
                AcademicTerm.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()

    ta_rows = (
        await db.execute(
            select(
                ClassSubject.id.label("cs_id"),
                ClassGroup.id.label("cg_id"),
                ClassGroup.display_name.label("cg_name"),
                AcademicSession.name.label("session_name"),
                AcademicLevel.name.label("level_name"),
                Subject.id.label("subject_id"),
                Subject.code.label("subject_code"),
                Subject.name.label("subject_name"),
            )
            .select_from(TeacherAssignment)
            .join(ClassSubject, ClassSubject.id == TeacherAssignment.class_subject_id)
            .join(ClassGroup, ClassGroup.id == ClassSubject.class_group_id)
            .join(AcademicSession, AcademicSession.id == ClassGroup.academic_session_id)
            .join(AcademicLevel, AcademicLevel.id == ClassGroup.academic_level_id)
            .join(SubjectOffering, SubjectOffering.id == ClassSubject.subject_offering_id)
            .join(Subject, Subject.id == SubjectOffering.subject_id)
            .where(
                TeacherAssignment.school_id == school_id,
                TeacherAssignment.teacher_id == user_id,
                TeacherAssignment.is_active.is_(True),
                TeacherAssignment.deleted_at.is_(None),
                ClassSubject.deleted_at.is_(None),
                ClassGroup.deleted_at.is_(None),
            )
            .order_by(
                AcademicSession.start_date.desc(),
                AcademicLevel.level_order,
                ClassGroup.display_name,
                Subject.name,
            )
        )
    ).all()

    cs_ids = [r.cs_id for r in ta_rows]
    cs_student_counts: dict[UUID, int] = {}
    cs_sheet_statuses: dict[UUID, str] = {}
    if cs_ids:
        reg_cnts = (
            await db.execute(
                select(
                    StudentSubjectRegistration.class_subject_id,
                    func.count(StudentSubjectRegistration.id),
                )
                .where(
                    StudentSubjectRegistration.school_id == school_id,
                    StudentSubjectRegistration.class_subject_id.in_(cs_ids),
                    StudentSubjectRegistration.is_active.is_(True),
                )
                .group_by(StudentSubjectRegistration.class_subject_id)
            )
        ).all()
        cs_student_counts = {cs_id: int(cnt) for cs_id, cnt in reg_cnts}

        if current_term_id is not None:
            ss_rows = (
                await db.execute(
                    select(ScoreSheetStatus.class_subject_id, ScoreSheetStatus.status).where(
                        ScoreSheetStatus.school_id == school_id,
                        ScoreSheetStatus.academic_term_id == current_term_id,
                        ScoreSheetStatus.class_subject_id.in_(cs_ids),
                    )
                )
            ).all()
            cs_sheet_statuses = {cs_id: st for cs_id, st in ss_rows}

    teaching_assignments = [
        {
            "class_subject_id": r.cs_id,
            "class_group_id": r.cg_id,
            "class_group_name": r.cg_name,
            "academic_session_name": r.session_name,
            "academic_level_name": r.level_name,
            "subject_id": r.subject_id,
            "subject_code": r.subject_code,
            "subject_name": r.subject_name,
            "student_count": cs_student_counts.get(r.cs_id, 0),
            "score_sheet_status": cs_sheet_statuses.get(r.cs_id, "DRAFT")
            if current_term_id
            else None,
        }
        for r in ta_rows
    ]

    # 4. Delegated permissions
    grants = await list_user_permission_grants(db, school_id, user_id)

    return {
        "id": user.id,
        "email": user.email,
        "first_name": user.first_name,
        "last_name": user.last_name,
        "phone_number": user.phone_number,
        "role": user.role,
        "is_active": user.is_active,
        "is_mfa_enabled": user.is_mfa_enabled,
        "employment_status": profile.employment_status
        if profile
        else ("ACTIVE" if user.is_active else "INACTIVE"),
        "staff_id_number": profile.staff_id_number if profile else None,
        "specialization": profile.specialization if profile else None,
        "level_categories": list(profile.level_categories or []) if profile else [],
        "signature_image_url": (
            storage_service.public_url(profile.signature_image_url)
            if profile and profile.signature_image_url
            else None
        ),
        "last_login_at": user.last_login_at,
        "created_at": user.created_at,
        "qualified_subjects": qualified_subjects,
        "class_teacher_groups": class_teacher_groups,
        "teaching_assignments": teaching_assignments,
        "permission_grants": grants,
    }


async def list_school_users(
    db: AsyncSession,
    school_id: UUID,
    *,
    q: str | None = None,
    role: str | None = None,
    employment_status: str | None = None,
    specialization: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> tuple[list[dict[str, Any]], PageMeta, dict[str, int]]:
    from sqlalchemy import case

    from app.modules.common.schemas import PageMeta
    from app.modules.identity.models import StaffProfile

    base_filter = (User.school_id == school_id, User.deleted_at.is_(None))
    summary_row = (
        await db.execute(
            select(
                func.count(User.id),
                func.coalesce(
                    func.sum(
                        case((and_(User.role == "TEACHER", User.is_active.is_(True)), 1), else_=0)
                    ),
                    0,
                ),
                func.coalesce(
                    func.sum(case((StaffProfile.employment_status == "INVITED", 1), else_=0)),
                    0,
                ),
                func.coalesce(
                    func.sum(
                        case(
                            (
                                or_(
                                    User.is_active.is_(False),
                                    StaffProfile.employment_status == "INACTIVE",
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
            .select_from(User)
            .outerjoin(StaffProfile, StaffProfile.user_id == User.id)
            .where(*base_filter)
        )
    ).one()
    summary = {
        "total": int(summary_row[0] or 0),
        "teachers": int(summary_row[1] or 0),
        "pending_invites": int(summary_row[2] or 0),
        "deactivated": int(summary_row[3] or 0),
    }

    stmt = (
        select(User, StaffProfile)
        .outerjoin(StaffProfile, StaffProfile.user_id == User.id)
        .where(*base_filter)
    )
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                User.first_name.ilike(pattern),
                User.last_name.ilike(pattern),
                User.email.ilike(pattern),
                StaffProfile.staff_id_number.ilike(pattern),
            )
        )
    if role:
        stmt = stmt.where(User.role == role.strip().upper())
    if employment_status:
        status_val = employment_status.strip().upper()
        if status_val == "INACTIVE":
            stmt = stmt.where(
                or_(User.is_active.is_(False), StaffProfile.employment_status == "INACTIVE")
            )
        elif status_val == "ACTIVE":
            stmt = stmt.where(
                User.is_active.is_(True),
                or_(StaffProfile.id.is_(None), StaffProfile.employment_status == "ACTIVE"),
            )
        else:
            stmt = stmt.where(StaffProfile.employment_status == status_val)
    if specialization:
        stmt = stmt.where(StaffProfile.specialization.ilike(f"%{specialization.strip()}%"))

    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = (await db.execute(count_stmt)).scalar_one()

    offset = (page - 1) * page_size
    rows = (
        await db.execute(stmt.order_by(User.created_at.desc()).offset(offset).limit(page_size))
    ).all()

    items = [
        {
            "id": u.id,
            "email": u.email,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "phone_number": u.phone_number,
            "role": u.role,
            "is_active": u.is_active,
            "employment_status": sp.employment_status
            if sp
            else ("ACTIVE" if u.is_active else "INACTIVE"),
            "staff_id_number": sp.staff_id_number if sp else None,
            "specialization": sp.specialization if sp else None,
            "level_categories": list(sp.level_categories or []) if sp else [],
            "last_login_at": u.last_login_at,
            "created_at": u.created_at,
        }
        for u, sp in rows
    ]
    meta = PageMeta.build(page=page, page_size=page_size, total=total)
    return items, meta, summary



async def update_my_profile(
    db: AsyncSession,
    user: User,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    phone_number: str | None = None,
    signature_upload: tuple[str, bytes] | None = None,
) -> User:
    db_user = (
        await db.execute(
            select(User)
            .options(selectinload(User.school), selectinload(User.staff_profile))
            .where(User.id == user.id)
        )
    ).scalar_one()
    if first_name is not None:
        db_user.first_name = first_name.strip()
    if last_name is not None:
        db_user.last_name = last_name.strip()
    if phone_number is not None:
        db_user.phone_number = phone_number.strip() or None
    if signature_upload is not None:
        if db_user.staff_profile is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Only staff accounts with a staff profile can upload a signature.",
            )
        school_slug = db_user.school.slug if db_user.school else "platform"
        content_type, content = signature_upload
        storage_path = await storage_service.save_school_branding_asset(
            school_slug=school_slug,
            asset_type=f"staff_signature_{db_user.id}",
            content_type=content_type,
            content=content,
        )
        db_user.staff_profile.signature_image_url = storage_path
    await db.commit()
    await db.refresh(db_user)
    return db_user


async def get_assigned_class_groups(
    db: AsyncSession, school_id: UUID, user_id: UUID
) -> list[ClassGroup]:
    active_session_id = (
        await db.execute(
            select(AcademicSession.id)
            .where(
                AcademicSession.school_id == school_id,
                AcademicSession.is_current.is_(True),
                AcademicSession.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if active_session_id is None:
        return []
    return list(
        (
            await db.execute(
                select(ClassGroup)
                .where(
                    ClassGroup.school_id == school_id,
                    ClassGroup.academic_session_id == active_session_id,
                    ClassGroup.class_teacher_id == user_id,
                    ClassGroup.deleted_at.is_(None),
                )
                .order_by(ClassGroup.display_name.asc())
            )
        )
        .scalars()
        .all()
    )



async def update_school_user(
    db: AsyncSession,
    school_id: UUID,
    target_user_id: UUID,
    *,
    first_name: str | None = None,
    last_name: str | None = None,
    phone_number: str | None = None,
    role: str | None = None,
    staff_id_number: str | None = None,
    specialization: str | None = None,
    level_categories: list[str] | None = None,
    signature_upload: tuple[str, bytes] | None = None,
    actor_id: UUID,
    actor_ip: str,
) -> dict[str, Any]:
    target = (
        await db.execute(
            select(User)
            .options(selectinload(User.staff_profile), selectinload(User.school))
            .where(
                User.id == target_user_id,
                User.school_id == school_id,
                User.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if target is None:
        raise ResourceNotFoundException("staff member", target_user_id)
    actor = await _get_actor_user(db, actor_id)
    _assert_can_manage_target_user(actor, target)

    if first_name is not None:
        target.first_name = first_name
    if last_name is not None:
        target.last_name = last_name
    if phone_number is not None:
        target.phone_number = phone_number.strip() or None
    if signature_upload is not None and target.staff_profile is not None:
        school_slug = target.school.slug if target.school else "platform"
        content_type, content = signature_upload
        storage_path = await storage_service.save_school_branding_asset(
            school_slug=school_slug,
            asset_type=f"staff_signature_{target.id}",
            content_type=content_type,
            content=content,
        )
        target.staff_profile.signature_image_url = storage_path
    if role is not None:
        validated_role = await _validate_school_role_code(db, school_id, role)
        _assert_can_assign_role(actor, validated_role)
        target.role = validated_role

    sp = target.staff_profile
    if sp is not None:
        if staff_id_number is not None:
            sp.staff_id_number = staff_id_number
        if specialization is not None:
            sp.specialization = specialization.strip() or None
        if level_categories is not None:
            sp.level_categories = list(dict.fromkeys(level_categories))

    await db.flush()
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=actor_id, actor_ip=actor_ip),
        action="STAFF_UPDATED",
        resource_type="User",
        resource_id=target.id,
        diff_payload={"role": target.role},
    )
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(
            message="That staff ID number is already assigned to another staff member in your school.",
            code="STAFF_ID_CONFLICT",
        ) from exc

    await db.refresh(target)
    if sp is not None:
        await db.refresh(sp)
    return {
        "id": target.id,
        "email": target.email,
        "first_name": target.first_name,
        "last_name": target.last_name,
        "phone_number": target.phone_number,
        "role": target.role,
        "is_active": target.is_active,
        "employment_status": sp.employment_status
        if sp
        else ("ACTIVE" if target.is_active else "INACTIVE"),
        "staff_id_number": sp.staff_id_number if sp else None,
        "specialization": sp.specialization if sp else None,
        "level_categories": list(sp.level_categories or []) if sp else [],
        "last_login_at": target.last_login_at,
        "created_at": target.created_at,
    }


