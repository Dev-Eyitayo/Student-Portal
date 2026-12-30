"""RBAC roles, permission catalog, and scoped user permission grants."""

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ResourceNotFoundException,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import (
    Permission,
    User,
    UserPermissionGrant,
)
from app.modules.identity.schemas import (
    PermissionGrantRequest,
)
from app.modules.identity.services.helpers import (
    _assert_can_manage_target_user,
    _commit_or_conflict,
    _get_actor_user,
    _get_role_permission_codes,
)

logger = logging.getLogger(__name__)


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


async def get_user_permission_scopes(db: AsyncSession, user: User) -> list[dict[str, Any]]:
    """Returns explicit UserPermissionGrant scope rows for permissions not granted by role."""
    if user.role in ("SUPER_ADMIN", "SCHOOL_ADMIN") or user.school_id is None:
        return []

    role_perms, _ = await _get_role_permission_codes(db, user.school_id, user.role)
    rows = (
        await db.execute(
            select(Permission.code, UserPermissionGrant)
            .join(UserPermissionGrant, UserPermissionGrant.permission_id == Permission.id)
            .where(
                UserPermissionGrant.user_id == user.id,
                UserPermissionGrant.school_id == user.school_id,
                UserPermissionGrant.deleted_at.is_(None),
            )
        )
    ).all()

    return [
        {
            "permission_code": code,
            "scope_type": grant.scope_type,
            "department_id": grant.department_id,
            "academic_level_id": grant.academic_level_id,
            "class_group_id": grant.class_group_id,
        }
        for code, grant in rows
        if code not in role_perms
    ]


async def list_permissions_catalog(db: AsyncSession) -> list[Permission]:
    result = await db.execute(select(Permission).order_by(Permission.category, Permission.code))
    return list(result.scalars().all())


_SYSTEM_ROLES: list[tuple[str, str, str]] = [
    ("SCHOOL_ADMIN", "School Administrator", "Full school access"),
    ("ACADEMIC_OFFICER", "Academic Officer", "Scoped academic & approval access"),
    ("BURSAR", "Bursar / Accountant", "Fee structures, payments, receipts & ledgers"),
    ("TEACHER", "Teacher", "Teaching & assigned class access"),
]


def _generate_role_code(name: str) -> str:
    import re

    slug = re.sub(r"[^A-Za-z0-9]+", "_", name.strip()).strip("_").upper()
    return slug[:32]


async def _validate_school_role_code(db: AsyncSession, school_id: UUID, role_code: str) -> str:
    from app.modules.identity.models import SchoolRole

    normalized = role_code.strip().upper()
    if normalized in ("SCHOOL_ADMIN", "ACADEMIC_OFFICER", "BURSAR", "TEACHER"):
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
    if code in ("SUPER_ADMIN", "SCHOOL_ADMIN", "ACADEMIC_OFFICER", "BURSAR", "TEACHER"):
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
    is_system = normalized_role in ("ACADEMIC_OFFICER", "BURSAR", "TEACHER")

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
    if normalized_role in ("SUPER_ADMIN", "SCHOOL_ADMIN", "ACADEMIC_OFFICER", "BURSAR", "TEACHER"):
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
