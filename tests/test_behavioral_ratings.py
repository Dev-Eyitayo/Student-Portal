import io
import uuid
import zipfile

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_factory
from app.main import app
from app.modules.identity.seed import seed_system_permissions


@pytest.fixture
async def seed_perms():
    async with async_session_factory() as session:
        await seed_system_permissions(session)


async def _create_school_and_login(
    client: AsyncClient,
    suffix: str,
    *,
    school_type: str = "SECONDARY",
    school_sector: str = "PUBLIC",
) -> tuple[str, dict[str, str]]:
    email = f"beh.admin.{suffix}@olivet-test.edu.ng"
    password = "StrongAdminPassword123!"
    resp = await client.post(
        "/api/v1/identity/schools",
        json={
            "name": f"Olivet Behavioral {suffix}",
            "slug": f"olivet-beh-{suffix}",
            "official_code": f"BEH-{suffix.upper()}",
            "state": "Oyo",
            "city": "Oyo",
            "address": "1 School Lane",
            "country_code": "NG",
            "admin_email": email,
            "admin_first_name": "Bisi",
            "admin_last_name": "Ojo",
            "admin_password": password,
            "school_type": school_type,
            "school_sector": school_sector,
        },
    )
    assert resp.status_code == 201, resp.text
    school_id = resp.json()["data"]["id"]
    login = await client.post(
        "/api/v1/identity/login",
        json={"email": email, "password": password},
    )
    assert login.status_code == 200, login.text
    token = login.json()["data"]["access_token"]
    return school_id, {"Authorization": f"Bearer {token}"}


async def _setup_sss_arm(
    client: AsyncClient, headers: dict[str, str], suffix: str
) -> dict[str, str]:
    sess_r = await client.post(
        "/api/v1/structure/sessions",
        headers=headers,
        json={
            "name": f"2026/2027-{suffix}",
            "start_date": "2026-09-01",
            "end_date": "2027-07-31",
            "is_current": True,
        },
    )
    assert sess_r.status_code == 201, sess_r.text
    session_id = sess_r.json()["data"]["id"]

    term_r = await client.post(
        f"/api/v1/structure/sessions/{session_id}/terms",
        headers=headers,
        json={
            "name": "First Term",
            "term_order": 1,
            "start_date": "2026-09-01",
            "end_date": "2026-12-15",
            "is_current": True,
        },
    )
    assert term_r.status_code == 201, term_r.text
    term_id = term_r.json()["data"]["id"]

    lvl_r = await client.post(
        "/api/v1/structure/levels",
        headers=headers,
        json={"name": "SS 1", "code": "SS1", "level_order": 4, "category": "SENIOR_SECONDARY"},
    )
    assert lvl_r.status_code == 201, lvl_r.text
    level_id = lvl_r.json()["data"]["id"]

    arm_r = await client.post(
        "/api/v1/structure/arms",
        headers=headers,
        json={"name": "A"},
    )
    assert arm_r.status_code == 201, arm_r.text
    arm_id = arm_r.json()["data"]["id"]

    cg_r = await client.post(
        "/api/v1/structure/class-groups",
        headers=headers,
        json={
            "academic_session_id": session_id,
            "academic_level_id": level_id,
            "class_arm_id": arm_id,
            "display_name": "SS1 A",
        },
    )
    assert cg_r.status_code == 201, cg_r.text
    cg_id = cg_r.json()["data"]["id"]

    stu_r = await client.post(
        "/api/v1/students",
        headers=headers,
        json={
            "admission_number": f"ADM-{suffix}",
            "first_name": "Zainab",
            "last_name": "Adeyemo",
            "gender": "FEMALE",
            "date_of_birth": "2012-05-10",
            "enrollment_date": "2026-09-01",
            "guardian_name": "Mrs. Adeyemo",
            "guardian_email": f"parent.{suffix}@olivet-test.edu.ng",
            "guardian_phone": "+2348012345678",
        },
    )
    assert stu_r.status_code == 201, stu_r.text
    student_id = stu_r.json()["data"]["id"]

    enr_r = await client.post(
        f"/api/v1/students/{student_id}/enrollments",
        headers=headers,
        json={"academic_session_id": session_id, "class_group_id": cg_id},
    )
    assert enr_r.status_code == 201, enr_r.text
    enrollment_id = enr_r.json()["data"]["id"]

    return {
        "session_id": session_id,
        "term_id": term_id,
        "level_id": level_id,
        "class_group_id": cg_id,
        "student_id": student_id,
        "enrollment_id": enrollment_id,
    }


