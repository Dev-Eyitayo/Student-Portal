import asyncio
import hashlib
import io
import json
import logging
import secrets
import zipfile
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.exceptions import (
    ConflictException,
    DomainException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.redis import get_redis
from app.core.security import (
    build_otpauth_uri,
    consume_refresh_token,
    create_access_token,
    create_mfa_pending_token,
    create_refresh_token,
    decode_token,
    decrypt_mfa_secret,
    encrypt_mfa_secret,
    generate_recovery_codes,
    generate_totp_secret,
    get_ip_subnet,
    hash_password,
    is_testing,
    is_token_revoked,
    revoke_access_token,
    verify_password,
    verify_totp_code,
)
from app.core.storage import storage_service
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    ClassArm,
    ClassGroup,
    Department,
)
from app.modules.academic_structure.templates import (
    COMBINED_STRUCTURE_TEMPLATE_ID,
    GENERAL_SECONDARY_STRUCTURE_TEMPLATE_ID,
    JUNIOR_SECONDARY_STRUCTURE_TEMPLATE_ID,
    PRIMARY_STRUCTURE_TEMPLATE_ID,
    SECONDARY_STRUCTURE_TEMPLATE_ID,
    SENIOR_SECONDARY_STRUCTURE_TEMPLATE_ID,
    get_structure_template_preview,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.common.models import generate_uuid7
from app.modules.common.schemas import PageMeta
from app.modules.identity.bulk_import import ParsedStaffRow, StaffBulkImportRow
from app.modules.identity.models import (
    Permission,
    School,
    SchoolConfiguration,
    StaffProfile,
    User,
    UserPermissionGrant,
)
from app.modules.identity.schemas import (
    AcceptInvitationRequest,
    BrandingAssetType,
    OnboardingTemplateResponse,
    PermissionGrantRequest,
    SchoolBrandingPaths,
    SchoolBrandingResponse,
    SchoolConfigurationResponse,
    SchoolConfigurationUpdateRequest,
    SchoolCreateRequest,
    SchoolProfileUpdateRequest,
    SchoolResponse,
    SchoolSector,
    SchoolSetupResponse,
    SchoolSetupUpdateRequest,
    SchoolType,
    StaffInviteRequest,
    StaffInviteResponse,
    StaffVerifyInviteResponse,
    TokenResponse,
)

logger = logging.getLogger(__name__)


async def _commit_or_conflict(
    db: AsyncSession,
    *,
    message: str,
    code: str = "CONFLICT",
) -> None:
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictException(message=message, code=code) from exc


async def _scope_audit_to_school(db: AsyncSession, school_id: UUID) -> None:
    """Sets the RLS tenant session variable for the rest of the current transaction.

    register_school_with_admin and accept_staff_invitation run on a plain
    get_db() session with no prior tenant context (there is no authenticated
    user yet), so the engine's "begin" hook applies an empty school_id. The
    transaction is already open by the time we know the school_id, so it must
    be set directly rather than through set_tenant_scope (which only takes
    effect on the next transaction begin).
    """
    await db.execute(
        text("SELECT set_config('app.current_school_id', :school_id, true)"),
        {"school_id": str(school_id)},
    )


SECONDARY_ASSESSMENT_WEIGHTS = {
    "TEST1": {"name": "Test 1", "max_score": 10, "weight_percentage": 10},
    "TEST2": {"name": "Test 2", "max_score": 10, "weight_percentage": 10},
    "ASSIGN": {
        "name": "Assignments/Attendance",
        "max_score": 10,
        "weight_percentage": 10,
    },
    "EXAM": {"name": "Terminal Examination", "max_score": 70, "weight_percentage": 70},
}

PRIMARY_ASSESSMENT_WEIGHTS = {
    "TEST1": {"name": "Test 1", "max_score": 10, "weight_percentage": 10},
    "TEST2": {"name": "Test 2", "max_score": 10, "weight_percentage": 10},
    "ASSIGN": {
        "name": "Assignments/Attendance",
        "max_score": 10,
        "weight_percentage": 10,
    },
    "EXAM": {"name": "Terminal Examination", "max_score": 70, "weight_percentage": 70},
}

PUBLIC_TESCOM_ASSESSMENT_WEIGHTS = {
    "ATTENDANCE": {"name": "Attendance", "max_score": 10, "weight_percentage": 5},
    "NOTEBOOK": {"name": "Notebook", "max_score": 10, "weight_percentage": 5},
    "OPEN_DAY": {"name": "Open Day", "max_score": 10, "weight_percentage": 5},
    "TEXTBOOK": {"name": "Textbook", "max_score": 10, "weight_percentage": 5},
    "SB_TEST": {"name": "SB Test", "max_score": 10, "weight_percentage": 5},
    "TB_ASSESS": {"name": "TB Assess", "max_score": 10, "weight_percentage": 5},
    "EXAM": {"name": "Terminal Examination", "max_score": 70, "weight_percentage": 70},
}

SECONDARY_GRADING_SCALE = [
    {"grade": "A1", "min_score": 75, "max_score": 100, "grade_point": 4, "remark": "Excellent"},
    {"grade": "B2", "min_score": 70, "max_score": 74.99, "grade_point": 3.5, "remark": "Very Good"},
    {"grade": "B3", "min_score": 65, "max_score": 69.99, "grade_point": 3, "remark": "Good"},
    {"grade": "C4", "min_score": 60, "max_score": 64.99, "grade_point": 2.5, "remark": "Credit"},
    {"grade": "C5", "min_score": 55, "max_score": 59.99, "grade_point": 2, "remark": "Credit"},
    {"grade": "C6", "min_score": 50, "max_score": 54.99, "grade_point": 1.5, "remark": "Credit"},
    {"grade": "D7", "min_score": 45, "max_score": 49.99, "grade_point": 1, "remark": "Pass"},
    {"grade": "E8", "min_score": 40, "max_score": 44.99, "grade_point": 0.5, "remark": "Pass"},
    {"grade": "F9", "min_score": 0, "max_score": 39.99, "grade_point": 0, "remark": "Fail"},
]

PRIMARY_GRADING_SCALE = [
    {"grade": "A", "min_score": 70, "max_score": 100, "grade_point": 0, "remark": "Excellent"},
    {"grade": "B", "min_score": 60, "max_score": 69.99, "grade_point": 0, "remark": "Very Good"},
    {"grade": "C", "min_score": 50, "max_score": 59.99, "grade_point": 0, "remark": "Good"},
    {"grade": "D", "min_score": 45, "max_score": 49.99, "grade_point": 0, "remark": "Pass"},
    {"grade": "E", "min_score": 40, "max_score": 44.99, "grade_point": 0, "remark": "Fair"},
    {"grade": "F", "min_score": 0, "max_score": 39.99, "grade_point": 0, "remark": "Fail"},
]

DEFAULT_AF_GRADING_SCALE = [
    {"grade": "A", "min_score": 70, "max_score": 100, "grade_point": 4, "remark": "Excellent"},
    {"grade": "B", "min_score": 60, "max_score": 69.99, "grade_point": 3, "remark": "Very Good"},
    {"grade": "C", "min_score": 50, "max_score": 59.99, "grade_point": 2, "remark": "Good"},
    {"grade": "D", "min_score": 45, "max_score": 49.99, "grade_point": 1, "remark": "Fair"},
    {"grade": "E", "min_score": 40, "max_score": 44.99, "grade_point": 0, "remark": "Pass"},
    {"grade": "F", "min_score": 0, "max_score": 39.99, "grade_point": 0, "remark": "Fail"},
]

DEFAULT_TERM_DEFINITIONS = [
    {"number": 1, "name": "First Term"},
    {"number": 2, "name": "Second Term"},
    {"number": 3, "name": "Third Term"},
]

DEFAULT_ANNUAL_RESULTS_CONFIG = {
    "version": 1,
    "term_weights": {"first_term": 1, "second_term": 1, "third_term": 1},
    "promotion_thresholds": {
        "promoted_min_percentage": "50.00",
        "trial_min_percentage": "40.00",
    },
}

SECONDARY_REPORT_CARD_TEMPLATE_ID = "default_v1"
PRIMARY_REPORT_CARD_TEMPLATE_ID = "default_primary_v1"

SCHOOL_DEFAULTS: dict[SchoolType, dict[str, Any]] = {
    SchoolType.SECONDARY: {
        "grading_scale_schema": {
            "grades": DEFAULT_AF_GRADING_SCALE,
            "by_category": {
                "JUNIOR_SECONDARY": {"grades": DEFAULT_AF_GRADING_SCALE},
                "SENIOR_SECONDARY": {"grades": DEFAULT_AF_GRADING_SCALE},
            },
        },
        "assessment_weight_schema": SECONDARY_ASSESSMENT_WEIGHTS,
        "academic_term_definitions": {"terms": DEFAULT_TERM_DEFINITIONS},
        "annual_results_schema": DEFAULT_ANNUAL_RESULTS_CONFIG,
        "timezone": "Africa/Lagos",
        "currency": "NGN",
        "report_card_template_id": SECONDARY_REPORT_CARD_TEMPLATE_ID,
        "structure_template_id": SECONDARY_STRUCTURE_TEMPLATE_ID,
    },
    SchoolType.PRIMARY: {
        "grading_scale_schema": {
            "grades": PRIMARY_GRADING_SCALE,
            "by_category": {
                "PRIMARY": {"grades": PRIMARY_GRADING_SCALE},
            },
        },
        "assessment_weight_schema": PRIMARY_ASSESSMENT_WEIGHTS,
        "academic_term_definitions": {"terms": DEFAULT_TERM_DEFINITIONS},
        "annual_results_schema": DEFAULT_ANNUAL_RESULTS_CONFIG,
        "timezone": "Africa/Lagos",
        "currency": "NGN",
        "report_card_template_id": PRIMARY_REPORT_CARD_TEMPLATE_ID,
        "structure_template_id": PRIMARY_STRUCTURE_TEMPLATE_ID,
    },
    SchoolType.COMBINED: {
        "grading_scale_schema": {
            "grades": DEFAULT_AF_GRADING_SCALE,
            "by_category": {
                "PRIMARY": {"grades": DEFAULT_AF_GRADING_SCALE},
                "JUNIOR_SECONDARY": {"grades": DEFAULT_AF_GRADING_SCALE},
                "SENIOR_SECONDARY": {"grades": DEFAULT_AF_GRADING_SCALE},
            },
        },
        "assessment_weight_schema": SECONDARY_ASSESSMENT_WEIGHTS,
        "academic_term_definitions": {"terms": DEFAULT_TERM_DEFINITIONS},
        "annual_results_schema": DEFAULT_ANNUAL_RESULTS_CONFIG,
        "timezone": "Africa/Lagos",
        "currency": "NGN",
        "report_card_template_id": SECONDARY_REPORT_CARD_TEMPLATE_ID,
        "structure_template_id": COMBINED_STRUCTURE_TEMPLATE_ID,
    },
}


def get_school_defaults(
    school_type: SchoolType | str,
    school_sector: SchoolSector | str = SchoolSector.PRIVATE,
) -> dict[str, Any]:
    normalized = SchoolType(school_type)
    normalized_sector = SchoolSector(school_sector)
    defaults = deepcopy(SCHOOL_DEFAULTS[normalized])
    if normalized_sector == SchoolSector.PUBLIC:
        defaults["assessment_weight_schema"] = deepcopy(PUBLIC_TESCOM_ASSESSMENT_WEIGHTS)
    return defaults


@dataclass
class StaffBulkProvisionResult:
    school_name: str
    created: int
    invitations: list[StaffInviteResponse]
    errors: list[dict[str, Any]]


def _build_staff_invitation(user: User, school_id: UUID) -> StaffInviteResponse:
    expires_at = datetime.now(UTC) + timedelta(hours=72)
    invitation_token = create_access_token(
        subject=str(user.id),
        school_id=school_id,
        role=user.role,
        expires_delta=timedelta(hours=72),
        extra_claims={
            "type": "invitation",
            "email": user.email,
            "school_id": str(school_id),
        },
    )
    return StaffInviteResponse(
        email=user.email,
        role=user.role,
        invitation_token=invitation_token,
        expires_at=expires_at,
        message="Staff invitation generated successfully. Share this invitation link with the teacher.",
    )


async def _enforce_login_rate_limit(client_ip: str | None, email: str) -> None:
    try:
        redis = get_redis()
    except Exception:
        return

    email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
    try:
        fail_count = await redis.get(f"rl:login:fail:{email_hash}")
        if fail_count is not None and int(fail_count) >= 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed sign-in attempts for this account. Please wait 15 minutes or reset your password.",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    if client_ip and not (is_testing and client_ip in {"127.0.0.1", "::1", "0.0.0.0"}):
        try:
            ip_count = await redis.incr(f"rl:login:ip:{client_ip}")
            if ip_count == 1:
                await redis.expire(f"rl:login:ip:{client_ip}", 900)
            if ip_count > 20:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many sign-in attempts from this network. Please wait a few minutes before trying again.",
                )
        except HTTPException:
            raise
        except Exception:
            pass

        subnet = get_ip_subnet(client_ip)
        if subnet:
            try:
                sub_count = await redis.incr(f"rl:login:sub:{subnet}")
                if sub_count == 1:
                    await redis.expire(f"rl:login:sub:{subnet}", 900)
                if sub_count > 60:
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail="Too many sign-in attempts from this network range. Please wait a few minutes before trying again.",
                    )
            except HTTPException:
                raise
            except Exception:
                pass


