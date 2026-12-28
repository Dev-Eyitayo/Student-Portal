import uuid
from datetime import UTC, date, datetime
from unittest.mock import AsyncMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.database import (
    async_session_factory,
    reset_tenant_scope,
    set_tenant_scope,
)
from app.core.security import create_access_token, hash_password
from app.main import app
from app.modules.identity.models import School, SchoolDomain, User
from app.modules.identity.schemas import SchoolCreateRequest
from app.modules.identity.services import domains as domain_service
from app.modules.students.models import Student


async def _seed_school_with_admin(suffix: str) -> tuple[School, User]:
    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        async with async_session_factory() as db:
            school = School(
                slug=f"school-{suffix}",
                name=f"School {suffix}",
                official_code=f"SCH-{suffix}".upper(),
                state="Oyo",
                city="Oyo",
                address="1 Portal Way",
                is_active=True,
            )
            db.add(school)
            await db.flush()

            user = User(
                school_id=school.id,
                email=f"admin-{suffix}@example.com",
                password_hash=hash_password("StrongPass123!"),
                first_name="Admin",
                last_name="User",
                role="SCHOOL_ADMIN",
                is_active=True,
                email_verified_at=datetime.now(UTC),
            )
            db.add(user)
            await db.commit()
            await db.refresh(school)
            await db.refresh(user)
            return school, user
    finally:
        reset_tenant_scope(tokens)


def test_school_slug_validation_rejects_reserved_and_invalid_slugs():
    base_kwargs = {
        "name": "Test School",
        "official_code": "TST-01",
        "state": "Oyo",
        "city": "Oyo",
        "address": "1 Road",
        "admin_email": "admin@example.com",
        "admin_password": "StrongPass123!",
        "admin_first_name": "Ada",
        "admin_last_name": "Obi",
        "accept_terms": True,
        "terms_version": "2026-01",
        "privacy_version": "2026-01",
    }
    for bad_slug in (
        "api",
        "api-v2",
        "staging-api",
        "login",
        "admin",
        "s",
        "-bad",
        "bad-",
        "bad.slug",
        "ab",
    ):
        with pytest.raises(ValidationError):
            SchoolCreateRequest(slug=bad_slug, **base_kwargs)

    valid = SchoolCreateRequest(slug="Olivet-Oyo", **base_kwargs)
    assert valid.slug == "olivet-oyo"
    assert valid.official_code == "TST-01"

    for bad_code in ("OBHS/01", "OBHS 01", "api", "api-v2", "a"):
        with pytest.raises(ValidationError):
            SchoolCreateRequest(
                slug="olivet-valid",
                **{**base_kwargs, "official_code": bad_code},
            )


