import hashlib
import hmac
import json
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import async_session_factory, reset_tenant_scope, set_tenant_scope
from app.main import app
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicSession,
    AcademicTerm,
    ClassArm,
    ClassGroup,
)
from app.modules.computation.models import TermReportCard
from app.modules.distribution.models import ResultAccessToken, ResultEmailDelivery
from app.modules.distribution.scheduling_services import (
    claim_due_result_email_schedules,
    execute_result_email_schedule_async,
)
from app.modules.identity.seed import seed_system_permissions
from app.modules.students.models import Student, StudentEnrollment


@pytest.fixture(autouse=True)
async def seed_permissions_fixture():
    async with async_session_factory() as session:
        await seed_system_permissions(session)


async def _setup_published_term_with_students(client: AsyncClient) -> dict:
    uid = uuid.uuid4().hex[:6]
    email = f"sched.admin.{uid}@olivet-test.edu.ng"
    password = "ScheduleAdminPassword123!"
    school_resp = await client.post(
        "/api/v1/identity/schools",
        json={
            "name": f"Schedule School {uid}",
            "slug": f"sched-school-{uid}",
            "official_code": f"SCH-{uid.upper()}",
            "state": "Oyo State",
            "city": "Oyo",
            "address": "12 Schedule Way, Oyo",
            "country_code": "NG",
            "admin_email": email,
            "admin_first_name": "Tunde",
            "admin_last_name": "Bakare",
            "admin_password": password,
            "accept_terms": True,
        },
    )
    assert school_resp.status_code == 201, school_resp.text
    school_id = uuid.UUID(school_resp.json()["data"]["id"])

    login_resp = await client.post(
        "/api/v1/identity/login",
        json={"email": email, "password": password, "accept_terms": True},
    )
    headers = {"Authorization": f"Bearer {login_resp.json()['data']['access_token']}"}

    tenant_tokens = set_tenant_scope(school_id)
    try:
        async with async_session_factory() as db:
            acad_session = AcademicSession(
                school_id=school_id,
                name="2026/2027",
                start_date=date(2026, 9, 1),
                end_date=date(2027, 7, 30),
                is_current=True,
            )
            db.add(acad_session)
            await db.flush()

            term = AcademicTerm(
                school_id=school_id,
                academic_session_id=acad_session.id,
                name="First Term",
                term_order=1,
                start_date=date(2026, 9, 1),
                end_date=date(2026, 12, 18),
                is_current=True,
            )
            level = AcademicLevel(
                school_id=school_id,
                name="JSS 1",
                code="JSS1",
                level_order=1,
                category="JUNIOR_SECONDARY",
            )
            arm = ClassArm(school_id=school_id, name="O")
            db.add_all([term, level, arm])
            await db.flush()

            cg = ClassGroup(
                school_id=school_id,
                academic_session_id=acad_session.id,
                academic_level_id=level.id,
                class_arm_id=arm.id,
                display_name="JSS 1 O",
            )
            db.add(cg)
            await db.flush()

            # Student 1: cleared with email
            s1 = Student(
                school_id=school_id,
                admission_number=f"ADM-{uid}-1",
                first_name="Amina",
                last_name="Bello",
                gender="F",
                date_of_birth=date(2013, 5, 10),
                enrollment_date=date(2026, 9, 1),
                guardian_name="Mrs. Bello",
                guardian_phone="08012345671",
                guardian_email=f"bello.{uid}@example.com",
            )
            # Student 2: initially on fee hold with email
            s2 = Student(
                school_id=school_id,
                admission_number=f"ADM-{uid}-2",
                first_name="Chinedu",
                last_name="Okafor",
                gender="M",
                date_of_birth=date(2013, 8, 22),
                enrollment_date=date(2026, 9, 1),
                guardian_name="Mr. Okafor",
                guardian_phone="08012345672",
                guardian_email=f"okafor.{uid}@example.com",
            )
            # Student 3: cleared without guardian email
            s3 = Student(
                school_id=school_id,
                admission_number=f"ADM-{uid}-3",
                first_name="Zainab",
                last_name="Musa",
                gender="F",
                date_of_birth=date(2013, 2, 14),
                enrollment_date=date(2026, 9, 1),
                guardian_name="Mr. Musa",
                guardian_phone="08012345673",
                guardian_email="",
            )
            db.add_all([s1, s2, s3])
            await db.flush()

            enr_ids = []
            rc_ids = []
            for idx, (stu, held) in enumerate([(s1, False), (s2, True), (s3, False)], start=1):
                enr = StudentEnrollment(
                    school_id=school_id,
                    student_id=stu.id,
                    academic_session_id=acad_session.id,
                    class_group_id=cg.id,
                )
                db.add(enr)
                await db.flush()
                rc = TermReportCard(
                    school_id=school_id,
                    student_enrollment_id=enr.id,
                    academic_term_id=term.id,
                    total_marks_obtained=Decimal("450.00"),
                    total_obtainable_marks=Decimal("600.00"),
                    overall_percentage=Decimal("75.00"),
                    class_position=idx,
                    total_students_in_arm=3,
                    promotion_decision="PROMOTED",
                    publication_status="PUBLISHED",
                    is_withheld=held,
                    withheld_reason="School fees pending" if held else None,
                    frozen_config_snapshot={"grading": []},
                )
                db.add(rc)
                await db.flush()
                enr_ids.append(enr.id)
                rc_ids.append(rc.id)

            await db.commit()
            return {
                "school_id": school_id,
                "term_id": term.id,
                "headers": headers,
                "enr_ids": enr_ids,
                "rc_ids": rc_ids,
                "s1_email": s1.guardian_email,
                "s2_email": s2.guardian_email,
            }
    finally:
        reset_tenant_scope(tenant_tokens)