async def _record_login_failure(email: str) -> None:
    try:
        redis = get_redis()
        email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
        key = f"rl:login:fail:{email_hash}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 900)
    except Exception:
        pass


async def _clear_login_failures(email: str) -> None:
    try:
        redis = get_redis()
        email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
        await redis.delete(f"rl:login:fail:{email_hash}")
    except Exception:
        pass


async def _enforce_school_register_rate_limit(client_ip: str | None) -> None:
    if not client_ip or (is_testing and client_ip in {"127.0.0.1", "::1", "0.0.0.0"}):
        return
    try:
        redis = get_redis()
    except Exception:
        return

    try:
        ip_count = await redis.incr(f"rl:school_reg:ip:{client_ip}")
        if ip_count == 1:
            await redis.expire(f"rl:school_reg:ip:{client_ip}", 3600)
        if ip_count > 10:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many school registration attempts from this network. Please try again later.",
            )
    except HTTPException:
        raise
    except Exception:
        pass

    subnet = get_ip_subnet(client_ip)
    if subnet:
        try:
            sub_count = await redis.incr(f"rl:school_reg:sub:{subnet}")
            if sub_count == 1:
                await redis.expire(f"rl:school_reg:sub:{subnet}", 3600)
            if sub_count > 30:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many school registration attempts from this network range. Please try again later.",
                )
        except HTTPException:
            raise
        except Exception:
            pass


async def authenticate_user(
    db: AsyncSession, email: str, password: str, *, client_ip: str | None = None
) -> User:
    await _enforce_login_rate_limit(client_ip, email)
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile), selectinload(User.school))
        .where(User.email == email.lower().strip())
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or not await asyncio.to_thread(verify_password, password, user.password_hash):
        await _record_login_failure(email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="The email or password you entered is incorrect. Please check your details and try again.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your account is currently inactive. Please reach out to your school administrator for assistance.",
        )

    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school's account is currently suspended. Please contact your platform administrator.",
        )

    if settings.REQUIRE_EMAIL_VERIFICATION_ON_LOGIN and user.email_verified_at is None:
        raise DomainException(
            code="EMAIL_NOT_VERIFIED",
            message=(
                "Please verify your email address using the link we sent to your inbox "
                "before signing in."
            ),
            status_code=status.HTTP_403_FORBIDDEN,
        )

    await _clear_login_failures(email)
    user.last_login_at = datetime.now(UTC)
    await db.commit()
    return user


async def create_tokens_for_user(user: User, remember_me: bool = False) -> TokenResponse:
    extra_claims = {
        "school_id": str(user.school_id) if user.school_id else None,
        "role": user.role,
        "email": user.email,
    }
    access_token = create_access_token(
        subject=str(user.id),
        school_id=user.school_id,
        role=user.role,
        extra_claims=extra_claims,
    )
    refresh_delta = (
        timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS) if remember_me else timedelta(hours=12)
    )
    refresh_token = create_refresh_token(
        subject=str(user.id),
        school_id=user.school_id,
        expires_delta=refresh_delta,
        extra_claims={"rem": remember_me},
    )
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type="bearer",
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


async def refresh_user_tokens(db: AsyncSession, refresh_token: str) -> tuple[TokenResponse, bool]:
    try:
        payload = decode_token(refresh_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has expired. Please sign in again.",
        ) from None

    if payload.get("type") != "refresh":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token provided. Please sign in again.",
        )

    # Atomically consume the refresh token jti before minting new tokens.
    # Distinguish explicit logout ('revoked') from replay of an already-rotated
    # refresh token ('rotated'), which triggers global session invalidation.
    jti = payload.get("jti")
    if jti:
        exp_ts = payload.get("exp")
        remaining = (
            max(int(exp_ts - datetime.now(UTC).timestamp()), 60)
            if exp_ts
            else (settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400)
        )
        consume_state = await consume_refresh_token(jti, expires_in_seconds=remaining)
        if consume_state == "revoked":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="This session has been signed out. Please sign in again to continue.",
            )
        if consume_state == "rotated":
            reused_sub = payload.get("sub")
            if reused_sub:
                try:
                    reused_user = (
                        await db.execute(select(User).where(User.id == UUID(reused_sub)))
                    ).scalar_one_or_none()
                    if reused_user is not None:
                        reused_user.token_valid_after = datetime.now(UTC).replace(
                            microsecond=0
                        ) + timedelta(seconds=1)
                        await db.commit()
                except Exception:
                    await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session was invalidated for security because a rotated token was reused. Please sign in again.",
            )

    user_id_str = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid session data. Please sign in again.",
        )

    user_id = UUID(user_id_str)
    stmt = (
        select(User)
        .options(selectinload(User.staff_profile), selectinload(User.school))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or user.deleted_at is not None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This user account is no longer active. Please contact your school administrator.",
        )

    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school's account is currently suspended. Please contact your platform administrator.",
        )

    # Check token_valid_after. JWT `iat` has whole-second precision, so the
    # database timestamp must be truncated to the same precision before
    # comparing; otherwise a token issued in the same second as an account
    # change is incorrectly rejected.
    token_iat = datetime.fromtimestamp(payload.get("iat", 0), tz=UTC)
    if user.token_valid_after.replace(microsecond=0) > token_iat:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your session has been invalidated because your security settings changed. Please sign in again.",
        )

    remember_me = bool(payload.get("rem", False))
    tokens = await create_tokens_for_user(user, remember_me=remember_me)
    return tokens, remember_me


