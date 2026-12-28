import io
import json
import time
import uuid
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core import security
from app.core.database import async_session_factory, reset_tenant_scope, set_tenant_scope
from app.core.security import _compute_totp, create_archive_download_token, get_jwks
from app.core.storage import storage_service
from app.main import app
from app.modules.identity.models import User
from app.modules.identity.seed import seed_system_permissions
from app.modules.identity.services import build_school_archive_zip


@pytest.fixture(autouse=True)
async def seed_permissions_fixture():
    async with async_session_factory() as session:
        await seed_system_permissions(session)


async def _onboard_school(
    client: AsyncClient,
    *,
    accept_terms: bool = True,
) -> tuple[str, str, str]:
    uid = uuid.uuid4().hex[:6]
    email = f"admin.{uid}@olivet-test.edu.ng"
    password = "StrongAdminPassword123!"
    resp = await client.post(
        "/api/v1/identity/schools",
        json={
            "name": f"Test Academy {uid}",
            "slug": f"test-academy-{uid}",
            "official_code": f"TA-{uid.upper()}",
            "state": "Oyo State",
            "city": "Oyo",
            "address": "10 Academy Road, Oyo",
            "country_code": "NG",
            "admin_email": email,
            "admin_first_name": "Folake",
            "admin_last_name": "Adebayo",
            "admin_password": password,
            "accept_terms": accept_terms,
            "terms_version": "2026-12-27",
            "privacy_version": "2026-12-27",
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["data"]["id"], email, password


@pytest.mark.asyncio
async def test_optional_totp_mfa_and_persisted_legal_acceptance():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        school_id, email, password = await _onboard_school(client, accept_terms=True)

        # 1. SCHOOL_ADMIN without MFA signs in directly (MFA is optional) and persists legal acceptance
        login_resp = await client.post(
            "/api/v1/identity/login",
            json={
                "email": email,
                "password": password,
                "accept_terms": True,
                "terms_version": "2026-12-27",
                "privacy_version": "2026-12-27",
            },
        )
        assert login_resp.status_code == 200, login_resp.text
        tokens = login_resp.json()["data"]
        assert tokens["mfa_required"] is False
        assert tokens["access_token"]
        headers = {"Authorization": f"Bearer {tokens['access_token']}"}

        me_resp = await client.get("/api/v1/identity/me", headers=headers)
        assert me_resp.status_code == 200
        me_data = me_resp.json()["data"]
        assert me_data["is_mfa_enabled"] is False
        assert me_data["terms_version"] == "2026-12-27"
        assert me_data["privacy_version"] == "2026-12-27"
        assert me_data["terms_accepted_at"] is not None

        # 2. Setup & enable optional TOTP MFA
        setup_resp = await client.post("/api/v1/identity/mfa/setup", headers=headers)
        assert setup_resp.status_code == 200, setup_resp.text
        secret = setup_resp.json()["data"]["secret"]
        assert setup_resp.json()["data"]["otpauth_uri"].startswith("otpauth://totp/")

        totp_code = _compute_totp(secret, int(time.time()) // 30)
        verify_resp = await client.post(
            "/api/v1/identity/mfa/verify-setup",
            headers=headers,
            json={"code": totp_code},
        )
        assert verify_resp.status_code == 200, verify_resp.text
        recovery_codes = verify_resp.json()["data"]["recovery_codes"]
        assert len(recovery_codes) == 8

        # Confirm mfa_secret stored encrypted (not raw base32 secret)
        tenant_tokens = set_tenant_scope(uuid.UUID(school_id))
        try:
            async with async_session_factory() as session:
                db_user = (
                    await session.execute(select(User).where(User.email == email))
                ).scalar_one()
                assert db_user.is_mfa_enabled is True
                assert db_user.mfa_secret is not None
                assert db_user.mfa_secret != secret
                assert db_user.mfa_recovery_codes is not None
                assert len(db_user.mfa_recovery_codes) == 8
        finally:
            reset_tenant_scope(tenant_tokens)

        # 3. Login now returns mfa_required=True + mfa_token; mfa_token is rejected as bearer token
        mfa_login_resp = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password, "accept_terms": True},
        )
        assert mfa_login_resp.status_code == 200
        mfa_data = mfa_login_resp.json()["data"]
        assert mfa_data["mfa_required"] is True
        mfa_token = mfa_data["mfa_token"]
        assert mfa_token

        rejected_me = await client.get(
            "/api/v1/identity/me", headers={"Authorization": f"Bearer {mfa_token}"}
        )
        assert rejected_me.status_code == 401

        # 4. Complete login challenge using a single-use recovery code
        challenge_resp = await client.post(
            "/api/v1/identity/mfa/challenge",
            json={"mfa_token": mfa_token, "code": recovery_codes[0], "remember_me": True},
        )
        assert challenge_resp.status_code == 200, challenge_resp.text
        full_tokens = challenge_resp.json()["data"]
        assert full_tokens["access_token"]
        new_headers = {"Authorization": f"Bearer {full_tokens['access_token']}"}

        # Replaying the same mfa_token with a second recovery code must ALSO fail (single-use mfa_token)
        replay_token_resp = await client.post(
            "/api/v1/identity/mfa/challenge",
            json={"mfa_token": mfa_token, "code": recovery_codes[1]},
        )
        assert replay_token_resp.status_code == 401

        # Re-login to get a fresh mfa_token, verify recovery_codes[0] can no longer be reused
        mfa_login_2 = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password, "accept_terms": True},
        )
        fresh_mfa_token = mfa_login_2.json()["data"]["mfa_token"]
        reused_recovery = await client.post(
            "/api/v1/identity/mfa/challenge",
            json={"mfa_token": fresh_mfa_token, "code": recovery_codes[0]},
        )
        assert reused_recovery.status_code == 401

        # 5. Disable MFA using password + a fresh recovery code
        disable_resp = await client.post(
            "/api/v1/identity/mfa/disable",
            headers=new_headers,
            json={"password": password, "code": recovery_codes[1]},
        )
        assert disable_resp.status_code == 200, disable_resp.text


