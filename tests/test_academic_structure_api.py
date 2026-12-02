import uuid
from uuid import UUID

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_factory
from app.core.security import hash_password
from app.main import app
from app.modules.identity.models import User
from app.modules.identity.seed import seed_system_permissions


@pytest.fixture(autouse=True)
async def seed_permissions_fixture():
    async with async_session_factory() as session:
        await seed_system_permissions(session)


async def _create_school_and_admin(client: AsyncClient, suffix: str) -> tuple[str, str]:
    payload = {
        "name": f"Olivet Structure School {suffix}",
        "slug": f"olivet-structure-{suffix}",
        "official_code": f"OBHS-ST-{suffix.upper()}",
        "state": "Oyo State",
        "city": "Oyo",
        "address": "Olivet Heights, Oyo, Nigeria",
        "country_code": "NG",
        "admin_email": f"structure.principal.{suffix}@olivet-test.edu.ng",
        "admin_first_name": "Adeyemi",
        "admin_last_name": "Olufemi",
        "admin_password": "SuperAdminSecurePassword123!",
    }
    response = await client.post("/api/v1/identity/schools", json=payload)
    assert response.status_code == 201, response.text
    school_id = response.json()["data"]["id"]

    login = await client.post(
        "/api/v1/identity/login",
        json={
            "email": payload["admin_email"],
            "password": payload["admin_password"],
        },
    )
    assert login.status_code == 200, login.text
    return school_id, login.json()["data"]["access_token"]


async def _create_teacher(school_id: str, suffix: str) -> str:
    email = f"structure.teacher.{suffix}@olivet-test.edu.ng"
    password = "TeacherSecurePassword123!"
    async with async_session_factory() as session:
        session.add(
            User(
                school_id=UUID(school_id),
                email=email,
                password_hash=hash_password(password),
                first_name="Funke",
                last_name="Adebayo",
                role="TEACHER",
                is_active=True,
            )
        )
        await session.commit()
    return email