async def register_school_with_admin(
    db: AsyncSession, req: SchoolCreateRequest, actor_ip: str = "0.0.0.0"
) -> tuple[School, User]:
    await _enforce_school_register_rate_limit(actor_ip)
    # Check uniqueness of slug and official code
    slug_check = await db.execute(select(School).where(School.slug == req.slug.lower().strip()))
    if slug_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"The school web address slug '{req.slug}' is already taken. Please choose another one.",
        )

    code_check = await db.execute(
        select(School).where(School.official_code == req.official_code.upper().strip())
    )
    if code_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A school with official code '{req.official_code}' already exists.",
        )

    email_check = await db.execute(
        select(User).where(User.email == req.admin_email.lower().strip())
    )
    if email_check.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"An account with email '{req.admin_email}' is already registered in the system.",
        )

    school_type = SchoolType(req.school_type)
    school_sector = SchoolSector(req.school_sector)
    defaults = get_school_defaults(school_type, school_sector)

    # Create School
    school = School(
        slug=req.slug.lower().strip(),
        name=req.name.strip(),
        official_code=req.official_code.upper().strip(),
        country_code=req.country_code.upper().strip(),
        state=req.state.strip(),
        city=req.city.strip(),
        lga=req.lga.strip() if req.lga else None,
        education_zone=req.education_zone.strip() if req.education_zone else None,
        governing_board=req.governing_board.strip() if req.governing_board else None,
        address=req.address.strip(),
        school_type=school_type.value,
        school_sector=school_sector.value,
        is_active=True,
    )
    db.add(school)
    await db.flush()

    # Create default configuration
    config = SchoolConfiguration(
        school_id=school.id,
        grading_scale_schema=defaults["grading_scale_schema"],
        assessment_weight_schema=defaults["assessment_weight_schema"],
        academic_term_definitions=defaults["academic_term_definitions"],
        annual_results_schema=defaults["annual_results_schema"],
        timezone=defaults["timezone"],
        currency=defaults["currency"],
        report_card_template_id=defaults["report_card_template_id"],
    )
    db.add(config)

    # Create Initial Admin User
    admin_user = User(
        school_id=school.id,
        email=req.admin_email.lower().strip(),
        password_hash=await asyncio.to_thread(hash_password, req.admin_password),
        first_name=req.admin_first_name.strip(),
        last_name=req.admin_last_name.strip(),
        role="SCHOOL_ADMIN",
        is_active=True,
        terms_accepted_at=datetime.now(UTC) if req.accept_terms else None,
        terms_version=(req.terms_version or settings.CURRENT_TERMS_VERSION)
        if req.accept_terms
        else None,
        privacy_version=(req.privacy_version or settings.CURRENT_PRIVACY_VERSION)
        if req.accept_terms
        else None,
    )
    db.add(admin_user)
    await db.flush()
    await _scope_audit_to_school(db, school.id)
    record_audit_log(
        db,
        AuditContext(school_id=school.id, actor_id=admin_user.id, actor_ip=actor_ip),
        action="SCHOOL_REGISTERED",
        resource_type="School",
        resource_id=school.id,
        diff_payload={
            "after": {
                "name": school.name,
                "official_code": school.official_code,
                "school_type": school.school_type,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message=(
            "This school could not be registered because one of the details provided "
            "conflicts with an existing school or account."
        ),
        code="SCHOOL_REGISTRATION_CONFLICT",
    )
    await db.refresh(school)
    await db.refresh(admin_user)

    await issue_email_verification(admin_user, school.name)

    return school, admin_user


async def get_school_configuration(db: AsyncSession, school_id: UUID) -> SchoolConfiguration:
    stmt = select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    config = (await db.execute(stmt)).scalar_one_or_none()
    if not config:
        raise ResourceNotFoundException("school configuration", school_id)
    return config


CONFIGURATION_FIELDS = (
    "grading_scale_schema",
    "assessment_weight_schema",
    "academic_term_definitions",
    "annual_results_schema",
    "timezone",
    "currency",
    "report_card_template_id",
    "show_department_position_on_report_card",
    "show_level_position_on_report_card",
    "show_subject_position_on_report_card",
    "setup_wizard_completed",
    "setup_wizard_dismissed",
)


def _configuration_snapshot(config: SchoolConfiguration) -> dict[str, Any]:
    return {field: getattr(config, field) for field in CONFIGURATION_FIELDS}


def _apply_configuration_updates(
    config: SchoolConfiguration, req: SchoolConfigurationUpdateRequest
) -> None:
    changes = req.model_dump(mode="json", exclude_unset=True)
    assessment_weights = changes.get("assessment_weight_schema")
    if isinstance(assessment_weights, dict) and "components" in assessment_weights:
        changes["assessment_weight_schema"] = assessment_weights["components"]
    for field in CONFIGURATION_FIELDS:
        if field in changes and changes[field] is not None:
            setattr(config, field, changes[field])


async def update_school_configuration(
    db: AsyncSession,
    school_id: UUID,
    req: SchoolConfigurationUpdateRequest,
    current_user: User,
    audit: AuditContext,
) -> SchoolConfiguration:
    config = await get_school_configuration(db, school_id)
    before = _configuration_snapshot(config)
    _apply_configuration_updates(config, req)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCHOOL_CONFIGURATION_UPDATED",
        resource_type="SchoolConfiguration",
        resource_id=config.id,
        diff_payload={"before": before, "after": _configuration_snapshot(config)},
    )
    await _commit_or_conflict(
        db,
        message=(
            "These school settings could not be saved. Please check the values and try again."
        ),
        code="SCHOOL_CONFIGURATION_CONFLICT",
    )
    await db.refresh(config)
    return config


def get_onboarding_templates() -> list[OnboardingTemplateResponse]:
    templates: list[OnboardingTemplateResponse] = []
    catalog = [
        (
            "olivet_nigeria_default",
            "Nigeria Secondary (JSS 1 - SS 3)",
            (
                "Six secondary levels (JSS 1-SS 3), Science/Arts/Commercial for senior secondary, "
                "incremental arms (A, B, C...), NERDC subjects, and 10/10/10/70 assessments."
            ),
            SchoolType.SECONDARY,
            GENERAL_SECONDARY_STRUCTURE_TEMPLATE_ID,
        ),
        (
            "nigeria_junior_secondary_default",
            "Nigeria Junior Secondary (JSS 1 - JSS 3)",
            (
                "Three junior secondary levels (JSS 1-3) with no departments, incremental arms "
                "(A, B, C...), NERDC junior subjects, and 10/10/10/70 assessments."
            ),
            SchoolType.SECONDARY,
            JUNIOR_SECONDARY_STRUCTURE_TEMPLATE_ID,
        ),
        (
            "nigeria_senior_secondary_default",
            "Nigeria Senior Secondary (SS 1 - SS 3)",
            (
                "Three senior secondary levels (SS 1-3) with Science, Arts, and Commercial "
                "departments, incremental arms (A, B, C...), NERDC core/department/trade subjects, "
                "and WAEC A1-F9 grading."
            ),
            SchoolType.SECONDARY,
            SENIOR_SECONDARY_STRUCTURE_TEMPLATE_ID,
        ),
        (
            "nigeria_primary_default",
            "Nigeria Primary (Basic 1 - 6)",
            (
                "Basic 1-6 with incremental arms (A, B, C...), NERDC primary subjects, "
                "an A-F grading scale, and the 10/10/10/70 assessment pattern."
            ),
            SchoolType.PRIMARY,
            PRIMARY_STRUCTURE_TEMPLATE_ID,
        ),
        (
            "nigeria_combined_default",
            "Nigeria Combined (Primary + Secondary)",
            (
                "Basic 1-6, JSS 1-3, and SS 1-3 (with Science, Arts, Commercial for senior secondary) "
                "in a single school."
            ),
            SchoolType.COMBINED,
            COMBINED_STRUCTURE_TEMPLATE_ID,
        ),
    ]

    for template_id, name, description, school_type, structure_template_id in catalog:
        structure_template = get_structure_template_preview(structure_template_id)
        if structure_template is None:
            continue
        defaults = get_school_defaults(school_type)
        templates.append(
            OnboardingTemplateResponse(
                id=template_id,
                name=name,
                description=description,
                school_type=school_type,
                configuration_defaults=defaults,
                structure_template=structure_template,
                custom_domain={},
            )
        )
    return templates


async def _get_school_for_setup(db: AsyncSession, school_id: UUID) -> School:
    school = (await db.execute(select(School).where(School.id == school_id))).scalar_one_or_none()
    if school is None:
        raise ResourceNotFoundException("school", school_id)
    return school


async def _structure_setup_status(db: AsyncSession, school_id: UUID) -> dict[str, Any]:
    async def count(model: Any) -> int:
        return int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(model)
                    .where(model.school_id == school_id, model.deleted_at.is_(None))
                )
            ).scalar_one()
        )

    return {
        "academic_sessions": await count(AcademicSession),
        "academic_levels": await count(AcademicLevel),
        "departments": await count(Department),
        "class_arms": await count(ClassArm),
        "class_groups": await count(ClassGroup),
        "template_apply_available": True,
    }