@pytest.mark.asyncio
async def test_schedule_reschedule_cancel_and_cross_tenant_isolation(monkeypatch):
    monkeypatch.setattr(get_settings(), "RESULT_EMAIL_DISPATCH_ENABLED", True)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ctx_a = await _setup_published_term_with_students(client)
        ctx_b = await _setup_published_term_with_students(client)
        term_id = str(ctx_a["term_id"])

        # Overview reflects exact audience breakdown: 1 unsent cleared, 1 withheld, 1 missing email
        ov_resp = await client.get(
            "/api/v1/publication/result-email-schedules",
            params={"academic_term_id": term_id},
            headers=ctx_a["headers"],
        )
        assert ov_resp.status_code == 200, ov_resp.text
        audience = ov_resp.json()["data"]["audience"]
        assert audience["total_published"] == 3
        assert audience["unsent_cleared_with_email"] == 1
        assert audience["withheld_count"] == 1
        assert audience["missing_email_count"] == 1

        # Reject past scheduled_for
        past_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx_a["headers"],
            json={
                "academic_term_id": term_id,
                "send_mode": "scheduled",
                "scheduled_for": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
            },
        )
        assert past_resp.status_code == 422

        # Create scheduled send
        future_1 = (datetime.now(UTC) + timedelta(hours=3)).isoformat()
        create_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx_a["headers"],
            json={
                "academic_term_id": term_id,
                "send_mode": "scheduled",
                "target_mode": "unsent_cleared",
                "scheduled_for": future_1,
            },
        )
        assert create_resp.status_code == 202, create_resp.text
        sched_id = create_resp.json()["data"]["active_schedule"]["id"]

        # Duplicate active schedule rejected with 409
        dup_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx_a["headers"],
            json={
                "academic_term_id": term_id,
                "send_mode": "scheduled",
                "scheduled_for": future_1,
            },
        )
        assert dup_resp.status_code == 409

        # Cross-tenant reschedule/cancel rejected
        cross_patch = await client.patch(
            f"/api/v1/publication/result-email-schedules/{sched_id}",
            headers=ctx_b["headers"],
            json={"scheduled_for": (datetime.now(UTC) + timedelta(hours=5)).isoformat()},
        )
        assert cross_patch.status_code == 404

        # Reschedule
        future_2 = (datetime.now(UTC) + timedelta(hours=6)).isoformat()
        patch_resp = await client.patch(
            f"/api/v1/publication/result-email-schedules/{sched_id}",
            headers=ctx_a["headers"],
            json={"scheduled_for": future_2},
        )
        assert patch_resp.status_code == 200

        # Cancel
        del_resp = await client.delete(
            f"/api/v1/publication/result-email-schedules/{sched_id}",
            headers=ctx_a["headers"],
        )
        assert del_resp.status_code == 200
        assert del_resp.json()["data"]["active_schedule"] is None
        assert del_resp.json()["data"]["latest_schedule"]["status"] == "CANCELLED"


