"""Celery background tasks for School Finances (bulk invoicing & daily late penalties)."""

from __future__ import annotations

import asyncio
from uuid import UUID

from sqlalchemy import select

from app.core.celery_app import celery_app
from app.core.database import (
    async_engine,
    async_session_factory,
    reset_tenant_scope,
    set_tenant_scope,
)
from app.modules.finances.models import SchoolFinanceSettings
from app.modules.finances.services import apply_overdue_penalties_for_school


@celery_app.task(name="app.modules.finances.tasks.dispatch_overdue_fee_penalties")
def dispatch_overdue_fee_penalties() -> dict[str, int]:
    """Beat task: fan out per-school late-penalty jobs while respecting PostgreSQL RLS."""

    async def _run() -> list[str]:
        tokens = set_tenant_scope(None, is_super_admin=True)
        try:
            async with async_session_factory() as db:
                school_ids = (
                    (
                        await db.execute(
                            select(SchoolFinanceSettings.school_id).where(
                                SchoolFinanceSettings.enable_deadline.is_(True),
                                SchoolFinanceSettings.enable_late_penalty.is_(True),
                                SchoolFinanceSettings.deleted_at.is_(None),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                return [str(sid) for sid in school_ids]
        finally:
            reset_tenant_scope(tokens)
            await async_engine.dispose()

    school_ids = asyncio.run(_run())
    for sid in school_ids:
        apply_school_overdue_penalties.delay(sid)
    return {"dispatched": len(school_ids)}


@celery_app.task(name="app.modules.finances.tasks.apply_school_overdue_penalties")
def apply_school_overdue_penalties(school_id: str) -> dict[str, int]:
    """Apply configured overdue late-fee penalties for a single tenant."""

    async def _run() -> int:
        sid = UUID(school_id)
        tokens = set_tenant_scope(sid, is_super_admin=False)
        try:
            async with async_session_factory() as db:
                return await apply_overdue_penalties_for_school(db, sid)
        finally:
            reset_tenant_scope(tokens)
            await async_engine.dispose()

    applied = asyncio.run(_run())
    return {"applied": applied}