def _branding_response(school: School) -> SchoolBrandingResponse:
    return SchoolBrandingResponse(
        logo_storage_path=school.logo_storage_path,
        logo_url=storage_service.public_url(school.logo_storage_path),
        stamp_storage_path=school.stamp_image_url,
        stamp_url=storage_service.public_url(school.stamp_image_url),
        principal_signature_storage_path=school.principal_signature_url,
        principal_signature_url=storage_service.public_url(school.principal_signature_url),
    )


async def get_school_setup(db: AsyncSession, school_id: UUID) -> SchoolSetupResponse:
    school = await _get_school_for_setup(db, school_id)
    config = await get_school_configuration(db, school_id)
    return SchoolSetupResponse(
        school=SchoolResponse.model_validate(school),
        configuration=SchoolConfigurationResponse.model_validate(config),
        branding=_branding_response(school),
        structure_setup=await _structure_setup_status(db, school_id),
        custom_domain={},
    )


async def _ensure_profile_field_available(
    db: AsyncSession,
    school_id: UUID,
    field: Any,
    value: str,
    friendly_name: str,
) -> None:
    existing = (
        await db.execute(select(School.id).where(field == value, School.id != school_id))
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictException(
            f"That {friendly_name} is already in use by another school. Please choose a different one."
        )


async def update_school_setup(
    db: AsyncSession,
    school_id: UUID,
    req: SchoolSetupUpdateRequest,
    audit: AuditContext,
    *,
    branding_uploads: dict[BrandingAssetType, tuple[str, bytes]] | None = None,
) -> SchoolSetupResponse:
    school = await _get_school_for_setup(db, school_id)
    config = await get_school_configuration(db, school_id)
    before: dict[str, Any] = {
        "school": {
            field: getattr(school, field)
            for field in (
                "name",
                "slug",
                "official_code",
                "state",
                "city",
                "lga",
                "education_zone",
                "governing_board",
                "address",
                "country_code",
                "school_type",
                "school_sector",
                "logo_storage_path",
                "stamp_image_url",
                "principal_signature_url",
            )
        },
        "configuration": _configuration_snapshot(config),
    }

    school_type_changed = False
    school_sector_changed = False
    if req.profile is not None:
        profile: SchoolProfileUpdateRequest = req.profile
        if profile.school_type is not None:
            new_school_type = SchoolType(profile.school_type)
            if school.school_type != new_school_type.value:
                school.school_type = new_school_type.value
                school_type_changed = True
        if profile.school_sector is not None:
            new_school_sector = SchoolSector(profile.school_sector)
            if school.school_sector != new_school_sector.value:
                school.school_sector = new_school_sector.value
                school_sector_changed = True
        if profile.slug is not None:
            normalized_slug = profile.slug.lower().strip()
            await _ensure_profile_field_available(
                db, school_id, School.slug, normalized_slug, "school web address"
            )
            school.slug = normalized_slug
        if profile.official_code is not None:
            normalized_code = profile.official_code.upper().strip()
            await _ensure_profile_field_available(
                db, school_id, School.official_code, normalized_code, "official school code"
            )
            school.official_code = normalized_code
        for field in (
            "name",
            "state",
            "city",
            "address",
            "country_code",
        ):
            value = getattr(profile, field)
            if value is not None:
                setattr(
                    school,
                    field,
                    value.strip().upper() if field == "country_code" else value.strip(),
                )
        for nullable_field in ("lga", "education_zone", "governing_board"):
            if nullable_field in profile.model_fields_set:
                raw_val = getattr(profile, nullable_field)
                cleaned = raw_val.strip() if isinstance(raw_val, str) else None
                setattr(school, nullable_field, cleaned or None)

    if req.branding is not None:
        branding: SchoolBrandingPaths = req.branding
        field_map = {
            "logo_storage_path": "logo_storage_path",
            "stamp_image_url": "stamp_image_url",
            "principal_signature_url": "principal_signature_url",
        }
        for field, value in branding.model_dump(exclude_unset=True).items():
            setattr(school, field_map[field], value)

    if branding_uploads:
        asset_field_map = {
            BrandingAssetType.LOGO: "logo_storage_path",
            BrandingAssetType.STAMP: "stamp_image_url",
            BrandingAssetType.PRINCIPAL_SIGNATURE: "principal_signature_url",
        }
        for asset_type, (content_type, content) in branding_uploads.items():
            storage_path = await storage_service.save_school_branding_asset(
                school_slug=school.slug,
                asset_type=asset_type.value,
                content_type=content_type,
                content=content,
            )
            setattr(school, asset_field_map[asset_type], storage_path)

    if req.configuration is not None:
        _apply_configuration_updates(config, req.configuration)
    elif school_type_changed:
        defaults = get_school_defaults(school.school_type, school.school_sector)
        config.grading_scale_schema = defaults["grading_scale_schema"]
        config.assessment_weight_schema = defaults["assessment_weight_schema"]
        config.academic_term_definitions = defaults["academic_term_definitions"]
        config.annual_results_schema = defaults["annual_results_schema"]
        config.report_card_template_id = defaults["report_card_template_id"]
    elif school_sector_changed:
        defaults = get_school_defaults(school.school_type, school.school_sector)
        config.assessment_weight_schema = defaults["assessment_weight_schema"]

    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCHOOL_SETUP_UPDATED",
        resource_type="School",
        resource_id=school.id,
        diff_payload={
            "before": before,
            "after": {
                "school": {field: getattr(school, field) for field in before["school"]},
                "configuration": _configuration_snapshot(config),
            },
        },
    )
    await _commit_or_conflict(
        db,
        message="Your onboarding setup could not be saved. Please check the values and try again.",
        code="SCHOOL_SETUP_CONFLICT",
    )
    return await get_school_setup(db, school_id)


async def save_school_branding_asset(
    db: AsyncSession,
    school_id: UUID,
    asset_type: BrandingAssetType,
    content_type: str,
    content: bytes,
    audit: AuditContext,
) -> str:
    school = await _get_school_for_setup(db, school_id)
    storage_path = await storage_service.save_school_branding_asset(
        school_slug=school.slug,
        asset_type=asset_type.value,
        content_type=content_type,
        content=content,
    )
    field_map = {
        BrandingAssetType.LOGO: "logo_storage_path",
        BrandingAssetType.STAMP: "stamp_image_url",
        BrandingAssetType.PRINCIPAL_SIGNATURE: "principal_signature_url",
    }
    field_name = field_map[asset_type]
    before = getattr(school, field_name)
    setattr(school, field_name, storage_path)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCHOOL_BRANDING_UPLOADED",
        resource_type="School",
        resource_id=school.id,
        diff_payload={"asset_type": asset_type.value, "before": before, "after": storage_path},
    )
    await _commit_or_conflict(
        db,
        message="The branding image could not be saved. Please try uploading it again.",
        code="SCHOOL_BRANDING_CONFLICT",
    )
    return storage_path


async def get_school_branding(db: AsyncSession, school_id: UUID) -> SchoolBrandingResponse:
    school = await _get_school_for_setup(db, school_id)
    return _branding_response(school)


async def _get_actor_user(db: AsyncSession, actor_id: UUID) -> User | None:
    return await db.get(User, actor_id)


def _assert_can_manage_target_user(actor: User | None, target: User) -> None:
    actor_role = actor.role if actor is not None else ""
    if target.role in ("SCHOOL_ADMIN", "SUPER_ADMIN") and actor_role not in (
        "SCHOOL_ADMIN",
        "SUPER_ADMIN",
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Only a School Administrator can modify, deactivate, or manage permissions "
                "for a School Administrator."
            ),
        )


def _assert_can_assign_role(actor: User | None, role_code: str) -> None:
    actor_role = actor.role if actor is not None else ""
    if role_code in ("SCHOOL_ADMIN", "SUPER_ADMIN") and actor_role not in (
        "SCHOOL_ADMIN",
        "SUPER_ADMIN",
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only a School Administrator can assign the School Administrator role.",
        )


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
    valid_roles = {"SCHOOL_ADMIN", "ACADEMIC_OFFICER", "TEACHER"} | custom_role_codes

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


async def grant_user_permission(
    db: AsyncSession,
    school_id: UUID,
    granter_id: UUID,
    target_user_id: UUID,
    req: PermissionGrantRequest,
    actor_ip: str = "0.0.0.0",
) -> UserPermissionGrant:
    # Verify target user belongs to school
    target_user = await db.get(User, target_user_id)
    if not target_user or target_user.school_id != school_id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The selected staff member was not found in your school.",
        )
    actor = await _get_actor_user(db, granter_id)
    _assert_can_manage_target_user(actor, target_user)

    # Find permission
    perm_res = await db.execute(
        select(Permission).where(Permission.code == req.permission_code.strip())
    )
    permission = perm_res.scalar_one_or_none()
    if not permission:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"The permission '{req.permission_code}' is not recognized in the system.",
        )

    # Check for existing grant with same scope
    existing_grant_res = await db.execute(
        select(UserPermissionGrant).where(
            and_(
                UserPermissionGrant.user_id == target_user_id,
                UserPermissionGrant.permission_id == permission.id,
                UserPermissionGrant.scope_type == req.scope_type.value,
                UserPermissionGrant.department_id == req.department_id,
                UserPermissionGrant.academic_level_id == req.academic_level_id,
                UserPermissionGrant.class_group_id == req.class_group_id,
                UserPermissionGrant.deleted_at.is_(None),
            )
        )
    )
    if existing_grant_res.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This user already has this specific scoped permission.",
        )

    grant = UserPermissionGrant(
        school_id=school_id,
        user_id=target_user_id,
        permission_id=permission.id,
        granted_by_id=granter_id,
        scope_type=req.scope_type.value,
        department_id=req.department_id,
        academic_level_id=req.academic_level_id,
        class_group_id=req.class_group_id,
    )
    db.add(grant)
    await db.flush()
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=granter_id, actor_ip=actor_ip),
        action="PERMISSION_GRANTED",
        resource_type="UserPermissionGrant",
        resource_id=grant.id,
        diff_payload={
            "after": {
                "user_id": target_user_id,
                "permission_code": permission.code,
                "scope_type": req.scope_type.value,
            }
        },
    )
    await _commit_or_conflict(
        db,
        message="This user already has this specific scoped permission.",
        code="PERMISSION_GRANT_CONFLICT",
    )
    await db.refresh(grant)
    return grant


