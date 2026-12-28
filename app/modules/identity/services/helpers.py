"""Shared helpers and school default templates for Identity & Access Management."""

import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
)
from app.core.security import (
    create_access_token,
)
from app.modules.academic_structure.templates import (
    COMBINED_STRUCTURE_TEMPLATE_ID,
    PRIMARY_STRUCTURE_TEMPLATE_ID,
    SECONDARY_STRUCTURE_TEMPLATE_ID,
)
from app.modules.identity.models import (
    Permission,
    User,
)
from app.modules.identity.schemas import (
    SchoolSector,
    SchoolType,
    StaffInviteResponse,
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



def _model_to_dict(obj: Any, *, exclude: set[str] | None = None) -> dict[str, Any]:
    skip = exclude or set()
    return {
        col.name: getattr(obj, col.name) for col in obj.__table__.columns if col.name not in skip
    }