@pytest.mark.asyncio
async def test_public_sss_behavioral_ratings_auto_comments_and_xlsm_export(seed_perms):
    suffix = uuid.uuid4().hex[:6]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        school_id, headers = await _create_school_and_login(
            client, suffix, school_type="SECONDARY", school_sector="PUBLIC"
        )
        ids = await _setup_sss_arm(client, headers, suffix)

        # 1. Comment presets
        presets_r = await client.get("/api/v1/publication/comment-presets", headers=headers)
        assert presets_r.status_code == 200
        assert len(presets_r.json()["data"]["tutor_categories"]) == 4

        # 2. List behavioral ratings (before calculate-term)
        list_r = await client.get(
            f"/api/v1/publication/behavioral-ratings?class_group_id={ids['class_group_id']}&academic_term_id={ids['term_id']}",
            headers=headers,
        )
        assert list_r.status_code == 200, list_r.text
        assert len(list_r.json()["data"]["students"]) == 1

        # 3. Bulk save affective + psychomotor + remarks
        save_r = await client.post(
            "/api/v1/publication/behavioral-ratings/bulk",
            headers=headers,
            json={
                "class_group_id": ids["class_group_id"],
                "academic_term_id": ids["term_id"],
                "items": [
                    {
                        "student_enrollment_id": ids["enrollment_id"],
                        "punctuality": 5,
                        "neatness": 4,
                        "crafts_drawing_painting": 4,
                        "technical_skills": None,
                        "teacher_comment": "Shows consistent effort.",
                    }
                ],
            },
        )
        assert save_r.status_code == 200, save_r.text

        # 4. Auto-fill comments (both)
        auto_r = await client.post(
            "/api/v1/publication/behavioral-ratings/auto-fill-comments",
            headers=headers,
            json={
                "class_group_id": ids["class_group_id"],
                "academic_term_id": ids["term_id"],
                "target": "both",
                "mode": "missing_only",
            },
        )
        assert auto_r.status_code == 200, auto_r.text
        st = auto_r.json()["data"]["students"][0]
        assert st["teacher_comment"] == "Shows consistent effort."
        assert st["principal_comment"]

        # 5. Export .xlsm as admin
        exp_r = await client.get(
            f"/api/v1/computation/e-report-cards/export?class_group_id={ids['class_group_id']}&academic_term_id={ids['term_id']}",
            headers=headers,
        )
        assert exp_r.status_code == 200, exp_r.text
        assert exp_r.headers["content-type"].startswith(
            "application/vnd.ms-excel.sheet.macroEnabled.12"
        )
        assert ".xlsm" in exp_r.headers.get("content-disposition", "")
        with zipfile.ZipFile(io.BytesIO(exp_r.content), "r") as zf:
            assert "xl/vbaProject.bin" in zf.namelist()

        # 6. Cross-tenant isolation check
        other_id, other_headers = await _create_school_and_login(
            client, f"x{suffix}", school_type="SECONDARY", school_sector="PUBLIC"
        )
        _ = other_id
        x_r = await client.get(
            f"/api/v1/computation/e-report-cards/export?class_group_id={ids['class_group_id']}&academic_term_id={ids['term_id']}",
            headers=other_headers,
        )
        assert x_r.status_code == 404


@pytest.mark.asyncio
async def test_private_school_denied_on_behavioral_and_xlsm_export(seed_perms):
    suffix = uuid.uuid4().hex[:6]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        _, headers = await _create_school_and_login(
            client, suffix, school_type="SECONDARY", school_sector="PRIVATE"
        )
        ids = await _setup_sss_arm(client, headers, suffix)

        r1 = await client.get(
            f"/api/v1/publication/behavioral-ratings?class_group_id={ids['class_group_id']}&academic_term_id={ids['term_id']}",
            headers=headers,
        )
        assert r1.status_code == 422

        r2 = await client.get(
            f"/api/v1/computation/e-report-cards/export?class_group_id={ids['class_group_id']}&academic_term_id={ids['term_id']}",
            headers=headers,
        )
        assert r2.status_code == 422
