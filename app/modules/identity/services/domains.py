"""Custom domain management, DNS verification, and public school host resolution."""

import logging
import re
import secrets
from datetime import UTC, datetime
from uuid import UUID

import dns.asyncresolver
import dns.exception
import httpx
from fastapi import status
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    ConflictException,
    DomainException,
    ResourceNotFoundException,
    ValidationException,
)
from app.core.redis import get_redis
from app.core.security import normalize_host
from app.core.storage import storage_service
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.identity.models import School, SchoolDomain, User
from app.modules.identity.schemas import (
    RESERVED_SCHOOL_SLUGS,
    CustomDomainStatusResponse,
    SchoolDomainResponse,
    SchoolPublicResolveResponse,
)

logger = logging.getLogger(__name__)
settings = get_settings()

HOST_CACHE_PREFIX = "school_host:"
HOST_CACHE_TTL_SECONDS = 300
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0", "testserver"})
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def _school_identifier_filter(identifier: str):
    clean = identifier.strip().lower()
    return or_(func.lower(School.slug) == clean, func.lower(School.official_code) == clean)


def normalize_domain(raw: str) -> str:
    """Normalizes a user-supplied domain name and validates its hostname syntax."""
    cleaned = raw.strip().lower()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    cleaned = cleaned.rstrip(".")
    if not cleaned or len(cleaned) > 253 or not _DOMAIN_RE.fullmatch(cleaned):
        raise ValidationException(
            "Please enter a valid domain name, such as portal.yourschool.com."
        )
    return cleaned


def get_platform_root_domain() -> str | None:
    raw = settings.PLATFORM_ROOT_DOMAIN
    if not raw:
        return None
    try:
        return normalize_domain(raw)
    except ValidationException:
        return None


def get_cname_target(school_slug: str | None = None) -> str | None:
    root = get_platform_root_domain()
    if not root:
        return None
    if school_slug:
        return f"{school_slug.lower()}.{root}"
    return root


async def invalidate_host_cache(domains: list[str]) -> None:
    normalized = [d for d in (normalize_host(item) for item in domains) if d]
    if not normalized:
        return
    try:
        redis = await get_redis()
        if redis is not None:
            keys = [f"{HOST_CACHE_PREFIX}{d}" for d in normalized]
            await redis.delete(*keys)
    except Exception:
        logger.debug("Unable to invalidate host cache", exc_info=True)


async def resolve_host_school_id(
    db: AsyncSession,
    host: str | None,
) -> tuple[UUID | None, bool]:
    """
    Resolves a normalized request hostname to `(school_id, is_dedicated_domain)`.
    Returns `(None, False)` for Olive root/local/unrecognized hosts.
    """
    normalized = normalize_host(host)
    if not normalized or normalized in _LOCAL_HOSTS or not _DOMAIN_RE.fullmatch(normalized):
        return None, False

    platform_root = get_platform_root_domain()
    if platform_root and normalized == platform_root:
        return None, False

    cache_key = f"{HOST_CACHE_PREFIX}{normalized}"
    try:
        redis = await get_redis()
        if redis is not None:
            cached = await redis.get(cache_key)
            if cached is not None:
                if isinstance(cached, bytes):
                    cached = cached.decode("utf-8")
                if cached == "NONE":
                    return None, False
                school_id_str, flag = cached.split(":", 1)
                return UUID(school_id_str), flag == "1"
    except Exception:
        logger.debug("Redis host cache read failed; falling back to DB", exc_info=True)

    resolved_id: UUID | None = None
    is_dedicated = False

    # 1. Verified custom domain lookup (school_domains is RLS-protected; temporarily elevate for host resolution)
    stmt = (
        select(School.id)
        .join(SchoolDomain, SchoolDomain.school_id == School.id)
        .where(
            SchoolDomain.domain == normalized,
            SchoolDomain.verified_at.is_not(None),
            SchoolDomain.deleted_at.is_(None),
            School.is_active.is_(True),
            School.deleted_at.is_(None),
        )
        .limit(1)
    )
    await db.execute(text("SELECT set_config('app.is_super_admin', 'true', true)"))
    try:
        resolved_id = (await db.execute(stmt)).scalar_one_or_none()
    finally:
        await db.execute(text("SELECT set_config('app.is_super_admin', 'false', true)"))
    if resolved_id is not None:
        is_dedicated = True
    elif platform_root and normalized.endswith(f".{platform_root}"):
        # 2. Platform subdomain lookup (<slug>.<PLATFORM_ROOT_DOMAIN>)
        subdomain = normalized[: -len(f".{platform_root}")]
        if (
            "." not in subdomain
            and subdomain not in RESERVED_SCHOOL_SLUGS
            and not subdomain.startswith("api-")
            and not subdomain.endswith("-api")
        ):
            school_stmt = select(School.id).where(
                _school_identifier_filter(subdomain),
                School.is_active.is_(True),
                School.deleted_at.is_(None),
            )
            resolved_id = (await db.execute(school_stmt)).scalar_one_or_none()
            if resolved_id is not None:
                is_dedicated = True

    try:
        redis = await get_redis()
        if redis is not None:
            value = f"{resolved_id}:{1 if is_dedicated else 0}" if resolved_id else "NONE"
            await redis.set(cache_key, value, ex=HOST_CACHE_TTL_SECONDS)
    except Exception:
        logger.debug("Redis host cache write failed", exc_info=True)

    return resolved_id, is_dedicated