@pytest.mark.asyncio
async def test_resolve_school_by_slug_and_host_and_login_isolation():
    u = uuid.uuid4().hex[:8]
    school_a, admin_a = await _seed_school_with_admin(f"a-{u}")
    school_b, _ = await _seed_school_with_admin(f"b-{u}")

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        async with async_session_factory() as db:
            db.add(
                SchoolDomain(
                    school_id=school_b.id,
                    domain=f"portal-{u}.schoolb.com.ng",
                    is_primary=True,
                    verification_token="olive-verify=testtoken123",
                    verified_at=datetime.now(UTC),
                )
            )
            await db.commit()
    finally:
        reset_tenant_scope(tokens)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. Resolve by ?slug= omits school_id and official_code
        res_a = await client.get(f"/api/v1/identity/schools/resolve?slug={school_a.slug}")
        assert res_a.status_code == 200
        body_a = res_a.json()["data"]
        assert body_a == {
            "slug": school_a.slug,
            "name": school_a.name,
            "logo_url": None,
            "is_dedicated_domain": False,
        }

        # 1b. Resolve by lowercase official_code also works
        res_code = await client.get(
            f"/api/v1/identity/schools/resolve?slug={school_a.official_code.lower()}"
        )
        assert res_code.status_code == 200
        assert res_code.json()["data"]["slug"] == school_a.slug

        # 2. Unknown slug -> 404
        res_404 = await client.get("/api/v1/identity/schools/resolve?slug=nonexistent-portal-xyz")
        assert res_404.status_code == 404

        # 3. Resolve by custom domain Host header
        res_host = await client.get(
            "/api/v1/identity/schools/resolve",
            headers={"Host": f"portal-{u}.schoolb.com.ng"},
        )
        assert res_host.status_code == 200
        assert res_host.json()["data"]["slug"] == school_b.slug
        assert res_host.json()["data"]["is_dedicated_domain"] is True

        # 4. Cross-school login blocked on /s/<other-slug>/login
        bad_login = await client.post(
            "/api/v1/identity/login",
            json={
                "email": admin_a.email,
                "password": "StrongPass123!",
                "school_slug": school_b.slug,
            },
        )
        assert bad_login.status_code == 403
        assert bad_login.json()["error"]["code"] == "WRONG_SCHOOL_PORTAL"
        assert bad_login.json()["error"]["details"]["user_school_slug"] == school_a.slug

        # 5. Cross-school login blocked on school B's custom domain
        bad_host_login = await client.post(
            "/api/v1/identity/login",
            headers={"Host": f"portal-{u}.schoolb.com.ng"},
            json={"email": admin_a.email, "password": "StrongPass123!"},
        )
        assert bad_host_login.status_code == 403
        assert bad_host_login.json()["error"]["code"] == "WRONG_SCHOOL_PORTAL"

        # 6. Host-bound JWT check rejects school A's token on school B's custom domain
        token_a = create_access_token(subject=str(admin_a.id), school_id=school_a.id)
        me_on_b = await client.get(
            "/api/v1/identity/me",
            headers={
                "Authorization": f"Bearer {token_a}",
                "Host": f"portal-{u}.schoolb.com.ng",
            },
        )
        assert me_on_b.status_code == 403


