"""Tests for School Finances & Tuition Management."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.database import async_session_factory, reset_tenant_scope, set_tenant_scope
from app.main import app
from app.modules.finances.gateways import compute_platform_fee_split
from app.modules.finances.services import apply_overdue_penalties_for_school


def test_platform_fee_split_parent_and_school_bearer():
    parent_split = compute_platform_fee_split(
        tuition_amount=Decimal("50000.00"),
        platform_fee_type="PERCENTAGE",
        platform_fee_value=Decimal("1.50"),
        fee_bearer="PARENT",
    )
    assert parent_split.platform_fee_amount == Decimal("750.00")
    assert parent_split.gross_amount == Decimal("50750.00")
    assert parent_split.net_school_amount == Decimal("50000.00")
    assert parent_split.tuition_allocated_amount == Decimal("50000.00")

    school_split = compute_platform_fee_split(
        tuition_amount=Decimal("50000.00"),
        platform_fee_type="FLAT",
        platform_fee_value=Decimal("500.00"),
        fee_bearer="SCHOOL",
    )
    assert school_split.platform_fee_amount == Decimal("500.00")
    assert school_split.gross_amount == Decimal("50000.00")
    assert school_split.net_school_amount == Decimal("49500.00")
    assert school_split.tuition_allocated_amount == Decimal("50000.00")


@pytest.mark.asyncio
async def test_finances_end_to_end_and_tenant_isolation():
    suffix = uuid.uuid4().hex[:8]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. Onboard School A & School B
        r_a = await client.post(
            "/api/v1/identity/schools",
            json={
                "name": f"Fin School A {suffix}",
                "slug": f"fin-school-a-{suffix}",
                "official_code": f"FSA{suffix[:4]}".upper(),
                "state": "Oyo State",
                "city": "Oyo",
                "address": "10 Finance Way, Oyo",
                "country_code": "NG",
                "school_type": "SECONDARY",
                "school_sector": "PRIVATE",
                "admin_first_name": "Ada",
                "admin_last_name": "Bursar",
                "admin_email": f"admin-a-{suffix}@example.com",
                "admin_password": "Password123!",
                "accept_terms": True,
                "terms_version": "2026-12-27",
                "privacy_version": "2026-12-27",
            },
        )
        assert r_a.status_code == 201, r_a.text
        login_a = await client.post(
            "/api/v1/identity/login",
            json={"email": f"admin-a-{suffix}@example.com", "password": "Password123!"},
        )
        assert login_a.status_code == 200, login_a.text
        headers_a = {"Authorization": f"Bearer {login_a.json()['data']['access_token']}"}
        me_a = await client.get("/api/v1/identity/me", headers=headers_a)
        school_a_id = uuid.UUID(me_a.json()["data"]["school_id"])

        r_b = await client.post(
            "/api/v1/identity/schools",
            json={
                "name": f"Fin School B {suffix}",
                "slug": f"fin-school-b-{suffix}",
                "official_code": f"FSB{suffix[:4]}".upper(),
                "state": "Oyo State",
                "city": "Oyo",
                "address": "20 Finance Way, Oyo",
                "country_code": "NG",
                "school_type": "SECONDARY",
                "school_sector": "PRIVATE",
                "admin_first_name": "Bola",
                "admin_last_name": "Admin",
                "admin_email": f"admin-b-{suffix}@example.com",
                "admin_password": "Password123!",
                "accept_terms": True,
                "terms_version": "2026-12-27",
                "privacy_version": "2026-12-27",
            },
        )
        assert r_b.status_code == 201, r_b.text
        login_b = await client.post(
            "/api/v1/identity/login",
            json={"email": f"admin-b-{suffix}@example.com", "password": "Password123!"},
        )
        assert login_b.status_code == 200, login_b.text
        headers_b = {"Authorization": f"Bearer {login_b.json()['data']['access_token']}"}

        # 2. Structure & Term in School A
        apply_resp = await client.post(
            "/api/v1/structure/templates/apply",
            json={
                "template_id": "nigeria_junior_secondary",
                "session_name": f"2026/2027 {suffix}",
                "session_start_date": "2026-09-07",
                "session_end_date": "2027-07-23",
                "include_class_groups": True,
                "arms_per_level": 1,
                "selected_subject_codes": ["ENG", "MTH"],
            },
            headers=headers_a,
        )
        assert apply_resp.status_code == 201, apply_resp.text
        session_id = apply_resp.json()["data"]["academic_session_id"]

        term_resp = await client.post(
            f"/api/v1/structure/sessions/{session_id}/terms",
            json={
                "name": "First Term",
                "term_order": 1,
                "start_date": "2026-09-07",
                "end_date": "2026-12-18",
                "is_current": True,
            },
            headers=headers_a,
        )
        assert term_resp.status_code == 201, term_resp.text
        term_id = term_resp.json()["data"]["id"]

        cgs_resp = await client.get(
            "/api/v1/structure/class-groups",
            params={"academic_session_id": session_id},
            headers=headers_a,
        )
        assert cgs_resp.status_code == 200
        cg_data = cgs_resp.json()["data"]
        cg = (cg_data["items"] if isinstance(cg_data, dict) else cg_data)[0]
        cg_id = cg["id"]
        level_id = cg["academic_level_id"]

        # 3. Register & enroll a student in School A
        stu_resp = await client.post(
            "/api/v1/students",
            json={
                "first_name": "Tunde",
                "last_name": "Bakare",
                "gender": "MALE",
                "date_of_birth": "2014-05-12",
                "admission_number": f"ADM-{suffix}",
                "guardian_name": "Mrs. Bakare",
                "guardian_email": f"parent-{suffix}@example.com",
                "guardian_phone": "+2348012345678",
                "academic_session_id": session_id,
                "class_group_id": cg_id,
                "enrollment_date": "2026-09-07",
            },
            headers=headers_a,
        )
        assert stu_resp.status_code == 201, stu_resp.text
        student_id = stu_resp.json()["data"]["id"]

        # 4. Configure deadline + penalty rules and settlement subaccount
        past_due = (date.today() - timedelta(days=10)).isoformat()
        set_resp = await client.patch(
            "/api/v1/finances/settings",
            json={
                "enable_deadline": True,
                "default_due_date": past_due,
                "default_grace_period_days": 2,
                "enable_late_penalty": True,
                "penalty_type": "FLAT",
                "penalty_value": "2000.00",
                "penalty_frequency": "ONE_TIME",
                "penalty_cap_amount": "5000.00",
                "allow_partial_payments": True,
            },
            headers=headers_a,
        )
        assert set_resp.status_code == 200, set_resp.text

        sub_resp = await client.put(
            "/api/v1/finances/settlement-accounts",
            json={
                "provider": "SANDBOX",
                "bank_name": "GTBank",
                "account_number": "0123456789",
                "account_name": "Fin School A Tuition",
                "subaccount_code": "SUB_TEST_01",
                "platform_fee_type": "PERCENTAGE",
                "platform_fee_value": "1.50",
                "fee_bearer": "PARENT",
            },
            headers=headers_a,
        )
        assert sub_resp.status_code == 200, sub_resp.text

        # 5. Create Fee Item & Schedules (School-wide 30k overridden by Level 45k)
        cats = (await client.get("/api/v1/finances/fee-categories", headers=headers_a)).json()[
            "data"
        ]
        tuition_cat_id = cats[0]["id"]
        fi_resp = await client.post(
            "/api/v1/finances/fee-items",
            json={
                "fee_category_id": tuition_cat_id,
                "name": "Term Tuition",
                "default_amount": "30000.00",
                "is_optional": False,
            },
            headers=headers_a,
        )
        assert fi_resp.status_code == 201, fi_resp.text
        fee_item_id = fi_resp.json()["data"]["id"]

        assert (
            await client.post(
                "/api/v1/finances/fee-schedules",
                json={
                    "academic_term_id": term_id,
                    "fee_item_id": fee_item_id,
                    "target_scope": "SCHOOL_WIDE",
                    "amount": "30000.00",
                },
                headers=headers_a,
            )
        ).status_code == 201
        assert (
            await client.post(
                "/api/v1/finances/fee-schedules",
                json={
                    "academic_term_id": term_id,
                    "fee_item_id": fee_item_id,
                    "target_scope": "ACADEMIC_LEVEL",
                    "academic_level_id": level_id,
                    "amount": "45000.00",
                },
                headers=headers_a,
            )
        ).status_code == 201

        # 6. Bulk generate invoices -> should bill 45,000.00 (level override wins)
        gen_resp = await client.post(
            "/api/v1/finances/invoices/bulk-generate",
            json={"academic_term_id": term_id},
            headers=headers_a,
        )
        assert gen_resp.status_code == 200, gen_resp.text
        invs_page = (
            await client.get(
                "/api/v1/finances/invoices",
                params={"academic_term_id": term_id, "page": 1, "page_size": 25},
                headers=headers_a,
            )
        ).json()["data"]
        assert invs_page["meta"]["total"] == 1
        assert invs_page["meta"]["total_pages"] == 1
        invs = invs_page["items"]
        assert len(invs) == 1
        assert Decimal(invs[0]["total_due"]) == Decimal("45000.00")
        assert invs[0]["is_overdue"] is True
        inv_id = invs[0]["id"]

        # 7. Anytime mid-term fee creation with immediate billing (+5,000 Excursion)
        any_resp = await client.post(
            "/api/v1/finances/fee-items/anytime",
            json={
                "academic_term_id": term_id,
                "name": "Science Excursion",
                "amount": "5000.00",
                "is_optional": False,
                "target_scope": "ACADEMIC_LEVEL",
                "academic_level_id": level_id,
                "apply_immediately": True,
            },
            headers=headers_a,
        )
        assert any_resp.status_code == 201, any_resp.text
        sched_id = any_resp.json()["data"]["details"]["fee_schedule_id"]

        # Idempotent re-apply should skip already billed student
        reapply = await client.post(
            f"/api/v1/finances/fee-schedules/{sched_id}/apply",
            json={},
            headers=headers_a,
        )
        assert reapply.status_code == 200
        assert reapply.json()["data"]["details"]["billed"] == 0

        # 8. Trigger overdue penalty job -> adds +2,000 (total now 52,000)
        tokens = set_tenant_scope(school_a_id, is_super_admin=False)
        try:
            async with async_session_factory() as db:
                penalized = await apply_overdue_penalties_for_school(db, school_a_id)
                assert penalized == 1
                # Second run must be idempotent
                assert await apply_overdue_penalties_for_school(db, school_a_id) == 0
        finally:
            reset_tenant_scope(tokens)

        ledger_resp = (
            await client.get(f"/api/v1/finances/students/{student_id}/ledger", headers=headers_a)
        ).json()["data"]
        assert Decimal(ledger_resp["total_outstanding"]) == Decimal("52000.00")

        # Waive the penalty -> drops back to 50,000.00
        penalty_adj_id = ledger_resp["invoices"][0]["adjustments"][0]["id"]
        waive_resp = await client.post(
            f"/api/v1/finances/adjustments/{penalty_adj_id}/waive",
            json={"reason": "Parent notified bursar early", "suppress_future_penalties": True},
            headers=headers_a,
        )
        assert waive_resp.status_code == 200, waive_resp.text
        assert Decimal(waive_resp.json()["data"]["balance_due"]) == Decimal("50000.00")

        # 9. Record partial manual payment (20,000) + receipt + void
        pay1 = await client.post(
            "/api/v1/finances/payments",
            json={
                "student_id": student_id,
                "amount": "20000.00",
                "channel": "BANK_TRANSFER",
                "bank_reference": "TRF-001",
                "idempotency_key": f"idem-{suffix}",
            },
            headers=headers_a,
        )
        assert pay1.status_code == 201, pay1.text
        pay1_id = pay1.json()["data"]["id"]

        rcp = await client.get(f"/api/v1/finances/payments/{pay1_id}/receipt", headers=headers_a)
        assert rcp.status_code == 200
        assert Decimal(rcp.json()["data"]["total_outstanding_balance"]) == Decimal("30000.00")

        # 10. Public /pay lookup & SANDBOX online checkout for remaining 30,000
        pub_lookup = await client.post(
            "/api/v1/finances/pay/lookup",
            json={"admission_number": f"ADM-{suffix}", "date_of_birth": "2014-05-12"},
        )
        assert pub_lookup.status_code == 200, pub_lookup.text
        tok = pub_lookup.json()["data"]["checkout_token"]

        pub_init = await client.post(
            "/api/v1/finances/pay/initialize",
            json={"token": tok, "amount": "30000.00", "provider": "SANDBOX"},
        )
        assert pub_init.status_code == 200, pub_init.text
        gw_ref = pub_init.json()["data"]["gateway_reference"]
        assert Decimal(pub_init.json()["data"]["platform_fee_amount"]) == Decimal("450.00")
        assert Decimal(pub_init.json()["data"]["gross_amount"]) == Decimal("30450.00")

        verify_resp = await client.post(f"/api/v1/finances/pay/verify/{gw_ref}")
        assert verify_resp.status_code == 200, verify_resp.text
        assert Decimal(verify_resp.json()["data"]["total_outstanding_balance"]) == Decimal("0.00")

        # Void first manual payment -> balance returns to 20,000.00
        void_resp = await client.post(
            f"/api/v1/finances/payments/{pay1_id}/void",
            json={"reason": "Duplicate bank alert"},
            headers=headers_a,
        )
        assert void_resp.status_code == 200
        ledger_after = (
            await client.get(f"/api/v1/finances/students/{student_id}/ledger", headers=headers_a)
        ).json()["data"]
        assert Decimal(ledger_after["total_outstanding"]) == Decimal("20000.00")

        # 11. Cross-tenant isolation: School B cannot read School A's student ledger or invoice
        cross_ledger = await client.get(
            f"/api/v1/finances/students/{student_id}/ledger", headers=headers_b
        )
        assert cross_ledger.status_code == 404
        cross_item = await client.post(
            f"/api/v1/finances/invoices/{inv_id}/items",
            json={"description": "Hack", "quantity": 1, "unit_amount": "100.00"},
            headers=headers_b,
        )
        assert cross_item.status_code == 404