async def revoke_user_permission(
    db: AsyncSession,
    school_id: UUID,
    target_user_id: UUID,
    grant_id: UUID,
    actor_id: UUID,
    actor_ip: str = "0.0.0.0",
) -> None:
    stmt = select(UserPermissionGrant).where(
        and_(
            UserPermissionGrant.id == grant_id,
            UserPermissionGrant.user_id == target_user_id,
            UserPermissionGrant.school_id == school_id,
            UserPermissionGrant.deleted_at.is_(None),
        )
    )
    result = await db.execute(stmt)
    grant = result.scalar_one_or_none()
    if not grant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="The permission grant you are trying to revoke does not exist.",
        )
    target_user = await db.get(User, target_user_id)
    if target_user is not None:
        actor = await _get_actor_user(db, actor_id)
        _assert_can_manage_target_user(actor, target_user)

    grant.deleted_at = datetime.now(UTC)
    await db.flush()
    record_audit_log(
        db,
        AuditContext(school_id=school_id, actor_id=actor_id, actor_ip=actor_ip),
        action="PERMISSION_REVOKED",
        resource_type="UserPermissionGrant",
        resource_id=grant.id,
        diff_payload={"before": {"deleted_at": None}, "after": {"deleted_at": grant.deleted_at}},
    )
    await db.commit()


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


async def _get_role_permission_codes(
    db: AsyncSession, school_id: UUID, role: str
) -> tuple[list[str], bool]:
    """Returns (permission_codes, is_customized) for a role within a school."""
    from app.modules.identity.models import RoleDefaultPermission, SchoolRolePermission

    if role in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        all_perms = (await db.execute(select(Permission.code))).scalars().all()
        return sorted(list(all_perms)), False

    override_rows = (
        await db.execute(
            select(Permission.code, SchoolRolePermission.is_enabled)
            .join(Permission, Permission.id == SchoolRolePermission.permission_id)
            .where(
                SchoolRolePermission.school_id == school_id,
                SchoolRolePermission.role == role,
            )
        )
    ).all()

    if override_rows:
        return sorted([code for code, is_enabled in override_rows if is_enabled]), True

    role_perms_stmt = (
        select(Permission.code)
        .join(RoleDefaultPermission, RoleDefaultPermission.permission_id == Permission.id)
        .where(RoleDefaultPermission.role == role)
    )
    role_perms = (await db.execute(role_perms_stmt)).scalars().all()
    return sorted(list(role_perms)), False


async def get_user_effective_permissions(db: AsyncSession, user: User) -> list[str]:
    """Returns the set of permission codes effective for the user."""
    if user.role in ("SUPER_ADMIN", "SCHOOL_ADMIN"):
        all_perms = await db.execute(select(Permission.code))
        return list(all_perms.scalars().all())

    role_perms, _ = await _get_role_permission_codes(db, user.school_id, user.role)

    user_grants_stmt = (
        select(Permission.code)
        .join(UserPermissionGrant, UserPermissionGrant.permission_id == Permission.id)
        .where(
            UserPermissionGrant.user_id == user.id,
            UserPermissionGrant.school_id == user.school_id,
            UserPermissionGrant.deleted_at.is_(None),
        )
    )
    grant_perms = (await db.execute(user_grants_stmt)).scalars().all()

    return sorted(list(set(role_perms).union(set(grant_perms))))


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


async def list_permissions_catalog(db: AsyncSession) -> list[Permission]:
    result = await db.execute(select(Permission).order_by(Permission.category, Permission.code))
    return list(result.scalars().all())


_SYSTEM_ROLES: list[tuple[str, str, str]] = [
    ("SCHOOL_ADMIN", "School Administrator", "Full school access"),
    ("ACADEMIC_OFFICER", "Academic Officer", "Scoped academic & approval access"),
    ("TEACHER", "Teacher", "Teaching & assigned class access"),
]


def _generate_role_code(name: str) -> str:
    import re

    slug = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
    return slug[:32]


