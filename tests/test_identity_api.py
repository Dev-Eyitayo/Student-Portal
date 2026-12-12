import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.database import (
    async_session_factory,
    reset_tenant_scope,
    set_tenant_scope,
)
from app.main import app
from app.modules.identity.models import SchoolConfiguration
from app.modules.identity.seed import seed_system_permissions


@pytest.fixture(autouse=True)
async def seed_permissions_fixture():
    async with async_session_factory() as session:
        await seed_system_permissions(session)


@pytest.mark.asyncio
async def test_school_onboarding_seeds_olivet_assessment_structure():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unique_id = uuid.uuid4().hex[:6]
        school_payload = {
            "name": f"Olivet Baptist High School {unique_id}",
            "slug": f"olivet-weights-{unique_id}",
            "official_code": f"OBHW-{unique_id.upper()}",
            "state": "Oyo State",
            "city": "Oyo",
            "address": "Olivet Heights, Oyo, Nigeria",
            "country_code": "NG",
            "admin_email": f"principal.weights.{unique_id}@olivet-test.edu.ng",
            "admin_first_name": "Adeyemi",
            "admin_last_name": "Olufemi",
            "admin_password": "SuperAdminSecurePassword123!",
        }
        response = await client.post("/api/v1/identity/schools", json=school_payload)
        assert response.status_code == 201, response.text
        school_id = uuid.UUID(response.json()["data"]["id"])

    tenant_tokens = set_tenant_scope(school_id)
    try:
        async with async_session_factory() as session:
            config = (
                await session.execute(
                    select(SchoolConfiguration).where(SchoolConfiguration.school_id == school_id)
                )
            ).scalar_one()
            weights = config.assessment_weight_schema
    finally:
        reset_tenant_scope(tenant_tokens)

    assert set(weights) == {"TEST1", "TEST2", "ASSIGN", "EXAM"}
    assert weights["TEST1"] == {
        "name": "Test 1",
        "max_score": 10,
        "weight_percentage": 10,
    }
    assert weights["TEST2"] == {
        "name": "Test 2",
        "max_score": 10,
        "weight_percentage": 10,
    }
    assert weights["ASSIGN"] == {
        "name": "Assignments/Attendance",
        "max_score": 10,
        "weight_percentage": 10,
    }
    assert weights["EXAM"] == {
        "name": "Terminal Examination",
        "max_score": 70,
        "weight_percentage": 70,
    }
    assert sum(item["weight_percentage"] for item in weights.values()) == 100