@pytest.mark.asyncio
async def test_execution_retry_newly_cleared_and_senviok_webhook(monkeypatch):
    monkeypatch.setattr(get_settings(), "RESULT_EMAIL_DISPATCH_ENABLED", True)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ctx = await _setup_published_term_with_students(client)
        school_id = ctx["school_id"]
        term_id = ctx["term_id"]

        sent_calls: list[str] = []

        def fake_send_sync(*, to_email: str, **_kwargs) -> str:
            sent_calls.append(to_email)
            return f"msg_{uuid.uuid4().hex[:10]}"

        monkeypatch.setattr(
            "app.modules.distribution.scheduling_services.mail_client.send_sync", fake_send_sync
        )
        monkeypatch.setattr(
            "app.modules.distribution.tasks.execute_result_email_schedule.delay", lambda *a: None
        )

        # 1. Trigger immediate send for S1 (S2 is held, S3 has no email)
        create_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx["headers"],
            json={
                "academic_term_id": str(term_id),
                "send_mode": "immediate",
                "target_mode": "unsent_cleared",
            },
        )
        assert create_resp.status_code == 202
        sched_1_id = uuid.UUID(create_resp.json()["data"]["active_schedule"]["id"])

        tenant_tokens = set_tenant_scope(school_id)
        try:
            async with async_session_factory() as db:
                res_1 = await execute_result_email_schedule_async(
                    db, schedule_id=sched_1_id, school_id=school_id
                )
                assert res_1["status"] == "COMPLETED"
                assert res_1["sent_count"] == 1
                assert sent_calls == [ctx["s1_email"]]

                # Verify ResultAccessToken was minted and persisted for S1
                tokens_s1 = (
                    (
                        await db.execute(
                            select(ResultAccessToken).where(
                                ResultAccessToken.term_report_card_id == ctx["rc_ids"][0]
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(tokens_s1) == 1

                # Fetch S1's provider_message_id for webhook test
                deliv_s1 = (
                    await db.execute(
                        select(ResultEmailDelivery).where(
                            ResultEmailDelivery.student_enrollment_id == ctx["enr_ids"][0]
                        )
                    )
                ).scalar_one()
                s1_msg_id = deliv_s1.provider_message_id
                assert s1_msg_id
        finally:
            reset_tenant_scope(tenant_tokens)

        # 2. Simulate Senviok webhook: message.delivered for S1
        settings = get_settings()
        monkeypatch.setattr(settings, "SENVIOK_WEBHOOK_SECRET", "whsec_test_secret_123")
        wh_body = json.dumps(
            {
                "event": "message.delivered",
                "messageId": s1_msg_id,
                "to": ctx["s1_email"],
                "channel": "email",
            }
        ).encode("utf-8")
        bad_wh = await client.post(
            "/api/v1/webhooks/senviok",
            content=wh_body,
            headers={"svk-signature": "invalid", "Content-Type": "application/json"},
        )
        assert bad_wh.status_code == 401

        sig = hmac.new(b"whsec_test_secret_123", wh_body, hashlib.sha256).hexdigest()
        good_wh = await client.post(
            "/api/v1/webhooks/senviok",
            content=wh_body,
            headers={
                "svk-signature": sig,
                "svk-event-id": f"evt_{uuid.uuid4().hex[:8]}",
                "Content-Type": "application/json",
            },
        )
        assert good_wh.status_code == 200
        assert good_wh.json()["data"]["updated"] is True

        # 3. Clear S2's fee hold -> S1 is DELIVERED, so only S2 shows up as unsent_cleared!
        tenant_tokens = set_tenant_scope(school_id)
        try:
            async with async_session_factory() as db:
                rc_s2 = (
                    await db.execute(
                        select(TermReportCard).where(TermReportCard.id == ctx["rc_ids"][1])
                    )
                ).scalar_one()
                rc_s2.is_withheld = False
                await db.commit()
        finally:
            reset_tenant_scope(tenant_tokens)

        ov_after = await client.get(
            "/api/v1/publication/result-email-schedules",
            params={"academic_term_id": str(term_id)},
            headers=ctx["headers"],
        )
        aud_after = ov_after.json()["data"]["audience"]
        assert aud_after["already_sent_or_delivered"] == 1
        assert aud_after["unsent_cleared_with_email"] == 1

        # 4. Schedule send for newly cleared S2, fail first attempt, then retry_failed -> never re-sends S1!
        sent_calls.clear()

        def fail_once(*, to_email: str, **_kwargs) -> str:
            raise RuntimeError("SMTP timeout")

        monkeypatch.setattr(
            "app.modules.distribution.scheduling_services.mail_client.send_sync", fail_once
        )

        due_time = (datetime.now(UTC) + timedelta(minutes=2)).isoformat()
        sched_2_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx["headers"],
            json={
                "academic_term_id": str(term_id),
                "send_mode": "scheduled",
                "target_mode": "unsent_cleared",
                "scheduled_for": due_time,
            },
        )
        assert sched_2_resp.status_code == 202
        sched_2_id = uuid.UUID(sched_2_resp.json()["data"]["active_schedule"]["id"])

        # Send now (simulating Beat/manual flush) -> fails on S2, S1 untouched
        await client.post(
            f"/api/v1/publication/result-email-schedules/{sched_2_id}/send-now",
            headers=ctx["headers"],
        )

        tenant_tokens = set_tenant_scope(school_id)
        try:
            async with async_session_factory() as db:
                res_2 = await execute_result_email_schedule_async(
                    db, schedule_id=sched_2_id, school_id=school_id
                )
                assert res_2["status"] == "FAILED"
                assert res_2["failed_count"] == 1
        finally:
            reset_tenant_scope(tenant_tokens)

        # Retry failed -> succeeds on S2, S1 NEVER emailed twice
        monkeypatch.setattr(
            "app.modules.distribution.scheduling_services.mail_client.send_sync", fake_send_sync
        )
        retry_resp = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx["headers"],
            json={
                "academic_term_id": str(term_id),
                "send_mode": "immediate",
                "target_mode": "retry_failed",
            },
        )
        assert retry_resp.status_code == 202
        sched_3_id = uuid.UUID(retry_resp.json()["data"]["active_schedule"]["id"])

        tenant_tokens = set_tenant_scope(school_id)
        try:
            async with async_session_factory() as db:
                res_3 = await execute_result_email_schedule_async(
                    db, schedule_id=sched_3_id, school_id=school_id
                )
                assert res_3["status"] == "COMPLETED"
                assert res_3["sent_count"] == 1
                assert sent_calls == [ctx["s2_email"]]
        finally:
            reset_tenant_scope(tenant_tokens)

        # Confirm Beat claim_due_result_email_schedules runs cleanly with super_admin scope
        super_tokens = set_tenant_scope(None, is_super_admin=True)
        try:
            async with async_session_factory() as db:
                claimed = await claim_due_result_email_schedules(db, limit=10)
                assert isinstance(claimed, list)
        finally:
            reset_tenant_scope(super_tokens)


@pytest.mark.asyncio
async def test_result_links_csv_export_endpoint_and_cross_tenant_denial(monkeypatch):
    monkeypatch.setattr(get_settings(), "RESULT_EMAIL_DISPATCH_ENABLED", False)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        ctx_a = await _setup_published_term_with_students(client)
        ctx_b = await _setup_published_term_with_students(client)
        term_a = str(ctx_a["term_id"])

        # Email dispatch must be gated (403) when RESULT_EMAIL_DISPATCH_ENABLED is False
        gated_schedule = await client.post(
            "/api/v1/publication/result-email-schedules",
            headers=ctx_a["headers"],
            json={"academic_term_id": term_a, "send_mode": "immediate"},
        )
        assert gated_schedule.status_code == 403

        gated_notify = await client.post(
            "/api/v1/publication/notify-term",
            headers=ctx_a["headers"],
            json={
                "academic_term_id": term_a,
                "result_links": [
                    {"student_enrollment_id": str(ctx_a["enr_ids"][0]), "token": "dummy"}
                ],
            },
        )
        assert gated_notify.status_code == 403

        # Overview reports email_dispatch_enabled=False so UI disables Send Result Emails
        ov_gated = await client.get(
            "/api/v1/publication/result-email-schedules",
            params={"academic_term_id": term_a},
            headers=ctx_a["headers"],
        )
        assert ov_gated.status_code == 200
        assert ov_gated.json()["data"]["email_dispatch_enabled"] is False

        # Cross-tenant export must be rejected
        cross_resp = await client.post(
            "/api/v1/publication/result-links-export",
            params={"academic_term_id": term_a},
            headers=ctx_b["headers"],
        )
        assert cross_resp.status_code == 404

        export_resp = await client.post(
            "/api/v1/publication/result-links-export",
            params={"academic_term_id": term_a},
            headers=ctx_a["headers"],
        )
        assert export_resp.status_code == 200, export_resp.text
        assert export_resp.headers["content-type"].startswith("text/csv")
        assert export_resp.headers.get("cache-control") == "no-store"

        lines = export_resp.text.strip().splitlines()
        assert (
            lines[0]
            == "Student Name,Admission Number,Class Arm,Guardian Email,Verification Token,Verification Link,Expires At"
        )
        # S1 and S3 are cleared (S2 is withheld), so 2 data rows + 1 header row
        assert len(lines) == 3
        assert "Chinedu" not in export_resp.text
        assert "student_enrollment_id" not in lines[0]