async def _validate_school_role_code(db: AsyncSession, school_id: UUID, role_code: str) -> str:
    from app.modules.identity.models import SchoolRole

    normalized = role_code.strip().upper()
    if normalized in ("SCHOOL_ADMIN", "ACADEMIC_OFFICER", "TEACHER"):
        return normalized
    custom = (
        await db.execute(
            select(SchoolRole).where(
                SchoolRole.school_id == school_id,
                SchoolRole.code == normalized,
                SchoolRole.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if custom is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Role '{role_code}' does not exist in your school.",
        )
    return normalized


async def list_school_role_permissions(db: AsyncSession, school_id: UUID) -> list[dict[str, Any]]:
    from app.modules.identity.models import SchoolRole

    items: list[dict[str, Any]] = []
    for code, name, description in _SYSTEM_ROLES:
        codes, is_customized = await _get_role_permission_codes(db, school_id, code)
        items.append(
            {
                "role": code,
                "name": name,
                "description": description,
                "is_system": True,
                "permission_codes": codes,
                "is_customized": is_customized,
            }
        )

    custom_roles = (
        (
            await db.execute(
                select(SchoolRole)
                .where(
                    SchoolRole.school_id == school_id,
                    SchoolRole.deleted_at.is_(None),
                )
                .order_by(SchoolRole.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    for cr in custom_roles:
        codes, is_customized = await _get_role_permission_codes(db, school_id, cr.code)
        items.append(
            {
                "role": cr.code,
                "name": cr.name,
                "description": cr.description,
                "is_system": False,
                "permission_codes": codes,
                "is_customized": is_customized,
            }
        )

    return items


async def create_school_role(
    db: AsyncSession,
    school_id: UUID,
    name: str,
    description: str | None,
    permission_codes: list[str],
    audit: AuditContext,
) -> dict[str, Any]:
    from sqlalchemy import delete

    from app.modules.identity.models import SchoolRole, SchoolRolePermission

    code = _generate_role_code(name)
    if not code or len(code) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter a role name with letters or numbers.",
        )
    if code in ("SUPER_ADMIN", "SCHOOL_ADMIN", "ACADEMIC_OFFICER", "TEACHER"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"'{name}' conflicts with a built-in system role. Please choose another name.",
        )

    existing = (
        await db.execute(
            select(SchoolRole).where(
                SchoolRole.school_id == school_id,
                SchoolRole.code == code,
                SchoolRole.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A role named '{existing.name}' already exists in your school.",
        )

    catalog = await list_permissions_catalog(db)
    catalog_codes = {p.code for p in catalog}
    requested = set(permission_codes)
    unknown = sorted(requested - catalog_codes)
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown permission code(s): {', '.join(unknown)}.",
        )

    role_row = SchoolRole(
        school_id=school_id,
        code=code,
        name=name.strip(),
        description=description.strip() if description else None,
    )
    db.add(role_row)
    await db.flush()

    await db.execute(
        delete(SchoolRolePermission).where(
            SchoolRolePermission.school_id == school_id,
            SchoolRolePermission.role == code,
        )
    )

    for perm in catalog:
        db.add(
            SchoolRolePermission(
                school_id=school_id,
                role=code,
                permission_id=perm.id,
                is_enabled=perm.code in requested,
            )
        )

    record_audit_log(
        db,
        audit,
        action="ROLE_CREATED",
        resource_type="SchoolRole",
        resource_id=role_row.id,
        diff_payload={
            "after": {
                "role": code,
                "name": role_row.name,
                "permission_codes": sorted(requested),
            }
        },
    )
    await _commit_or_conflict(
        db,
        message=f"A role named '{role_row.name}' already exists in your school.",
        code="SCHOOL_ROLE_CONFLICT",
    )

    return {
        "role": code,
        "name": role_row.name,
        "description": role_row.description,
        "is_system": False,
        "permission_codes": sorted(requested),
        "is_customized": True,
    }


async def update_school_role_permissions(
    db: AsyncSession,
    school_id: UUID,
    role: str,
    permission_codes: list[str],
    audit: AuditContext,
) -> dict[str, Any]:
    from sqlalchemy import delete

    from app.modules.identity.models import SchoolRole, SchoolRolePermission

    normalized_role = role.strip().upper()
    if normalized_role in ("SCHOOL_ADMIN", "SUPER_ADMIN"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="School Administrator always has full school access and cannot be restricted.",
        )

    role_name = normalized_role
    role_desc: str | None = None
    resource_id: UUID = school_id
    is_system = normalized_role in ("ACADEMIC_OFFICER", "TEACHER")

    if is_system:
        for sys_code, sys_name, sys_desc in _SYSTEM_ROLES:
            if sys_code == normalized_role:
                role_name = sys_name
                role_desc = sys_desc
                break
    else:
        custom = (
            await db.execute(
                select(SchoolRole).where(
                    SchoolRole.school_id == school_id,
                    SchoolRole.code == normalized_role,
                    SchoolRole.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if custom is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Role '{role}' was not found in your school.",
            )
        role_name = custom.name
        role_desc = custom.description
        resource_id = custom.id

    catalog = await list_permissions_catalog(db)
    catalog_by_code = {p.code: p for p in catalog}
    requested = set(permission_codes)
    unknown = sorted(requested - set(catalog_by_code.keys()))
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown permission code(s): {', '.join(unknown)}.",
        )

    await db.execute(
        delete(SchoolRolePermission).where(
            SchoolRolePermission.school_id == school_id,
            SchoolRolePermission.role == normalized_role,
        )
    )

    for perm in catalog:
        db.add(
            SchoolRolePermission(
                school_id=school_id,
                role=normalized_role,
                permission_id=perm.id,
                is_enabled=perm.code in requested,
            )
        )

    record_audit_log(
        db,
        audit,
        action="ROLE_PERMISSIONS_UPDATED",
        resource_type="SchoolRolePermission",
        resource_id=resource_id,
        diff_payload={
            "after": {
                "role": normalized_role,
                "permission_codes": sorted(requested),
            }
        },
    )
    await db.commit()

    return {
        "role": normalized_role,
        "name": role_name,
        "description": role_desc,
        "is_system": is_system,
        "permission_codes": sorted(requested),
        "is_customized": True,
    }


async def delete_school_role(
    db: AsyncSession,
    school_id: UUID,
    role: str,
    audit: AuditContext,
) -> None:
    from app.modules.identity.models import SchoolRole

    normalized_role = role.strip().upper()
    if normalized_role in ("SUPER_ADMIN", "SCHOOL_ADMIN", "ACADEMIC_OFFICER", "TEACHER"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Built-in system roles cannot be deleted.",
        )

    custom = (
        await db.execute(
            select(SchoolRole).where(
                SchoolRole.school_id == school_id,
                SchoolRole.code == normalized_role,
                SchoolRole.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if custom is None:
        raise ResourceNotFoundException("role", role)

    assigned_count = (
        await db.execute(
            select(func.count(User.id)).where(
                User.school_id == school_id,
                User.role == normalized_role,
                User.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    if assigned_count:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Cannot delete '{custom.name}' because {assigned_count} staff member(s) "
                "currently have this role. Please reassign them first."
            ),
        )

    custom.deleted_at = datetime.now(UTC)
    record_audit_log(
        db,
        audit,
        action="ROLE_DELETED",
        resource_type="SchoolRole",
        resource_id=custom.id,
        diff_payload={"before": {"role": custom.code, "name": custom.name}},
    )
    await db.commit()


async def list_user_permission_grants(
    db: AsyncSession, school_id: UUID, user_id: UUID
) -> list[dict[str, Any]]:
    user = (
        await db.execute(
            select(User).where(
                User.id == user_id, User.school_id == school_id, User.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()
    if user is None:
        raise ResourceNotFoundException("staff member", user_id)

    rows = (
        await db.execute(
            select(UserPermissionGrant, Permission)
            .join(Permission, Permission.id == UserPermissionGrant.permission_id)
            .where(
                UserPermissionGrant.school_id == school_id,
                UserPermissionGrant.user_id == user_id,
                UserPermissionGrant.deleted_at.is_(None),
            )
            .order_by(UserPermissionGrant.created_at.desc())
        )
    ).all()

    return [
        {
            "id": grant.id,
            "permission_id": perm.id,
            "permission_code": perm.code,
            "permission_name": perm.name,
            "scope_type": grant.scope_type,
            "department_id": grant.department_id,
            "academic_level_id": grant.academic_level_id,
            "class_group_id": grant.class_group_id,
            "created_at": grant.created_at,
        }
        for grant, perm in rows
    ]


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


async def change_my_password(
    db: AsyncSession,
    user: User,
    *,
    current_password: str,
    new_password: str,
) -> None:
    db_user = (await db.execute(select(User).where(User.id == user.id))).scalar_one()
    valid = await asyncio.to_thread(verify_password, current_password, db_user.password_hash)
    if not valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your current password is incorrect. Please check it and try again.",
        )
    db_user.password_hash = await asyncio.to_thread(hash_password, new_password)
    await db.commit()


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


async def _enforce_email_rate_limit(
    *,
    prefix: str,
    action_label: str,
    client_ip: str | None,
    email: str,
    cooldown_secs: int,
) -> None:
    try:
        redis = get_redis()
    except Exception:
        return

    if client_ip and not (is_testing and client_ip in {"127.0.0.1", "::1", "0.0.0.0"}):
        ip_key = f"rl:{prefix}:ip:{client_ip}"
        try:
            count = await redis.incr(ip_key)
            if count == 1:
                await redis.expire(ip_key, 900)
            if count > 10:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Too many {action_label} requests from this network. Please wait a few minutes before trying again.",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    email_hash = hashlib.sha256(email.lower().strip().encode("utf-8")).hexdigest()
    if cooldown_secs > 0:
        cooldown_key = f"rl:{prefix}:cooldown:{email_hash}"
        try:
            is_new = await redis.set(cooldown_key, "1", ex=cooldown_secs, nx=True)
            if not is_new:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"A {action_label} link was recently sent for this account. Please wait a minute before requesting another.",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    hour_key = f"rl:{prefix}:hour:{email_hash}"
    try:
        count = await redis.incr(hour_key)
        if count == 1:
            await redis.expire(hour_key, 3600)
        if count > 5:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Too many {action_label} requests for this account. Please wait an hour before trying again.",
            )
    except HTTPException:
        raise
    except Exception:
        pass


async def _enforce_forgot_password_rate_limit(client_ip: str | None, email: str) -> None:
    await _enforce_email_rate_limit(
        prefix="pwd_reset",
        action_label="password reset",
        client_ip=client_ip,
        email=email,
        cooldown_secs=settings.PASSWORD_RESET_COOLDOWN_SECONDS,
    )


async def _enforce_reset_verify_rate_limit(
    client_ip: str | None, prefix: str = "pwd_reset_verify"
) -> None:
    if not client_ip:
        return
    try:
        redis = get_redis()
        key = f"rl:{prefix}:ip:{client_ip}"
        count = await redis.incr(key)
        if count == 1:
            await redis.expire(key, 60)
        if count > 20:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many verification attempts. Please wait a minute and try again.",
            )
    except HTTPException:
        raise
    except Exception:
        pass


async def request_password_reset(
    db: AsyncSession,
    email: str,
    client_ip: str | None = None,
) -> None:
    normalized_email = email.strip().lower()
    await _enforce_forgot_password_rate_limit(client_ip, normalized_email)

    stmt = select(User).where(func.lower(User.email) == normalized_email)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    # Anti-enumeration & timing safety:
    # If user does not exist, user is deleted, or user is inactive:
    # Do not generate token or send email, perform constant-time dummy op and return.
    if not user or user.deleted_at is not None or not user.is_active:
        secrets.token_urlsafe(32)
        hashlib.sha256(b"dummy_timing_mitigation_token").hexdigest()
        return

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
    except Exception:
        logger.exception("Failed to persist password reset token in Redis for user %s", user.id)
        return

    from app.modules.identity.tasks import send_password_reset_email

    send_password_reset_email.delay(user.email, user.first_name, raw_token)


async def verify_password_reset_token(token: str, client_ip: str | None = None) -> bool:
    await _enforce_reset_verify_rate_limit(client_ip)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    token_key = f"pwd_reset:token:{token_hash}"

    try:
        redis = get_redis()
        user_id_str = await redis.get(token_key)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        )

    return True


async def _atomic_consume_redis_token(redis: Any, token_key: str) -> str | None:
    try:
        return await redis.getdel(token_key)
    except Exception:
        lua_script = """
        local val = redis.call('GET', KEYS[1])
        if val then
            redis.call('DEL', KEYS[1])
        end
        return val
        """
        try:
            return await redis.eval(lua_script, 1, token_key)
        except Exception:
            return None


async def _atomic_consume_reset_token(redis: Any, token_hash: str) -> str | None:
    return await _atomic_consume_redis_token(redis, f"pwd_reset:token:{token_hash}")


async def issue_email_verification(user: User, school_name: str) -> None:
    raw_token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    ttl_seconds = settings.EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS * 3600

    try:
        redis = get_redis()
        user_key = f"email_verify:user:{user.id}"
        old_token_hash = await redis.get(user_key)
        pipe = redis.pipeline()
        if old_token_hash:
            pipe.delete(f"email_verify:token:{old_token_hash}")
        pipe.set(f"email_verify:token:{token_hash}", str(user.id), ex=ttl_seconds)
        pipe.set(user_key, token_hash, ex=ttl_seconds)
        await pipe.execute()
    except Exception:
        logger.exception("Failed to persist email verification token in Redis for user %s", user.id)
        return

    try:
        from app.modules.identity.tasks import send_email_verification_email

        send_email_verification_email.delay(user.email, user.first_name, school_name, raw_token)
    except Exception:
        logger.exception("Failed to enqueue email verification task for user %s", user.id)


async def resend_email_verification(
    db: AsyncSession,
    email: str,
    client_ip: str | None = None,
) -> None:
    normalized_email = email.strip().lower()
    await _enforce_email_rate_limit(
        prefix="email_verify",
        action_label="email verification",
        client_ip=client_ip,
        email=normalized_email,
        cooldown_secs=settings.PASSWORD_RESET_COOLDOWN_SECONDS,
    )

    stmt = (
        select(User)
        .options(selectinload(User.school))
        .where(func.lower(User.email) == normalized_email)
    )
    user = (await db.execute(stmt)).scalar_one_or_none()

    if (
        not user
        or user.deleted_at is not None
        or not user.is_active
        or user.email_verified_at is not None
    ):
        secrets.token_urlsafe(32)
        hashlib.sha256(b"dummy_timing_mitigation_token").hexdigest()
        return

    school_name = user.school.name if user.school else settings.APP_NAME
    await issue_email_verification(user, school_name)


async def verify_email_token(
    db: AsyncSession,
    token: str,
    client_ip: str | None = None,
) -> None:
    await _enforce_reset_verify_rate_limit(client_ip, prefix="email_verify_confirm")
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    token_key = f"email_verify:token:{token_hash}"
    try:
        redis = get_redis()
        user_id_str = await redis.get(token_key)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This verification link is invalid or has expired. Please request a new verification email."
        )

    try:
        user_id = UUID(user_id_str)
    except (ValueError, TypeError):
        raise ValidationException(
            "This verification link is invalid or has expired. Please request a new verification email."
        ) from None

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user or user.deleted_at is not None or not user.is_active:
        raise ValidationException("We could not find an active account for this verification link.")

    if user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        if user.school_id is not None:
            await _scope_audit_to_school(db, user.school_id)
            record_audit_log(
                db,
                AuditContext(
                    school_id=user.school_id,
                    actor_id=user.id,
                    actor_ip=client_ip or "0.0.0.0",
                ),
                action="EMAIL_VERIFIED",
                resource_type="User",
                resource_id=user.id,
                diff_payload={"after": {"email_verified_at": user.email_verified_at.isoformat()}},
            )
        await db.commit()

    try:
        redis = get_redis()
        pipe = redis.pipeline()
        pipe.delete(token_key)
        pipe.delete(f"email_verify:user:{user.id}")
        await pipe.execute()
    except Exception:
        pass


async def complete_password_reset(
    db: AsyncSession,
    token: str,
    new_password: str,
    client_ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    try:
        redis = get_redis()
        user_id_str = await _atomic_consume_reset_token(redis, token_hash)
    except Exception:
        user_id_str = None

    if not user_id_str:
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        )

    try:
        user_id = UUID(user_id_str)
    except (ValueError, TypeError):
        raise ValidationException(
            "This password reset link is invalid or has expired. Please request a new password reset."
        ) from None

    try:
        await redis.delete(f"pwd_reset:user:{user_id}")
    except Exception:
        pass

    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id)
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user or not user.is_active or user.deleted_at is not None:
        raise ValidationException(
            "This account is not eligible for password reset. Please contact your administrator."
        )

    user.password_hash = await asyncio.to_thread(hash_password, new_password)
    user.token_valid_after = datetime.now(UTC)

    await db.flush()

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)

    record_audit_log(
        db,
        AuditContext(
            school_id=user.school_id,
            actor_id=user.id,
            actor_ip=client_ip or "0.0.0.0",
        ),
        action="PASSWORD_RESET_COMPLETED",
        resource_type="User",
        resource_id=user.id,
        diff_payload={
            "action": "PASSWORD_RESET_COMPLETED",
            "actor_ip": client_ip or "0.0.0.0",
            "user_agent": user_agent or "",
        },
    )

    await db.commit()

    from app.modules.identity.tasks import send_password_changed_alert_email

    send_password_changed_alert_email.delay(user.email, user.first_name)


# ---------------------------------------------------------------------------
# Legal Acceptance, Optional TOTP MFA, and School Data Archive Export
# ---------------------------------------------------------------------------

_in_memory_pending_mfa: dict[str, str] = {}
_in_memory_mfa_failures: dict[str, int] = {}
_in_memory_mfa_used_steps: set[str] = set()


async def record_user_legal_acceptance(
    db: AsyncSession,
    user: User,
    *,
    accept_terms: bool,
    terms_version: str | None = None,
    privacy_version: str | None = None,
    actor_ip: str | None = None,
) -> None:
    """Persists timestamped Terms & Privacy acceptance when confirmed."""
    if not accept_terms:
        return
    resolved_terms = (
        terms_version.strip()
        if terms_version and terms_version.strip() == settings.CURRENT_TERMS_VERSION
        else settings.CURRENT_TERMS_VERSION
    )
    resolved_privacy = (
        privacy_version.strip()
        if privacy_version and privacy_version.strip() == settings.CURRENT_PRIVACY_VERSION
        else settings.CURRENT_PRIVACY_VERSION
    )
    already_same = (
        user.terms_accepted_at is not None
        and user.terms_version == resolved_terms
        and user.privacy_version == resolved_privacy
    )
    if already_same:
        return

    user.terms_accepted_at = datetime.now(UTC)
    user.terms_version = resolved_terms
    user.privacy_version = resolved_privacy

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            AuditContext(
                school_id=user.school_id,
                actor_id=user.id,
                actor_ip=actor_ip or "0.0.0.0",
            ),
            action="LEGAL_TERMS_ACCEPTED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={
                "terms_version": resolved_terms,
                "privacy_version": resolved_privacy,
            },
        )
    await db.commit()


async def _store_pending_mfa_secret(user_id: UUID, encrypted_secret: str) -> None:
    key = f"mfa:pending:{user_id}"
    _in_memory_pending_mfa[str(user_id)] = encrypted_secret
    if is_testing:
        return
    try:
        client = get_redis()
        await client.set(key, encrypted_secret, ex=600)
    except Exception:
        logger.warning("Redis unavailable storing pending MFA secret; using memory fallback")


async def _get_pending_mfa_secret(user_id: UUID) -> str | None:
    if not is_testing:
        try:
            client = get_redis()
            val = await client.get(f"mfa:pending:{user_id}")
            if val:
                return val.decode("utf-8") if isinstance(val, bytes) else str(val)
        except Exception:
            logger.debug("Redis unavailable reading pending MFA secret", exc_info=True)
    return _in_memory_pending_mfa.get(str(user_id))


async def _clear_pending_mfa_secret(user_id: UUID) -> None:
    _in_memory_pending_mfa.pop(str(user_id), None)
    if is_testing:
        return
    try:
        client = get_redis()
        await client.delete(f"mfa:pending:{user_id}")
    except Exception:
        pass


async def _claim_totp_step(user_id: UUID, step: int) -> bool:
    """Prevents replay of a 6-digit TOTP code within the same 30s time step."""
    marker = f"{user_id}:{step}"
    if marker in _in_memory_mfa_used_steps:
        return False
    if not is_testing:
        try:
            client = get_redis()
            claimed = await client.set(f"mfa:used:{marker}", "1", ex=90, nx=True)
            if not claimed:
                return False
        except Exception:
            logger.debug("Redis unavailable checking TOTP replay", exc_info=True)
    _in_memory_mfa_used_steps.add(marker)
    return True


async def _enforce_mfa_rate_limit(user_id: UUID) -> None:
    key = f"mfa:fail:{user_id}"
    if not is_testing:
        try:
            client = get_redis()
            count = await client.get(key)
            if count and int(count) >= 5:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many incorrect verification codes. Please wait 5 minutes and try again.",
                )
            return
        except HTTPException:
            raise
        except Exception:
            pass
    if _in_memory_mfa_failures.get(str(user_id), 0) >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect verification codes. Please wait 5 minutes and try again.",
        )


async def _record_mfa_failure(user_id: UUID) -> None:
    uid = str(user_id)
    _in_memory_mfa_failures[uid] = _in_memory_mfa_failures.get(uid, 0) + 1
    if is_testing:
        return
    try:
        client = get_redis()
        pipe = client.pipeline()
        pipe.incr(f"mfa:fail:{user_id}")
        pipe.expire(f"mfa:fail:{user_id}", 300)
        await pipe.execute()
    except Exception:
        pass


async def _clear_mfa_failures(user_id: UUID) -> None:
    _in_memory_mfa_failures.pop(str(user_id), None)
    if is_testing:
        return
    try:
        client = get_redis()
        await client.delete(f"mfa:fail:{user_id}")
    except Exception:
        pass


async def _verify_user_totp_or_recovery(user: User, code: str) -> tuple[bool, bool]:
    """
    Verifies a 6-digit TOTP code or a single-use recovery code.
    Returns (valid, used_recovery_code).
    """
    if user.mfa_secret:
        secret = decrypt_mfa_secret(user.mfa_secret)
        matched_step = verify_totp_code(secret, code)
        if matched_step is not None:
            if not await _claim_totp_step(user.id, matched_step):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="That verification code was already used. Please wait for the next 6-digit code in your authenticator app.",
                )
            return True, False

    normalized = code.strip().upper()
    if user.mfa_recovery_codes:
        remaining: list[str] = []
        matched = False
        for hashed_code in user.mfa_recovery_codes:
            if not matched and await asyncio.to_thread(verify_password, normalized, hashed_code):
                matched = True
            else:
                remaining.append(hashed_code)
        if matched:
            user.mfa_recovery_codes = remaining
            return True, True

    return False, False


async def setup_user_mfa(user: User) -> tuple[str, str]:
    """Starts optional TOTP MFA setup for any authenticated user."""
    secret = generate_totp_secret()
    await _store_pending_mfa_secret(user.id, encrypt_mfa_secret(secret))
    otpauth_uri = build_otpauth_uri(secret=secret, account_email=user.email)
    return secret, otpauth_uri


async def verify_and_enable_user_mfa(
    db: AsyncSession,
    user: User,
    *,
    code: str,
    audit: AuditContext | None = None,
) -> list[str]:
    await _enforce_mfa_rate_limit(user.id)
    pending_encrypted = await _get_pending_mfa_secret(user.id)
    if not pending_encrypted:
        raise ValidationException(
            "Your MFA setup session has expired. Please start authenticator setup again."
        )
    secret = decrypt_mfa_secret(pending_encrypted)
    matched_step = verify_totp_code(secret, code)
    if matched_step is None:
        await _record_mfa_failure(user.id)
        raise ValidationException(
            "That 6-digit code didn't match your authenticator app. Please check your device time and try again."
        )
    if not await _claim_totp_step(user.id, matched_step):
        raise ValidationException(
            "That code was already used. Please wait for the next 6-digit code."
        )

    await _clear_mfa_failures(user.id)
    recovery_codes = generate_recovery_codes(8)
    hashed_codes = [await asyncio.to_thread(hash_password, c) for c in recovery_codes]

    user.mfa_secret = encrypt_mfa_secret(secret)
    user.mfa_recovery_codes = hashed_codes
    user.is_mfa_enabled = True
    await _clear_pending_mfa_secret(user.id)

    if user.school_id is not None and audit is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            audit,
            action="MFA_ENABLED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={"is_mfa_enabled": True},
        )
    await db.commit()
    return recovery_codes


async def disable_user_mfa(
    db: AsyncSession,
    user: User,
    *,
    password: str,
    code: str,
    audit: AuditContext | None = None,
) -> None:
    await _enforce_mfa_rate_limit(user.id)
    locked_res = await db.execute(select(User).where(User.id == user.id).with_for_update())
    locked_user = locked_res.scalar_one()
    if not locked_user.is_mfa_enabled:
        raise ValidationException(
            "Two-factor authentication is not currently enabled on your account."
        )
    if not await asyncio.to_thread(verify_password, password, locked_user.password_hash):
        await _record_mfa_failure(locked_user.id)
        raise ValidationException("Your current password is incorrect.")

    valid, _ = await _verify_user_totp_or_recovery(locked_user, code)
    if not valid:
        await _record_mfa_failure(locked_user.id)
        raise ValidationException("The verification or recovery code is invalid.")

    await _clear_mfa_failures(locked_user.id)
    locked_user.is_mfa_enabled = False
    locked_user.mfa_secret = None
    locked_user.mfa_recovery_codes = None

    if locked_user.school_id is not None and audit is not None:
        await _scope_audit_to_school(db, locked_user.school_id)
        record_audit_log(
            db,
            audit,
            action="MFA_DISABLED",
            resource_type="User",
            resource_id=locked_user.id,
            diff_payload={"is_mfa_enabled": False},
        )
    await db.commit()


async def complete_mfa_login_challenge(
    db: AsyncSession,
    *,
    mfa_token: str,
    code: str,
    remember_me: bool | None = None,
    actor_ip: str | None = None,
) -> tuple[TokenResponse, bool]:
    try:
        payload = decode_token(mfa_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your verification session expired. Please sign in with your email and password again.",
        ) from None

    if payload.get("type") != "mfa_pending" or not payload.get("sub") or not payload.get("jti"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Your verification session is invalid. Please sign in again.",
        )

    if await is_token_revoked(payload["jti"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This verification session has already been used. Please sign in again.",
        )

    user_id = UUID(payload["sub"])
    await _enforce_mfa_rate_limit(user_id)

    stmt = (
        select(User)
        .options(selectinload(User.school), selectinload(User.staff_profile))
        .where(User.id == user_id, User.is_active.is_(True), User.deleted_at.is_(None))
        .with_for_update()
    )
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()
    if not user or not user.is_mfa_enabled:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account could not complete two-factor verification.",
        )
    if user.school is not None and not user.school.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Your school account is currently inactive. Please contact support.",
        )
    iat_ts = payload.get("iat")
    if iat_ts is not None and user.token_valid_after:
        if datetime.fromtimestamp(iat_ts, tz=UTC) < user.token_valid_after.replace(microsecond=0):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Your session is no longer valid. Please sign in again.",
            )

    valid, used_recovery = await _verify_user_totp_or_recovery(user, code)
    if not valid:
        await _record_mfa_failure(user.id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="That verification code is invalid. Please check your authenticator app or use a recovery code.",
        )

    await _clear_mfa_failures(user.id)
    await revoke_access_token(payload["jti"], expires_in_seconds=300)
    user.last_login_at = datetime.now(UTC)
    effective_remember = (
        remember_me if remember_me is not None else bool(payload.get("remember_me", False))
    )

    if user.school_id is not None:
        await _scope_audit_to_school(db, user.school_id)
        record_audit_log(
            db,
            AuditContext(
                school_id=user.school_id,
                actor_id=user.id,
                actor_ip=actor_ip or "0.0.0.0",
            ),
            action="MFA_RECOVERY_CODE_USED" if used_recovery else "MFA_CHALLENGE_PASSED",
            resource_type="User",
            resource_id=user.id,
            diff_payload={"used_recovery_code": used_recovery},
        )
    await db.commit()

    tokens = await create_tokens_for_user(user, remember_me=effective_remember)
    return tokens, effective_remember