@pytest.mark.asyncio
async def test_full_identity_and_onboarding_lifecycle():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unique_id = uuid.uuid4().hex[:6]
        # 1. School Onboarding (Tenant registration + Initial School Admin)
        school_payload = {
            "name": f"Olivet Baptist High School {unique_id}",
            "slug": f"olivet-{unique_id}",
            "official_code": f"OBHS-{unique_id.upper()}",
            "state": "Oyo State",
            "city": "Oyo",
            "address": "Olivet Heights, Oyo, Nigeria",
            "country_code": "NG",
            "admin_email": f"principal.{unique_id}@olivet-test.edu.ng",
            "admin_first_name": "Adeyemi",
            "admin_last_name": "Olufemi",
            "admin_password": "SuperAdminSecurePassword123!",
        }
        res_school = await client.post("/api/v1/identity/schools", json=school_payload)
        assert res_school.status_code == 201, res_school.text
        school_data = res_school.json()["data"]
        assert school_data["slug"] == f"olivet-{unique_id}"

        # 2. Login as School Admin
        login_payload = {
            "email": f"principal.{unique_id}@olivet-test.edu.ng",
            "password": "SuperAdminSecurePassword123!",
        }
        res_login = await client.post("/api/v1/identity/login", json=login_payload)
        assert res_login.status_code == 200, res_login.text
        tokens = res_login.json()["data"]
        assert "access_token" in tokens
        assert "refresh_token" in tokens
        admin_access_token = tokens["access_token"]
        refresh_token = tokens["refresh_token"]

        admin_headers = {"Authorization": f"Bearer {admin_access_token}"}

        # 3. Test Invalid Password Login (Empathetic error)
        bad_login = await client.post(
            "/api/v1/identity/login",
            json={
                "email": f"principal.{unique_id}@olivet-test.edu.ng",
                "password": "WrongPassword!",
            },
        )
        assert bad_login.status_code == 401
        assert "incorrect" in bad_login.json()["error"]["message"].lower()

        # 4. GET /identity/me
        res_me = await client.get("/api/v1/identity/me", headers=admin_headers)
        assert res_me.status_code == 200, res_me.text
        me_data = res_me.json()["data"]
        assert me_data["email"] == f"principal.{unique_id}@olivet-test.edu.ng"
        assert me_data["role"] == "SCHOOL_ADMIN"
        assert "Olivet Baptist High School" in me_data["school_name"]
        assert "scores:approve" in me_data["permissions"]

        # 5. Token Refresh
        res_refresh = await client.post(
            "/api/v1/identity/refresh", json={"refresh_token": refresh_token}
        )
        assert res_refresh.status_code == 200, res_refresh.text
        refreshed_tokens = res_refresh.json()["data"]
        assert "access_token" in refreshed_tokens

        # 6. Admin invites a Teacher
        invite_payload = {
            "email": f"teacher.{unique_id}@olivet-test.edu.ng",
            "first_name": "Funke",
            "last_name": "Adebayo",
            "phone_number": "+2348031234567",
            "role": "TEACHER",
            "staff_id_number": f"STF-{unique_id.upper()}",
            "specialization": "Chemistry & Biology",
        }
        res_invite = await client.post(
            "/api/v1/identity/staff/invite", json=invite_payload, headers=admin_headers
        )
        assert res_invite.status_code == 201, res_invite.text
        invite_data = res_invite.json()["data"]
        assert "invitation_token" in invite_data
        invitation_token = invite_data["invitation_token"]

        # 7. Teacher verifies invitation token
        res_verify = await client.get(
            f"/api/v1/identity/staff/verify-invite?token={invitation_token}"
        )
        assert res_verify.status_code == 200, res_verify.text
        verify_data = res_verify.json()["data"]
        assert verify_data["email"] == f"teacher.{unique_id}@olivet-test.edu.ng"
        assert verify_data["first_name"] == "Funke"
        assert "Olivet Baptist High School" in verify_data["school_name"]

        # 8. Teacher accepts invitation and sets password
        accept_payload = {
            "invitation_token": invitation_token,
            "password": "TeacherStrongPassword2026!",
            "confirm_password": "TeacherStrongPassword2026!",
        }
        res_accept = await client.post(
            "/api/v1/identity/staff/accept-invitation", json=accept_payload
        )
        assert res_accept.status_code == 200, res_accept.text
        teacher_session = res_accept.json()["data"]
        teacher_access_token = teacher_session["access_token"]
        teacher_refresh_token = teacher_session["refresh_token"]
        teacher_headers = {"Authorization": f"Bearer {teacher_access_token}"}

        # 9. Teacher checks their profile
        res_teacher_me = await client.get("/api/v1/identity/me", headers=teacher_headers)
        assert res_teacher_me.status_code == 200
        teacher_me = res_teacher_me.json()["data"]
        assert teacher_me["role"] == "TEACHER"
        assert teacher_me["is_active"] is True
        teacher_user_id = teacher_me["id"]

        # 10. Admin delegates scoped permission (e.g. scores:approve for Science)
        grant_payload = {
            "permission_code": "scores:approve",
            "scope_type": "SCHOOL_WIDE",
        }
        res_grant = await client.post(
            f"/api/v1/identity/users/{teacher_user_id}/permissions",
            json=grant_payload,
            headers=admin_headers,
        )
        assert res_grant.status_code == 201, res_grant.text

        # Teacher now has scores:approve in their effective permissions
        res_teacher_updated_me = await client.get("/api/v1/identity/me", headers=teacher_headers)
        assert "scores:approve" in res_teacher_updated_me.json()["data"]["permissions"]

        # 11. Teacher logs out (Revokes access token jti via Redis)
        res_logout = await client.post("/api/v1/identity/logout", headers=teacher_headers)
        assert res_logout.status_code == 200
        assert "successfully signed out" in res_logout.json()["data"]["message"]

        # Calling /me with the logged out token must fail with 401
        res_after_logout = await client.get("/api/v1/identity/me", headers=teacher_headers)
        assert res_after_logout.status_code == 401

        # The refresh token is revoked as well and can no longer mint a session
        res_refresh_after_logout = await client.post(
            "/api/v1/identity/refresh",
            json={"refresh_token": teacher_refresh_token},
        )
        assert res_refresh_after_logout.status_code == 401

        # 12. Admin deactivates teacher
        res_deactivate = await client.post(
            f"/api/v1/identity/users/{teacher_user_id}/deactivate",
            headers=admin_headers,
        )
        assert res_deactivate.status_code == 200
        assert res_deactivate.json()["data"]["is_active"] is False

        # Attempting to login as deactivated teacher must fail with 403
        res_inactive_login = await client.post(
            "/api/v1/identity/login",
            json={
                "email": f"teacher.{unique_id}@olivet-test.edu.ng",
                "password": "TeacherStrongPassword2026!",
            },
        )
        assert res_inactive_login.status_code == 403
        assert "inactive" in res_inactive_login.json()["error"]["message"].lower()

        # 13. Admin reactivates teacher and sends password reset link
        res_reactivate = await client.post(
            f"/api/v1/identity/users/{teacher_user_id}/reactivate",
            headers=admin_headers,
        )
        assert res_reactivate.status_code == 200, res_reactivate.text
        assert res_reactivate.json()["data"]["is_active"] is True

        res_reset_send = await client.post(
            f"/api/v1/identity/users/{teacher_user_id}/send-password-reset",
            headers=admin_headers,
        )
        assert res_reset_send.status_code == 200, res_reset_send.text
        assert "password reset link" in res_reset_send.json()["data"]["message"].lower()

        # Teacher can log in again after reactivation
        res_active_login = await client.post(
            "/api/v1/identity/login",
            json={
                "email": f"teacher.{unique_id}@olivet-test.edu.ng",
                "password": "TeacherStrongPassword2026!",
            },
        )
        assert res_active_login.status_code == 200, res_active_login.text