@pytest.mark.asyncio
async def test_custom_domain_crud_verify_primary_promotion_and_tls_check():
    u = uuid.uuid4().hex[:8]
    school, admin = await _seed_school_with_admin(f"dom-{u}")
    other_school, other_admin = await _seed_school_with_admin(f"dom2-{u}")

    token = create_access_token(subject=str(admin.id), school_id=school.id)
    other_token = create_access_token(subject=str(other_admin.id), school_id=other_school.id)
    auth_headers = {"Authorization": f"Bearer {token}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        d1_name = f"portal1-{u}.myschool.com.ng"
        d2_name = f"portal2-{u}.myschool.com.ng"

        c1 = await client.post(
            f"/api/v1/identity/schools/{school.id}/domains",
            headers=auth_headers,
            json={"domain": f"https://{d1_name}/"},
        )
        assert c1.status_code == 201
        d1 = c1.json()["data"]
        assert d1["domain"] == d1_name
        assert d1["is_primary"] is False

        # Another school cannot claim the same domain
        dup_other = await client.post(
            f"/api/v1/identity/schools/{other_school.id}/domains",
            headers={"Authorization": f"Bearer {other_token}"},
            json={"domain": d1_name},
        )
        assert dup_other.status_code == 409

        # Verify first domain (auto-becomes primary)
        with patch.object(
            domain_service,
            "_lookup_dns_records",
            new=AsyncMock(return_value=(True, True)),
        ):
            v1 = await client.post(
                f"/api/v1/identity/schools/{school.id}/domains/{d1['id']}/verify",
                headers=auth_headers,
            )
        assert v1.status_code == 200
        assert v1.json()["data"]["verified_at"] is not None
        assert v1.json()["data"]["is_primary"] is True

        # Add & verify second domain, then delete primary -> second auto-promotes
        c2 = await client.post(
            f"/api/v1/identity/schools/{school.id}/domains",
            headers=auth_headers,
            json={"domain": d2_name},
        )
        d2 = c2.json()["data"]
        with patch.object(
            domain_service,
            "_lookup_dns_records",
            new=AsyncMock(return_value=(True, True)),
        ):
            v2 = await client.post(
                f"/api/v1/identity/schools/{school.id}/domains/{d2['id']}/verify",
                headers=auth_headers,
            )
        assert v2.status_code == 200
        assert v2.json()["data"]["is_primary"] is False

        del1 = await client.delete(
            f"/api/v1/identity/schools/{school.id}/domains/{d1['id']}",
            headers=auth_headers,
        )
        assert del1.status_code == 200

        listed = await client.get(
            f"/api/v1/identity/schools/{school.id}/domains",
            headers=auth_headers,
        )
        assert listed.status_code == 200
        assert listed.json()["data"]["primary_domain"] == d2_name

        # tls-check allows verified domain from trusted proxy, 404s unknown, 403s untrusted/bad secret
        tls_ok = await client.get(f"/api/v1/identity/domains/tls-check?domain={d2_name}")
        assert tls_ok.status_code == 200

        tls_unknown = await client.get(
            "/api/v1/identity/domains/tls-check?domain=unknown-domain.example.com"
        )
        assert tls_unknown.status_code == 404

        from app.modules.identity.routers import schools as schools_router

        with patch.object(schools_router.settings, "TRUSTED_PROXY_IPS", []):
            tls_untrusted = await client.get(f"/api/v1/identity/domains/tls-check?domain={d2_name}")
            assert tls_untrusted.status_code == 403


@pytest.mark.asyncio
async def test_public_pay_collision_requires_school_code_and_scoped_slug_bypasses():
    u = uuid.uuid4().hex[:8]
    school_a, _ = await _seed_school_with_admin(f"p1-{u}")
    school_b, _ = await _seed_school_with_admin(f"p2-{u}")

    shared_adm = f"ADM/{u}/001"
    dob = date(2012, 5, 10)

    tokens = set_tenant_scope(None, is_super_admin=True)
    try:
        async with async_session_factory() as db:
            for idx, sch in enumerate((school_a, school_b), start=1):
                db.add(
                    Student(
                        school_id=sch.id,
                        admission_number=shared_adm,
                        first_name=f"Learner{idx}",
                        last_name="Test",
                        date_of_birth=dob,
                        gender="F",
                        guardian_name="Parent",
                        guardian_email=f"parent{idx}-{u}@example.com",
                        guardian_phone="+2348000000001",
                        enrollment_date=date(2025, 9, 1),
                        status="ACTIVE",
                    )
                )
            await db.commit()
    finally:
        reset_tenant_scope(tokens)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. Unscoped lookup with colliding admission number + DOB -> 409 SCHOOL_CODE_REQUIRED
        collide = await client.post(
            "/api/v1/finances/pay/lookup",
            json={
                "admission_number": shared_adm,
                "date_of_birth": dob.isoformat(),
            },
        )
        assert collide.status_code == 409
        assert collide.json()["error"]["code"] == "SCHOOL_CODE_REQUIRED"

        # 2. Scoped lookup with school_slug resolves cleanly without school_code
        scoped = await client.post(
            "/api/v1/finances/pay/lookup",
            json={
                "school_slug": school_b.slug,
                "admission_number": shared_adm,
                "date_of_birth": dob.isoformat(),
            },
        )
        assert scoped.status_code == 200
        data = scoped.json()["data"]
        assert data["school_name"] == school_b.name
        checkout_token = data["checkout_token"]

        # 3. Unallowed callback_url origin is rejected
        bad_cb = await client.post(
            "/api/v1/finances/pay/initialize",
            json={
                "token": checkout_token,
                "amount": "1000.00",
                "provider": "SANDBOX",
                "callback_url": "https://evil.example.com/steal",
            },
        )
        assert bad_cb.status_code in (400, 422)