async def _create_session(
    client: AsyncClient,
    headers: dict[str, str],
    name: str,
    start_date: str,
    end_date: str,
    *,
    is_current: bool = False,
) -> dict:
    response = await client.post(
        "/api/v1/structure/sessions",
        json={
            "name": name,
            "start_date": start_date,
            "end_date": end_date,
            "is_current": is_current,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _create_level(
    client: AsyncClient,
    headers: dict[str, str],
    name: str,
    code: str,
    order: int,
    category: str,
) -> dict:
    response = await client.post(
        "/api/v1/structure/levels",
        json={"name": name, "code": code, "level_order": order, "category": category},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _create_department(
    client: AsyncClient,
    headers: dict[str, str],
    name: str,
    code: str,
) -> dict:
    response = await client.post(
        "/api/v1/structure/departments",
        json={"name": name, "code": code},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _create_arm(client: AsyncClient, headers: dict[str, str], name: str) -> dict:
    response = await client.post(
        "/api/v1/structure/arms",
        json={"name": name},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def _create_class_group(
    client: AsyncClient,
    headers: dict[str, str],
    *,
    session_id: str,
    level_id: str,
    arm_id: str,
    department_id: str | None = None,
) -> dict:
    response = await client.post(
        "/api/v1/structure/class-groups",
        json={
            "academic_session_id": session_id,
            "academic_level_id": level_id,
            "department_id": department_id,
            "class_arm_id": arm_id,
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


@pytest.mark.asyncio
async def test_structure_crud_current_switching_and_soft_retirement():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        suffix = uuid.uuid4().hex[:8]
        _, token = await _create_school_and_admin(client, suffix)
        headers = {"Authorization": f"Bearer {token}"}

        first_session = await _create_session(
            client,
            headers,
            "2024/2025",
            "2024-09-09",
            "2025-07-18",
            is_current=True,
        )
        second_session = await _create_session(
            client,
            headers,
            "2025/2026",
            "2025-09-08",
            "2026-07-17",
            is_current=True,
        )

        refreshed_first = await client.get(
            f"/api/v1/structure/sessions/{first_session['id']}",
            headers=headers,
        )
        assert refreshed_first.status_code == 200
        assert refreshed_first.json()["data"]["is_current"] is False
        assert second_session["is_current"] is True

        first_term = await client.post(
            f"/api/v1/structure/sessions/{first_session['id']}/terms",
            json={
                "name": "First Term",
                "term_order": 1,
                "start_date": "2024-09-09",
                "end_date": "2024-12-13",
                "is_current": True,
            },
            headers=headers,
        )
        assert first_term.status_code == 201, first_term.text

        second_term = await client.post(
            f"/api/v1/structure/sessions/{first_session['id']}/terms",
            json={
                "name": "Second Term",
                "term_order": 2,
                "start_date": "2025-01-06",
                "end_date": "2025-04-04",
                "is_current": True,
            },
            headers=headers,
        )
        assert second_term.status_code == 201, second_term.text
        second_term_id = second_term.json()["data"]["id"]

        junior_level = await _create_level(
            client,
            headers,
            "JSS 1",
            "JSS1",
            1,
            "JUNIOR_SECONDARY",
        )
        senior_level = await _create_level(
            client,
            headers,
            "SS 1",
            "SS1",
            4,
            "SENIOR_SECONDARY",
        )
        science = await _create_department(client, headers, "Science", "SCI")
        arm = await _create_arm(client, headers, "O")

        junior_group = await _create_class_group(
            client,
            headers,
            session_id=first_session["id"],
            level_id=junior_level["id"],
            arm_id=arm["id"],
        )
        assert junior_group["display_name"] == "JSS1 O"

        senior_group = await _create_class_group(
            client,
            headers,
            session_id=first_session["id"],
            level_id=senior_level["id"],
            department_id=science["id"],
            arm_id=arm["id"],
        )
        assert senior_group["display_name"] == "SS1 Science O"

        duplicate = await client.post(
            "/api/v1/structure/class-groups",
            json={
                "academic_session_id": first_session["id"],
                "academic_level_id": senior_level["id"],
                "department_id": science["id"],
                "class_arm_id": arm["id"],
            },
            headers=headers,
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "CLASS_GROUP_TAKEN"

        listed = await client.get(
            f"/api/v1/structure/class-groups?session_id={first_session['id']}&page=1&page_size=1",
            headers=headers,
        )
        assert listed.status_code == 200, listed.text
        body = listed.json()["data"]
        assert len(body["items"]) == 1
        assert body["meta"] == {
            "page": 1,
            "page_size": 1,
            "total": 2,
            "total_pages": 2,
        }

        current_term_retire = await client.delete(
            f"/api/v1/structure/terms/{second_term_id}",
            headers=headers,
        )
        assert current_term_retire.status_code == 422

        current_session_retire = await client.delete(
            f"/api/v1/structure/sessions/{second_session['id']}",
            headers=headers,
        )
        assert current_session_retire.status_code == 422

        retire_first_session = await client.delete(
            f"/api/v1/structure/sessions/{first_session['id']}",
            headers=headers,
        )
        assert retire_first_session.status_code == 200, retire_first_session.text
        missing_session = await client.get(
            f"/api/v1/structure/sessions/{first_session['id']}",
            headers=headers,
        )
        assert missing_session.status_code == 404

        retire_level = await client.delete(
            f"/api/v1/structure/levels/{junior_level['id']}",
            headers=headers,
        )
        assert retire_level.status_code == 200, retire_level.text

        reused_level = await _create_level(
            client,
            headers,
            "JSS 1",
            "JSS1",
            1,
            "JUNIOR_SECONDARY",
        )
        assert reused_level["id"] != junior_level["id"]


@pytest.mark.asyncio
async def test_structure_tenant_isolation_and_permission_denial():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        suffix = uuid.uuid4().hex[:8]
        school_id, token = await _create_school_and_admin(client, suffix)
        headers = {"Authorization": f"Bearer {token}"}
        session = await _create_session(
            client,
            headers,
            "2024/2025",
            "2024-09-09",
            "2025-07-18",
        )

        _, other_token = await _create_school_and_admin(client, f"other{suffix}")
        other_headers = {"Authorization": f"Bearer {other_token}"}
        cross_tenant = await client.get(
            f"/api/v1/structure/sessions/{session['id']}",
            headers=other_headers,
        )
        assert cross_tenant.status_code == 404
        assert cross_tenant.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        teacher_email = await _create_teacher(school_id, suffix)
        login = await client.post(
            "/api/v1/identity/login",
            json={"email": teacher_email, "password": "TeacherSecurePassword123!"},
        )
        assert login.status_code == 200, login.text
        teacher_headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

        forbidden = await client.post(
            "/api/v1/structure/sessions",
            json={
                "name": "Teacher Session",
                "start_date": "2026-09-07",
                "end_date": "2027-07-16",
            },
            headers=teacher_headers,
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"]["code"] == "INSUFFICIENT_PERMISSIONS"
        assert "permission" in forbidden.json()["error"]["message"].lower()


@pytest.mark.asyncio
async def test_session_auto_terms_teacher_cohort_rollover_and_class_arm_promotion():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        suffix = uuid.uuid4().hex[:8]
        school_id, token = await _create_school_and_admin(client, suffix)
        headers = {"Authorization": f"Bearer {token}"}

        # 1. Create session with Nigerian 3-term auto-creation
        s1_res = await client.post(
            "/api/v1/structure/sessions",
            json={
                "name": "2025/2026",
                "start_date": "2025-09-15",
                "end_date": "2026-07-24",
                "is_current": True,
                "auto_create_terms": True,
            },
            headers=headers,
        )
        assert s1_res.status_code == 201, s1_res.text
        s1 = s1_res.json()["data"]

        terms_res = await client.get(
            f"/api/v1/structure/sessions/{s1['id']}/terms",
            headers=headers,
        )
        assert terms_res.status_code == 200, terms_res.text
        terms = terms_res.json()["data"]["items"]
        assert [t["name"] for t in terms] == ["First Term", "Second Term", "Third Term"]
        assert sum(1 for t in terms if t["is_current"]) == 1

        # 2. Setup levels (JSS1 -> JSS2), arm A, teacher, and class groups
        lvl1 = await _create_level(client, headers, "JSS 1", "JSS1", 1, "JUNIOR_SECONDARY")
        lvl2 = await _create_level(client, headers, "JSS 2", "JSS2", 2, "JUNIOR_SECONDARY")
        arm_res = await client.post(
            "/api/v1/structure/arms",
            json={"name": "A", "display_order": 1},
            headers=headers,
        )
        assert arm_res.status_code == 201, arm_res.text
        arm_id = arm_res.json()["data"]["id"]

        teacher_email = await _create_teacher(school_id, suffix)
        async with async_session_factory() as db_session:
            from sqlalchemy import select

            teacher = (
                await db_session.execute(select(User).where(User.email == teacher_email))
            ).scalar_one()
            teacher_id = str(teacher.id)

        cg1_res = await client.post(
            "/api/v1/structure/class-groups",
            json={
                "academic_session_id": s1["id"],
                "academic_level_id": lvl1["id"],
                "class_arm_id": arm_id,
                "class_teacher_id": teacher_id,
                "display_name": "JSS 1 A",
            },
            headers=headers,
        )
        assert cg1_res.status_code == 201, cg1_res.text
        cg1 = cg1_res.json()["data"]

        cg2_res = await client.post(
            "/api/v1/structure/class-groups",
            json={
                "academic_session_id": s1["id"],
                "academic_level_id": lvl2["id"],
                "class_arm_id": arm_id,
                "display_name": "JSS 2 A",
            },
            headers=headers,
        )
        assert cg2_res.status_code == 201, cg2_res.text

        cg2 = cg2_res.json()["data"]

        # Subjects: compulsory English + elective Data Processing
        comp_subj = (
            await client.post(
                "/api/v1/subjects",
                json={"name": "English Language", "code": f"ENG-{suffix}", "is_elective": False},
                headers=headers,
            )
        ).json()["data"]
        elec_subj = (
            await client.post(
                "/api/v1/subjects",
                json={"name": "Data Processing", "code": f"DPR-{suffix}", "is_elective": True},
                headers=headers,
            )
        ).json()["data"]

        cg1_elective_cs_id: str | None = None
        for lvl, cg in ((lvl1, cg1), (lvl2, cg2)):
            for subj in (comp_subj, elec_subj):
                off_res = await client.post(
                    "/api/v1/subjects/offerings",
                    json={
                        "subject_id": subj["id"],
                        "academic_session_id": s1["id"],
                        "academic_level_id": lvl["id"],
                    },
                    headers=headers,
                )
                assert off_res.status_code == 201, off_res.text
                cs_res = await client.post(
                    "/api/v1/class-subjects",
                    json={
                        "subject_offering_id": off_res.json()["data"]["id"],
                        "class_group_id": cg["id"],
                    },
                    headers=headers,
                )
                assert cs_res.status_code == 201, cs_res.text
                if cg["id"] == cg1["id"] and subj["id"] == elec_subj["id"]:
                    cg1_elective_cs_id = cs_res.json()["data"]["id"]
        assert cg1_elective_cs_id is not None

        # Enroll two students in JSS 1 A and register elective for student 1
        st1_res = await client.post(
            "/api/v1/students",
            json={
                "admission_number": f"ADM-{suffix}-01",
                "first_name": "Chinedu",
                "last_name": "Okafor",
                "date_of_birth": "2012-01-15",
                "gender": "MALE",
                "guardian_name": "Mr Okafor",
                "guardian_email": f"g1.{suffix}@olivet-test.edu.ng",
                "guardian_phone": "08031234561",
                "enrollment_date": "2025-09-15",
            },
            headers=headers,
        )
        assert st1_res.status_code == 201, st1_res.text
        st1 = st1_res.json()["data"]

        st2_res = await client.post(
            "/api/v1/students",
            json={
                "admission_number": f"ADM-{suffix}-02",
                "first_name": "Amina",
                "last_name": "Bello",
                "date_of_birth": "2012-03-10",
                "gender": "FEMALE",
                "guardian_name": "Mrs Bello",
                "guardian_email": f"g2.{suffix}@olivet-test.edu.ng",
                "guardian_phone": "08031234562",
                "enrollment_date": "2025-09-15",
            },
            headers=headers,
        )
        assert st2_res.status_code == 201, st2_res.text
        st2 = st2_res.json()["data"]

        enr1_res = await client.post(
            f"/api/v1/students/{st1['id']}/enrollments",
            json={
                "academic_session_id": s1["id"],
                "class_group_id": cg1["id"],
            },
            headers=headers,
        )
        assert enr1_res.status_code == 201, enr1_res.text
        enr1_id = enr1_res.json()["data"]["id"]

        enr2_res = await client.post(
            f"/api/v1/students/{st2['id']}/enrollments",
            json={
                "academic_session_id": s1["id"],
                "class_group_id": cg1["id"],
            },
            headers=headers,
        )
        assert enr2_res.status_code == 201, enr2_res.text
        enr2_id = enr2_res.json()["data"]["id"]

        reg_res = await client.put(
            f"/api/v1/enrollments/{enr1_id}/electives",
            json={
                "class_subject_ids": [cg1_elective_cs_id],
            },
            headers=headers,
        )
        assert reg_res.status_code == 200, reg_res.text

        # 3. Create next session & rollover with ADVANCE_WITH_COHORT
        s2 = (
            await client.post(
                "/api/v1/structure/sessions",
                json={
                    "name": "2026/2027",
                    "start_date": "2026-09-14",
                    "end_date": "2027-07-23",
                    "auto_create_terms": True,
                },
                headers=headers,
            )
        ).json()["data"]

        roll_res = await client.post(
            f"/api/v1/structure/sessions/{s2['id']}/rollover",
            json={
                "source_session_id": s1["id"],
                "copy_class_groups": True,
                "copy_class_teachers": True,
                "class_teacher_rollover_mode": "ADVANCE_WITH_COHORT",
                "copy_subject_offerings": True,
                "copy_class_subjects": True,
                "copy_subject_teachers": False,
            },
            headers=headers,
        )
        assert roll_res.status_code == 200, roll_res.text

        s2_groups = (
            await client.get(
                f"/api/v1/structure/class-groups?session_id={s2['id']}",
                headers=headers,
            )
        ).json()["data"]["items"]
        s2_jss1 = next(g for g in s2_groups if g["academic_level_id"] == lvl1["id"])
        s2_jss2 = next(g for g in s2_groups if g["academic_level_id"] == lvl2["id"])
        assert s2_jss2["class_teacher_id"] == teacher_id
        assert s2_jss1["class_teacher_id"] is None

        # 4. Unauthorized teacher cannot promote class group; cross-tenant gets 404
        t_login = await client.post(
            "/api/v1/identity/login",
            json={"email": teacher_email, "password": "TeacherSecurePassword123!"},
        )
        t_headers = {"Authorization": f"Bearer {t_login.json()['data']['access_token']}"}
        denied_promote = await client.post(
            f"/api/v1/structure/class-groups/{cg1['id']}/promote",
            json={"target_session_id": s2["id"]},
            headers=t_headers,
        )
        assert denied_promote.status_code == 403

        _, other_token = await _create_school_and_admin(client, f"cross{suffix}")
        cross_promote = await client.post(
            f"/api/v1/structure/class-groups/{cg1['id']}/promote",
            json={"target_session_id": s2["id"]},
            headers={"Authorization": f"Bearer {other_token}"},
        )
        assert cross_promote.status_code == 404

        # 5. Admin promotes JSS 1 A -> JSS 2 A (st1 promoted with elective, st2 repeats)
        promo_res = await client.post(
            f"/api/v1/structure/class-groups/{cg1['id']}/promote",
            json={
                "target_session_id": s2["id"],
                "repeating_student_enrollment_ids": [enr2_id],
                "carry_forward_electives": True,
            },
            headers=headers,
        )
        assert promo_res.status_code == 202, promo_res.text
        promo_job = promo_res.json()["data"]
        assert promo_job["promotion_status"] == "COMPLETED"

        promo_status_res = await client.get(
            f"/api/v1/structure/class-groups/{cg1['id']}/jobs/{promo_job['task_id']}",
            headers=headers,
        )
        assert promo_status_res.status_code == 200, promo_status_res.text
        promo = promo_status_res.json()["data"]["promotion_summary"]
        assert promo["target_class_group_id"] == s2_jss2["id"]
        assert promo["promoted_count"] == 1
        assert promo["repeated_count"] == 1
        assert promo["compulsory_registrations_created"] == 2
        assert promo["electives_carried_forward"] == 1

        # 6. Assign class teacher + tick subjects they should teach in one call
        cg1_subjects_before = (
            await client.get(
                f"/api/v1/structure/class-groups/{cg1['id']}/subjects",
                headers=headers,
            )
        ).json()["data"]
        eng_cs = next(s for s in cg1_subjects_before if s["subject_id"] == comp_subj["id"])
        dpr_cs = next(s for s in cg1_subjects_before if s["subject_id"] == elec_subj["id"])

        patch_res = await client.patch(
            f"/api/v1/structure/class-groups/{cg1['id']}",
            json={
                "class_teacher_id": teacher_id,
                "assigned_class_subject_ids": [eng_cs["class_subject_id"]],
            },
            headers=headers,
        )
        assert patch_res.status_code == 200, patch_res.text

        cg1_subjects_after = (
            await client.get(
                f"/api/v1/structure/class-groups/{cg1['id']}/subjects",
                headers=headers,
            )
        ).json()["data"]
        eng_after = next(s for s in cg1_subjects_after if s["subject_id"] == comp_subj["id"])
        dpr_after = next(s for s in cg1_subjects_after if s["subject_id"] == elec_subj["id"])
        assert [t["teacher_id"] for t in eng_after["teachers"]] == [teacher_id]
        assert dpr_after["teachers"] == []
        assert dpr_cs["class_subject_id"] != eng_cs["class_subject_id"]