@pytest.mark.asyncio
async def test_school_metadata_and_email_verification_flow(monkeypatch):
    from app.modules.identity import services as identity_services
    from app.modules.identity import tasks as identity_tasks

    monkeypatch.setattr(identity_services.settings, "REQUIRE_EMAIL_VERIFICATION_ON_LOGIN", True)
    queued_emails: list[tuple] = []

    class FakeVerifyTask:
        def delay(self, *args, **kwargs):
            queued_emails.append(args)

    monkeypatch.setattr(identity_tasks, "send_email_verification_email", FakeVerifyTask())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unique_id = uuid.uuid4().hex[:6]
        email = f"principal.verify.{unique_id}@olivet-test.edu.ng"
        password = "VerifyStrongPassword123!"

        res_school = await client.post(
            "/api/v1/identity/schools",
            json={
                "name": f"Public Model College {unique_id}",
                "slug": f"public-model-{unique_id}",
                "official_code": f"PMC-{unique_id.upper()}",
                "school_type": "SECONDARY",
                "school_sector": "PUBLIC",
                "state": "Oyo",
                "city": "Oyo",
                "lga": "Oyo East",
                "education_zone": "Oyo Central Zone",
                "governing_board": "Oyo State TESCOM",
                "address": "10 TESCOM Way, Oyo",
                "country_code": "NG",
                "admin_email": email,
                "admin_first_name": "Bola",
                "admin_last_name": "Akin",
                "admin_password": password,
            },
        )
        assert res_school.status_code == 201, res_school.text
        data = res_school.json()["data"]
        assert data["lga"] == "Oyo East"
        assert data["education_zone"] == "Oyo Central Zone"
        assert data["governing_board"] == "Oyo State TESCOM"
        assert len(queued_emails) == 1

        # Unverified admin is blocked from logging in
        blocked = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password},
        )
        assert blocked.status_code == 403
        assert blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

        # Resend verification issues a fresh token
        resend = await client.post(
            "/api/v1/identity/resend-verification",
            json={"email": email},
        )
        assert resend.status_code == 200
        assert len(queued_emails) == 2
        latest_token = queued_emails[-1][3]

        # Verify magic link token
        verify = await client.post(
            "/api/v1/identity/verify-email",
            json={"token": latest_token},
        )
        assert verify.status_code == 200, verify.text

        # Now login succeeds
        login = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password},
        )
        assert login.status_code == 200, login.text


