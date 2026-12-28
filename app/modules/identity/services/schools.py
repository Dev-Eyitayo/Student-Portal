"""School registration, configuration, onboarding templates, branding, and archive export."""

import asyncio
import io
import json
import logging
import zipfile
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
)
from app.core.security import (
    hash_password,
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
    SENIOR_SECONDARY_STRUCTURE_TEMPLATE_ID,
    get_structure_template_preview,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import (
    School,
    SchoolConfiguration,
    User,
)
from app.modules.identity.schemas import (
    BrandingAssetType,
    OnboardingTemplateResponse,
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
)
from app.modules.identity.services.auth import (
    _enforce_school_register_rate_limit,
    issue_email_verification,
)
from app.modules.identity.services.helpers import (
    _commit_or_conflict,
    _model_to_dict,
    _scope_audit_to_school,
    get_school_defaults,
)

logger = logging.getLogger(__name__)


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