def create_mfa_challenge_response(user: User, remember_me: bool = False) -> TokenResponse:
    return TokenResponse(
        access_token="",
        refresh_token="",
        token_type="bearer",
        expires_in=0,
        mfa_required=True,
        mfa_token=create_mfa_pending_token(str(user.id), remember_me=remember_me),
    )


def _model_to_dict(obj: Any, *, exclude: set[str] | None = None) -> dict[str, Any]:
    skip = exclude or set()
    return {
        col.name: getattr(obj, col.name) for col in obj.__table__.columns if col.name not in skip
    }


async def build_school_archive_zip(
    db: AsyncSession, school_id: UUID
) -> tuple[str, str, bytes, dict[str, int]]:
    """
    Compiles a structured JSON .zip archive of a school's institutional records
    under active PostgreSQL RLS tenant scoping.
    """
    from app.modules.academic_structure.models import AcademicSession, AcademicTerm
    from app.modules.assessments.models import AssessmentScore
    from app.modules.audit.models import AuditLog
    from app.modules.computation.models import TermReportCard
    from app.modules.students.models import Student, StudentEnrollment

    school_res = await db.execute(select(School).where(School.id == school_id))
    school = school_res.scalar_one_or_none()
    if not school:
        raise ResourceNotFoundException("school", school_id)

    config_res = await db.execute(
        select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
    )
    config = config_res.scalar_one_or_none()

    sessions = (
        (await db.execute(select(AcademicSession).where(AcademicSession.school_id == school_id)))
        .scalars()
        .all()
    )
    terms = (
        (await db.execute(select(AcademicTerm).where(AcademicTerm.school_id == school_id)))
        .scalars()
        .all()
    )
    staff_users = (
        (await db.execute(select(User).where(User.school_id == school_id))).scalars().all()
    )
    students = (
        (await db.execute(select(Student).where(Student.school_id == school_id))).scalars().all()
    )
    enrollments = (
        (
            await db.execute(
                select(StudentEnrollment).where(StudentEnrollment.school_id == school_id)
            )
        )
        .scalars()
        .all()
    )
    scores = (
        (await db.execute(select(AssessmentScore).where(AssessmentScore.school_id == school_id)))
        .scalars()
        .all()
    )
    report_cards = (
        (await db.execute(select(TermReportCard).where(TermReportCard.school_id == school_id)))
        .scalars()
        .all()
    )
    audit_logs = (
        (
            await db.execute(
                select(AuditLog)
                .where(AuditLog.school_id == school_id)
                .order_by(AuditLog.timestamp.desc())
                .limit(10000)
            )
        )
        .scalars()
        .all()
    )

    counts = {
        "students": len(students),
        "staff": len(staff_users),
        "scores": len(scores),
        "report_cards": len(report_cards),
    }

    files: dict[str, Any] = {
        "school_profile.json": {
            "exported_at": datetime.now(UTC).isoformat(),
            "school": _model_to_dict(school),
            "configuration": _model_to_dict(config) if config else None,
        },
        "academic_sessions_and_terms.json": {
            "sessions": [_model_to_dict(s) for s in sessions],
            "terms": [_model_to_dict(t) for t in terms],
        },
        "staff.json": [
            _model_to_dict(
                u,
                exclude={"password_hash", "mfa_secret", "mfa_recovery_codes"},
            )
            for u in staff_users
        ],
        "students_and_enrollments.json": {
            "students": [_model_to_dict(s) for s in students],
            "enrollments": [_model_to_dict(e) for e in enrollments],
        },
        "scores_and_assessments.json": [_model_to_dict(sc) for sc in scores],
        "published_report_cards.json": [_model_to_dict(rc) for rc in report_cards],
        "audit_logs.json": [_model_to_dict(al) for al in audit_logs],
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for filename, payload in files.items():
            zf.writestr(filename, json.dumps(payload, indent=2, default=str))

    return school.slug, school.name, buf.getvalue(), counts