@pytest.mark.asyncio
async def test_school_archive_export_isolation_and_redaction(monkeypatch):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        school_a, email_a, pass_a = await _onboard_school(client)
        school_b, _, _ = await _onboard_school(client)

        login_a = await client.post(
            "/api/v1/identity/login",
            json={"email": email_a, "password": pass_a, "accept_terms": True},
        )
        headers_a = {"Authorization": f"Bearer {login_a.json()['data']['access_token']}"}

        # Cross-tenant export request must be denied
        cross_resp = await client.post(
            f"/api/v1/identity/schools/{school_b}/export-archive",
            headers=headers_a,
        )
        assert cross_resp.status_code == 404

        # Mock task.delay so we verify enqueueing without needing external mail
        queued: list[tuple[str, str, str]] = []

        def fake_delay(sid: str, rec_email: str, rec_name: str):
            queued.append((sid, rec_email, rec_name))

        monkeypatch.setattr(
            "app.modules.identity.router.export_school_archive_task.delay", fake_delay
        )

        ok_resp = await client.post(
            f"/api/v1/identity/schools/{school_a}/export-archive",
            headers=headers_a,
        )
        assert ok_resp.status_code == 202, ok_resp.text
        assert len(queued) == 1
        assert queued[0][0] == school_a
        assert queued[0][1] == email_a

        # Build zip directly and verify credential redaction + signed download streaming
        tenant_tokens = set_tenant_scope(uuid.UUID(school_a))
        try:
            async with async_session_factory() as session:
                slug, _, zip_bytes, counts = await build_school_archive_zip(
                    session, uuid.UUID(school_a)
                )
                assert counts["staff"] >= 1
        finally:
            reset_tenant_scope(tenant_tokens)

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            assert "school_profile.json" in names
            assert "staff.json" in names
            staff_json = json.loads(zf.read("staff.json").decode("utf-8"))
            assert len(staff_json) >= 1
            for member in staff_json:
                assert "password_hash" not in member
                assert "mfa_secret" not in member
                assert "mfa_recovery_codes" not in member

        storage_path = storage_service.save_school_export_archive_sync(
            school_slug=slug,
            export_id=f"test-{uuid.uuid4().hex[:6]}",
            content=zip_bytes,
        )
        dl_token = create_archive_download_token(
            school_id=school_a,
            storage_path=storage_path,
            expires_days=7,
        )

        # Wrong school ID with School A's token must be rejected
        wrong_dl = await client.get(
            f"/api/v1/identity/schools/{school_b}/export-archive/download",
            params={"token": dl_token},
        )
        assert wrong_dl.status_code == 403

        valid_dl = await client.get(
            f"/api/v1/identity/schools/{school_a}/export-archive/download",
            params={"token": dl_token},
        )
        assert valid_dl.status_code == 200
        assert valid_dl.headers["content-type"] == "application/zip"
        assert valid_dl.content == zip_bytes


def test_rs256_toggle_and_jwks_roundtrip(monkeypatch):
    monkeypatch.setattr(security.settings, "ALGORITHM", "RS256")
    token = security.create_access_token(subject="user-123", role="SCHOOL_ADMIN")
    decoded = security.decode_access_token(token)
    assert decoded["sub"] == "user-123"
    assert decoded["role"] == "SCHOOL_ADMIN"
    jwks = get_jwks()
    assert len(jwks["keys"]) >= 1
    assert jwks["keys"][0]["alg"] == "RS256"
    assert jwks["keys"][0]["kid"] == security.settings.JWT_KEY_ID