async def resolve_public_school(
    db: AsyncSession,
    *,
    slug: str | None,
    host: str | None,
) -> SchoolPublicResolveResponse | None:
    """Resolves public branding (`slug`, `name`, `logo_url`, `is_dedicated_domain`) only."""
    host_school_id, host_is_dedicated = await resolve_host_school_id(db, host)

    if slug and slug.strip():
        school = (
            await db.execute(
                select(School).where(
                    _school_identifier_filter(slug),
                    School.is_active.is_(True),
                    School.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if school is None:
            return None
        if host_school_id is not None and host_school_id != school.id:
            return None
        return SchoolPublicResolveResponse(
            slug=school.slug,
            name=school.name,
            logo_url=storage_service.public_url(school.logo_storage_path),
            is_dedicated_domain=host_is_dedicated,
        )

    if host_school_id is None:
        return None

    school = (
        await db.execute(
            select(School).where(
                School.id == host_school_id,
                School.is_active.is_(True),
                School.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if school is None:
        return None

    return SchoolPublicResolveResponse(
        slug=school.slug,
        name=school.name,
        logo_url=storage_service.public_url(school.logo_storage_path),
        is_dedicated_domain=True,
    )


async def assert_school_portal_access(
    db: AsyncSession,
    *,
    user: User,
    request_host: str | None,
    requested_school_slug: str | None = None,
) -> None:
    """
    Ensures a user signing in or holding a session on a school-specific portal
    belongs to that school (and rejects SUPER_ADMIN on school-specific portals).
    """
    host_school_id, _ = await resolve_host_school_id(db, request_host)
    target_school_id: UUID | None = host_school_id

    if requested_school_slug and requested_school_slug.strip():
        clean_slug = requested_school_slug.strip().lower()
        school = (
            await db.execute(
                select(School).where(
                    _school_identifier_filter(clean_slug),
                    School.is_active.is_(True),
                    School.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if school is None:
            raise ResourceNotFoundException("school portal", clean_slug)
        if host_school_id is not None and host_school_id != school.id:
            raise DomainException(
                code="WRONG_SCHOOL_PORTAL",
                message="This portal belongs to a different school. Please sign in through your own school's portal.",
                status_code=status.HTTP_403_FORBIDDEN,
                details={"user_school_slug": user.school.slug if user.school else None},
            )
        target_school_id = school.id

    if target_school_id is None:
        return

    if user.role == "SUPER_ADMIN" or user.school_id != target_school_id:
        raise DomainException(
            code="WRONG_SCHOOL_PORTAL",
            message="This account belongs to a different school. Please sign in through your own school's portal.",
            status_code=status.HTTP_403_FORBIDDEN,
            details={"user_school_slug": user.school.slug if user.school else None},
        )


def _to_domain_response(
    record: SchoolDomain, school_slug: str | None = None
) -> SchoolDomainResponse:
    return SchoolDomainResponse(
        id=record.id,
        school_id=record.school_id,
        domain=record.domain,
        is_primary=record.is_primary,
        verification_token=record.verification_token,
        verified_at=record.verified_at,
        last_checked_at=record.last_checked_at,
        last_error=record.last_error,
        txt_record_name=f"_olive-verify.{record.domain}",
        txt_record_value=record.verification_token,
        cname_target=get_cname_target(school_slug),
        created_at=record.created_at,
    )


async def list_school_domains(db: AsyncSession, school_id: UUID) -> CustomDomainStatusResponse:
    school = (
        await db.execute(select(School).where(School.id == school_id, School.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if school is None:
        raise ResourceNotFoundException("school", school_id)

    rows = (
        (
            await db.execute(
                select(SchoolDomain)
                .where(SchoolDomain.school_id == school_id, SchoolDomain.deleted_at.is_(None))
                .order_by(SchoolDomain.is_primary.desc(), SchoolDomain.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    domains = [_to_domain_response(row, school.slug) for row in rows]
    primary_domain = next((row.domain for row in rows if row.is_primary), None)
    return CustomDomainStatusResponse(
        platform_root_domain=get_platform_root_domain(),
        cname_target=get_cname_target(school.slug),
        primary_domain=primary_domain,
        domains=domains,
    )


async def add_school_domain(
    db: AsyncSession,
    school_id: UUID,
    raw_domain: str,
    audit: AuditContext,
) -> SchoolDomainResponse:
    school = (
        await db.execute(select(School).where(School.id == school_id, School.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if school is None:
        raise ResourceNotFoundException("school", school_id)

    domain = normalize_domain(raw_domain)
    platform_root = get_platform_root_domain()
    if platform_root and (domain == platform_root or domain.endswith(f".{platform_root}")):
        raise ConflictException(
            "Platform subdomains are already managed automatically for your school. "
            "Please enter your school's own custom domain instead."
        )

    await db.execute(text("SELECT set_config('app.is_super_admin', 'true', true)"))
    try:
        existing = (
            await db.execute(
                select(SchoolDomain).where(
                    SchoolDomain.domain == domain,
                    SchoolDomain.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
    finally:
        await db.execute(text("SELECT set_config('app.is_super_admin', 'false', true)"))

    if existing is not None:
        if existing.school_id == school_id:
            raise ConflictException("This domain has already been added to your school.")
        raise ConflictException("This domain is already connected to another school.")

    record = SchoolDomain(
        school_id=school_id,
        domain=domain,
        is_primary=False,
        verification_token=f"olive-verify={secrets.token_hex(16)}",
    )
    db.add(record)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SCHOOL_DOMAIN_CREATED",
        resource_type="SchoolDomain",
        resource_id=record.id,
        diff_payload={"domain": domain},
    )
    await db.commit()
    await db.refresh(record)
    return _to_domain_response(record, school.slug)


async def _lookup_dns_records(
    domain: str, verification_token: str, expected_cname_targets: set[str]
) -> tuple[bool, bool]:
    """Returns `(txt_verified, routing_verified)` using dnspython async resolver."""
    resolver = dns.asyncresolver.Resolver()
    resolver.timeout = 2.0
    resolver.lifetime = 4.0

    txt_verified = False
    for candidate_name in (f"_olive-verify.{domain}", domain):
        try:
            answers = await resolver.resolve(candidate_name, "TXT")
            for rdata in answers:
                joined = "".join(
                    part.decode("utf-8", errors="ignore") if isinstance(part, bytes) else str(part)
                    for part in getattr(rdata, "strings", [])
                )
                if verification_token in joined:
                    txt_verified = True
                    break
        except dns.exception.DNSException:
            continue
        if txt_verified:
            break

    routing_verified = False
    try:
        cname_answers = await resolver.resolve(domain, "CNAME")
        for rdata in cname_answers:
            target = str(getattr(rdata, "target", rdata)).rstrip(".").lower()
            if not expected_cname_targets or target in expected_cname_targets:
                routing_verified = True
                break
    except dns.exception.DNSException:
        pass

    if not routing_verified:
        # Support proxied CNAMEs (e.g. Cloudflare) via live HTTP probe
        try:
            async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as client:
                resp = await client.get(f"https://{domain}/.well-known/olive-domain-check")
                if resp.status_code == 200 and verification_token in resp.text:
                    routing_verified = True
        except Exception:
            pass

    return txt_verified, routing_verified


async def verify_school_domain(
    db: AsyncSession,
    school_id: UUID,
    domain_id: UUID,
    audit: AuditContext,
) -> SchoolDomainResponse:
    school = (
        await db.execute(select(School).where(School.id == school_id, School.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if school is None:
        raise ResourceNotFoundException("school", school_id)

    record = (
        await db.execute(
            select(SchoolDomain).where(
                SchoolDomain.id == domain_id,
                SchoolDomain.school_id == school_id,
                SchoolDomain.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise ResourceNotFoundException("school domain", domain_id)

    expected_targets: set[str] = set()
    cname_target = get_cname_target(school.slug)
    platform_root = get_platform_root_domain()
    if cname_target:
        expected_targets.add(cname_target)
    if platform_root:
        expected_targets.add(platform_root)

    txt_ok, routing_ok = await _lookup_dns_records(
        record.domain,
        record.verification_token,
        expected_targets,
    )
    now = datetime.now(UTC)
    record.last_checked_at = now

    if txt_ok and routing_ok:
        if record.verified_at is None:
            record.verified_at = now
        record.last_error = None

        has_primary = (
            await db.execute(
                select(SchoolDomain.id).where(
                    SchoolDomain.school_id == school_id,
                    SchoolDomain.is_primary.is_(True),
                    SchoolDomain.deleted_at.is_(None),
                    SchoolDomain.id != record.id,
                )
            )
        ).scalar_one_or_none()
        if has_primary is None:
            record.is_primary = True
    else:
        missing: list[str] = []
        if not txt_ok:
            missing.append(f"TXT record at _olive-verify.{record.domain}")
        if not routing_ok:
            target_label = cname_target or "your Olive portal host"
            missing.append(f"CNAME record pointing to {target_label}")
        record.last_error = (
            f"We couldn't confirm the {' and '.join(missing)} yet. "
            "DNS updates can take a few minutes to propagate."
        )

    record_audit_log(
        db,
        audit,
        action="SCHOOL_DOMAIN_VERIFIED",
        resource_type="SchoolDomain",
        resource_id=record.id,
        diff_payload={
            "domain": record.domain,
            "verified": record.verified_at is not None,
            "last_error": record.last_error,
        },
    )
    await db.commit()
    await db.refresh(record)
    await invalidate_host_cache([record.domain])
    return _to_domain_response(record, school.slug)


async def set_primary_school_domain(
    db: AsyncSession,
    school_id: UUID,
    domain_id: UUID,
    audit: AuditContext,
) -> SchoolDomainResponse:
    school = (
        await db.execute(select(School).where(School.id == school_id, School.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if school is None:
        raise ResourceNotFoundException("school", school_id)

    record = (
        await db.execute(
            select(SchoolDomain).where(
                SchoolDomain.id == domain_id,
                SchoolDomain.school_id == school_id,
                SchoolDomain.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise ResourceNotFoundException("school domain", domain_id)
    if record.verified_at is None:
        raise ValidationException(
            "Please verify this domain's DNS records before setting it as your primary portal domain."
        )

    others = (
        (
            await db.execute(
                select(SchoolDomain).where(
                    SchoolDomain.school_id == school_id,
                    SchoolDomain.is_primary.is_(True),
                    SchoolDomain.deleted_at.is_(None),
                    SchoolDomain.id != domain_id,
                )
            )
        )
        .scalars()
        .all()
    )
    for other in others:
        other.is_primary = False
    await db.flush()

    record.is_primary = True
    record_audit_log(
        db,
        audit,
        action="SCHOOL_DOMAIN_SET_PRIMARY",
        resource_type="SchoolDomain",
        resource_id=record.id,
        diff_payload={"domain": record.domain, "is_primary": True},
    )
    await db.commit()
    await db.refresh(record)
    return _to_domain_response(record, school.slug)


async def delete_school_domain(
    db: AsyncSession,
    school_id: UUID,
    domain_id: UUID,
    audit: AuditContext,
) -> None:
    record = (
        await db.execute(
            select(SchoolDomain).where(
                SchoolDomain.id == domain_id,
                SchoolDomain.school_id == school_id,
                SchoolDomain.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if record is None:
        raise ResourceNotFoundException("school domain", domain_id)

    was_primary = record.is_primary
    removed_domain = record.domain
    record.is_primary = False
    record.deleted_at = datetime.now(UTC)
    await db.flush()

    if was_primary:
        replacement = (
            await db.execute(
                select(SchoolDomain)
                .where(
                    SchoolDomain.school_id == school_id,
                    SchoolDomain.verified_at.is_not(None),
                    SchoolDomain.deleted_at.is_(None),
                    SchoolDomain.id != domain_id,
                )
                .order_by(SchoolDomain.verified_at.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if replacement is not None:
            replacement.is_primary = True

    record_audit_log(
        db,
        audit,
        action="SCHOOL_DOMAIN_DELETED",
        resource_type="SchoolDomain",
        resource_id=record.id,
        diff_payload={"domain": removed_domain, "is_primary": was_primary},
    )
    await db.commit()
    await invalidate_host_cache([removed_domain])


async def check_tls_domain(db: AsyncSession, domain: str | None) -> bool:
    """Returns True iff `domain` is an authorized, active school custom domain or subdomain."""
    school_id, _ = await resolve_host_school_id(db, domain)
    return school_id is not None


async def get_school_public_base_url(db: AsyncSession, school: School) -> str | None:
    """Returns the canonical public portal base URL for a school, if configured."""
    primary_domain = (
        await db.execute(
            select(SchoolDomain.domain)
            .where(
                SchoolDomain.school_id == school.id,
                SchoolDomain.is_primary.is_(True),
                SchoolDomain.verified_at.is_not(None),
                SchoolDomain.deleted_at.is_(None),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if primary_domain:
        return f"https://{primary_domain}"
    platform_root = get_platform_root_domain()
    if platform_root:
        return f"https://{school.slug}.{platform_root}"
    return None