@pytest.mark.asyncio
async def test_remember_me_cookie_refresh_and_reuse_detection():
    from app.core.security import decode_token

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        unique_id = uuid.uuid4().hex[:6]
        email = f"session.guard.{unique_id}@olivet-test.edu.ng"
        password = "SessionStrongPassword123!"

        res_school = await client.post(
            "/api/v1/identity/schools",
            json={
                "name": f"Session Guard Academy {unique_id}",
                "slug": f"session-guard-{unique_id}",
                "official_code": f"SGA-{unique_id.upper()}",
                "school_type": "SECONDARY",
                "state": "Oyo",
                "city": "Oyo",
                "address": "10 Session Way, Oyo",
                "country_code": "NG",
                "admin_email": email,
                "admin_first_name": "Tunde",
                "admin_last_name": "Adeleke",
                "admin_password": password,
            },
        )
        assert res_school.status_code == 201, res_school.text

        # 1. remember_me=False -> session cookie (no Max-Age) and ~12h refresh JWT
        res_session = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password, "remember_me": False},
        )
        assert res_session.status_code == 200
        set_cookie_session = res_session.headers.get("set-cookie", "")
        assert "refresh_token=" in set_cookie_session
        assert "httponly" in set_cookie_session.lower()
        assert "max-age=" not in set_cookie_session.lower()
        r_session_payload = decode_token(res_session.json()["data"]["refresh_token"])
        assert r_session_payload.get("rem") is False
        assert r_session_payload["exp"] - r_session_payload["iat"] <= 12 * 3600 + 5

        # 2. remember_me=True -> persistent cookie (Max-Age=604800) and ~7d refresh JWT
        res_persist = await client.post(
            "/api/v1/identity/login",
            json={"email": email, "password": password, "remember_me": True},
        )
        assert res_persist.status_code == 200
        set_cookie_persist = res_persist.headers.get("set-cookie", "")
        assert "max-age=604800" in set_cookie_persist.lower()
        r1 = res_persist.json()["data"]["refresh_token"]
        r1_payload = decode_token(r1)
        assert r1_payload.get("rem") is True
        assert r1_payload["exp"] - r1_payload["iat"] >= 6 * 86400

        # 3. Missing both body and cookie on /refresh -> 401
        client_no_cookies = AsyncClient(transport=transport, base_url="http://test")
        async with client_no_cookies:
            res_missing = await client_no_cookies.post("/api/v1/identity/refresh", json={})
            assert res_missing.status_code == 401

        # 4. Cookie-only /refresh rotates R1 -> R2 and preserves persistent Max-Age
        res_cookie_refresh = await client.post("/api/v1/identity/refresh", json={})
        assert res_cookie_refresh.status_code == 200, res_cookie_refresh.text
        assert "max-age=604800" in res_cookie_refresh.headers.get("set-cookie", "").lower()
        r2 = res_cookie_refresh.json()["data"]["refresh_token"]
        a2 = res_cookie_refresh.json()["data"]["access_token"]
        assert r2 != r1

        # 5. Replaying R1 after rotation triggers reuse detection -> 401 and invalidates R2 + A2
        res_replay = await client.post("/api/v1/identity/refresh", json={"refresh_token": r1})
        assert res_replay.status_code == 401

        res_r2_after_reuse = await client.post(
            "/api/v1/identity/refresh", json={"refresh_token": r2}
        )
        assert res_r2_after_reuse.status_code == 401

        res_me_after_reuse = await client.get(
            "/api/v1/identity/me",
            headers={"Authorization": f"Bearer {a2}"},
        )
        assert res_me_after_reuse.status_code == 401
