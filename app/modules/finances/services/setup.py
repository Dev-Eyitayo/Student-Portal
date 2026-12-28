"""Settings, settlement accounts, fee categories, fee items, and fee schedules."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import (
    ConflictException,
    ResourceNotFoundException,
    ValidationException,
)
from app.modules.academic_structure.models import (
    AcademicLevel,
    AcademicTerm,
    ClassGroup,
    Department,
)
from app.modules.audit.services import AuditContext, record_audit_log
from app.modules.finances.gateways import (
    quantize_money,
)
from app.modules.finances.models import (
    FeeCategory,
    FeeItem,
    FeeSchedule,
    SchoolFinanceSettings,
    SchoolSettlementAccount,
)
from app.modules.finances.schemas import (
    FeeCategoryCreateRequest,
    FeeItemCreateRequest,
    FeeScheduleCloneRequest,
    FeeScheduleCreateRequest,
    FeeScheduleResponse,
    FeeScheduleUpdateRequest,
    SchoolFinanceSettingsUpdateRequest,
    SettlementAccountUpsertRequest,
)
from app.modules.finances.services.helpers import (
    _ensure_default_categories,
    _get_or_create_finance_settings,
    _now_utc,
    _slug_code,
)


async def get_finance_settings(db: AsyncSession, school_id: UUID) -> SchoolFinanceSettings:
    row = await _get_or_create_finance_settings(db, school_id)
    await db.commit()
    await db.refresh(row)
    return row


async def update_finance_settings(
    db: AsyncSession,
    school_id: UUID,
    req: SchoolFinanceSettingsUpdateRequest,
    audit: AuditContext,
) -> SchoolFinanceSettings:
    row = await _get_or_create_finance_settings(db, school_id)
    data = req.model_dump(exclude_unset=True)
    for k, v in data.items():
        setattr(row, k, v)
    if not row.enable_deadline:
        row.enable_late_penalty = False
    record_audit_log(
        db,
        audit,
        action="FINANCE_SETTINGS_UPDATED",
        resource_type="SchoolFinanceSettings",
        resource_id=row.id,
        diff_payload={"after": {k: str(v) for k, v in data.items()}},
    )
    await db.commit()
    await db.refresh(row)
    return row


async def list_settlement_accounts(
    db: AsyncSession, school_id: UUID
) -> list[SchoolSettlementAccount]:
    return list(
        (
            await db.execute(
                select(SchoolSettlementAccount)
                .where(
                    SchoolSettlementAccount.school_id == school_id,
                    SchoolSettlementAccount.deleted_at.is_(None),
                )
                .order_by(SchoolSettlementAccount.created_at.desc())
            )
        )
        .scalars()
        .all()
    )


async def upsert_settlement_account(
    db: AsyncSession,
    school_id: UUID,
    req: SettlementAccountUpsertRequest,
    audit: AuditContext,
) -> SchoolSettlementAccount:
    provider = req.provider.strip().upper()
    existing = await db.scalar(
        select(SchoolSettlementAccount).where(
            SchoolSettlementAccount.school_id == school_id,
            SchoolSettlementAccount.provider == provider,
            SchoolSettlementAccount.deleted_at.is_(None),
        )
    )
    if existing is None:
        existing = SchoolSettlementAccount(
            school_id=school_id,
            provider=provider,
            bank_name=req.bank_name.strip(),
            bank_code=req.bank_code,
            account_number=req.account_number.strip(),
            account_name=req.account_name.strip(),
            subaccount_code=req.subaccount_code,
            platform_fee_type=req.platform_fee_type,
            platform_fee_value=quantize_money(req.platform_fee_value),
            fee_bearer=req.fee_bearer,
            is_active=True,
        )
        db.add(existing)
    else:
        existing.bank_name = req.bank_name.strip()
        existing.bank_code = req.bank_code
        existing.account_number = req.account_number.strip()
        existing.account_name = req.account_name.strip()
        existing.subaccount_code = req.subaccount_code
        existing.platform_fee_type = req.platform_fee_type
        existing.platform_fee_value = quantize_money(req.platform_fee_value)
        existing.fee_bearer = req.fee_bearer
        existing.is_active = True
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="SETTLEMENT_ACCOUNT_UPSERTED",
        resource_type="SchoolSettlementAccount",
        resource_id=existing.id,
        diff_payload={"provider": provider, "bank_name": existing.bank_name},
    )
    await db.commit()
    await db.refresh(existing)
    return existing


# ---------------------------------------------------------------------------
# Fee Catalog & Schedules
# ---------------------------------------------------------------------------


async def list_fee_categories(db: AsyncSession, school_id: UUID) -> list[FeeCategory]:
    cats = await _ensure_default_categories(db, school_id)
    await db.commit()
    return cats


async def create_fee_category(
    db: AsyncSession, school_id: UUID, req: FeeCategoryCreateRequest, audit: AuditContext
) -> FeeCategory:
    code = _slug_code(req.code or req.name, "CAT")
    dup = await db.scalar(
        select(FeeCategory).where(
            FeeCategory.school_id == school_id,
            FeeCategory.code == code,
            FeeCategory.deleted_at.is_(None),
        )
    )
    if dup:
        raise ConflictException(f"A fee category with code '{code}' already exists.")
    cat = FeeCategory(
        school_id=school_id,
        name=req.name.strip(),
        code=code,
        description=req.description,
        display_order=req.display_order,
    )
    db.add(cat)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="FEE_CATEGORY_CREATED",
        resource_type="FeeCategory",
        resource_id=cat.id,
        diff_payload={"code": cat.code, "name": cat.name},
    )
    await db.commit()
    await db.refresh(cat)
    return cat


async def list_fee_items(db: AsyncSession, school_id: UUID) -> list[dict[str, Any]]:
    await _ensure_default_categories(db, school_id)
    rows = (
        (
            await db.execute(
                select(FeeItem)
                .options(selectinload(FeeItem.category))
                .where(FeeItem.school_id == school_id, FeeItem.deleted_at.is_(None))
                .order_by(FeeItem.name)
            )
        )
        .scalars()
        .all()
    )
    await db.commit()
    return [
        {
            "id": r.id,
            "school_id": r.school_id,
            "fee_category_id": r.fee_category_id,
            "category_name": r.category.name if r.category else None,
            "name": r.name,
            "code": r.code,
            "default_amount": r.default_amount,
            "is_optional": r.is_optional,
            "is_recurring": r.is_recurring,
            "is_active": r.is_active,
        }
        for r in rows
    ]


async def create_fee_item(
    db: AsyncSession, school_id: UUID, req: FeeItemCreateRequest, audit: AuditContext
) -> dict[str, Any]:
    cat = await db.scalar(
        select(FeeCategory).where(
            FeeCategory.id == req.fee_category_id,
            FeeCategory.school_id == school_id,
            FeeCategory.deleted_at.is_(None),
        )
    )
    if cat is None:
        raise ResourceNotFoundException("Fee category", str(req.fee_category_id))
    base_code = _slug_code(req.code or req.name, "FEE")
    code = base_code
    suffix = 1
    while await db.scalar(
        select(FeeItem.id).where(
            FeeItem.school_id == school_id,
            FeeItem.code == code,
            FeeItem.deleted_at.is_(None),
        )
    ):
        suffix += 1
        code = f"{base_code[:35]}_{suffix}"

    item = FeeItem(
        school_id=school_id,
        fee_category_id=cat.id,
        name=req.name.strip(),
        code=code,
        default_amount=quantize_money(req.default_amount),
        is_optional=req.is_optional,
        is_recurring=req.is_recurring,
    )
    db.add(item)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="FEE_ITEM_CREATED",
        resource_type="FeeItem",
        resource_id=item.id,
        diff_payload={"code": item.code, "name": item.name},
    )
    await db.commit()
    await db.refresh(item)
    return {
        "id": item.id,
        "school_id": item.school_id,
        "fee_category_id": item.fee_category_id,
        "category_name": cat.name,
        "name": item.name,
        "code": item.code,
        "default_amount": item.default_amount,
        "is_optional": item.is_optional,
        "is_recurring": item.is_recurring,
        "is_active": item.is_active,
    }


def _validate_schedule_target(
    target_scope: str,
    target_level_category: str | None,
    academic_level_id: UUID | None,
    department_id: UUID | None,
    class_group_id: UUID | None,
) -> None:
    if target_scope == "LEVEL_CATEGORY" and not target_level_category:
        raise ValidationException("Please select a school section (Primary, JSS, or SSS).")
    if target_scope == "ACADEMIC_LEVEL" and not academic_level_id:
        raise ValidationException("Please select an academic level.")
    if target_scope == "DEPARTMENT" and not department_id:
        raise ValidationException("Please select a department.")
    if target_scope == "CLASS_GROUP" and not class_group_id:
        raise ValidationException("Please select a class arm.")


async def list_fee_schedules(
    db: AsyncSession, school_id: UUID, academic_term_id: UUID
) -> list[FeeScheduleResponse]:
    rows = (
        (
            await db.execute(
                select(FeeSchedule)
                .options(selectinload(FeeSchedule.fee_item).selectinload(FeeItem.category))
                .where(
                    FeeSchedule.school_id == school_id,
                    FeeSchedule.academic_term_id == academic_term_id,
                    FeeSchedule.deleted_at.is_(None),
                )
                .order_by(FeeSchedule.created_at)
            )
        )
        .scalars()
        .all()
    )
    levels = {
        lvl.id: lvl.name
        for lvl in (
            await db.execute(select(AcademicLevel).where(AcademicLevel.school_id == school_id))
        )
        .scalars()
        .all()
    }
    depts = {
        d.id: d.name
        for d in (await db.execute(select(Department).where(Department.school_id == school_id)))
        .scalars()
        .all()
    }
    cgs = {
        cg.id: cg.display_name
        for cg in (await db.execute(select(ClassGroup).where(ClassGroup.school_id == school_id)))
        .scalars()
        .all()
    }
    return [
        FeeScheduleResponse(
            id=r.id,
            school_id=r.school_id,
            academic_term_id=r.academic_term_id,
            fee_item_id=r.fee_item_id,
            fee_item_name=r.fee_item.name if r.fee_item else None,
            fee_category_name=(
                r.fee_item.category.name if r.fee_item and r.fee_item.category else None
            ),
            is_optional=r.fee_item.is_optional if r.fee_item else False,
            target_scope=r.target_scope,
            target_level_category=r.target_level_category,
            academic_level_id=r.academic_level_id,
            academic_level_name=levels.get(r.academic_level_id) if r.academic_level_id else None,
            department_id=r.department_id,
            department_name=depts.get(r.department_id) if r.department_id else None,
            class_group_id=r.class_group_id,
            class_group_name=cgs.get(r.class_group_id) if r.class_group_id else None,
            amount=r.amount,
            due_date=r.due_date,
            is_active=r.is_active,
        )
        for r in rows
    ]


async def create_fee_schedule(
    db: AsyncSession, school_id: UUID, req: FeeScheduleCreateRequest, audit: AuditContext
) -> FeeSchedule:
    _validate_schedule_target(
        req.target_scope,
        req.target_level_category,
        req.academic_level_id,
        req.department_id,
        req.class_group_id,
    )
    item = await db.scalar(
        select(FeeItem).where(
            FeeItem.id == req.fee_item_id,
            FeeItem.school_id == school_id,
            FeeItem.deleted_at.is_(None),
        )
    )
    if item is None:
        raise ResourceNotFoundException("Fee item", str(req.fee_item_id))

    term = await db.scalar(
        select(AcademicTerm).where(
            AcademicTerm.id == req.academic_term_id,
            AcademicTerm.school_id == school_id,
            AcademicTerm.deleted_at.is_(None),
        )
    )
    if term is None:
        raise ResourceNotFoundException("Academic term", str(req.academic_term_id))

    # Upsert matching schedule if same scope & target already exists in this term
    existing = await db.scalar(
        select(FeeSchedule).where(
            FeeSchedule.school_id == school_id,
            FeeSchedule.academic_term_id == req.academic_term_id,
            FeeSchedule.fee_item_id == req.fee_item_id,
            FeeSchedule.target_scope == req.target_scope,
            FeeSchedule.target_level_category == req.target_level_category,
            FeeSchedule.academic_level_id == req.academic_level_id,
            FeeSchedule.department_id == req.department_id,
            FeeSchedule.class_group_id == req.class_group_id,
            FeeSchedule.deleted_at.is_(None),
        )
    )
    if existing is not None:
        existing.amount = quantize_money(req.amount)
        existing.due_date = req.due_date
        existing.is_active = True
        sched = existing
    else:
        sched = FeeSchedule(
            school_id=school_id,
            academic_term_id=req.academic_term_id,
            fee_item_id=req.fee_item_id,
            target_scope=req.target_scope,
            target_level_category=req.target_level_category,
            academic_level_id=req.academic_level_id,
            department_id=req.department_id,
            class_group_id=req.class_group_id,
            amount=quantize_money(req.amount),
            due_date=req.due_date,
            is_active=True,
        )
        db.add(sched)
    await db.flush()
    record_audit_log(
        db,
        audit,
        action="FEE_SCHEDULE_SAVED",
        resource_type="FeeSchedule",
        resource_id=sched.id,
        diff_payload={"target_scope": sched.target_scope, "amount": str(sched.amount)},
    )
    await db.commit()
    await db.refresh(sched)
    return sched


async def update_fee_schedule(
    db: AsyncSession,
    school_id: UUID,
    fee_schedule_id: UUID,
    req: FeeScheduleUpdateRequest,
    audit: AuditContext,
) -> FeeSchedule:
    sched = await db.scalar(
        select(FeeSchedule).where(
            FeeSchedule.id == fee_schedule_id,
            FeeSchedule.school_id == school_id,
            FeeSchedule.deleted_at.is_(None),
        )
    )
    if sched is None:
        raise ResourceNotFoundException("Fee schedule", str(fee_schedule_id))
    data = req.model_dump(exclude_unset=True)
    if "amount" in data and data["amount"] is not None:
        data["amount"] = quantize_money(data["amount"])
    for k, v in data.items():
        setattr(sched, k, v)
    record_audit_log(
        db,
        audit,
        action="FEE_SCHEDULE_UPDATED",
        resource_type="FeeSchedule",
        resource_id=sched.id,
        diff_payload={"after": {k: str(v) for k, v in data.items()}},
    )
    await db.commit()
    await db.refresh(sched)
    return sched


async def delete_fee_schedule(
    db: AsyncSession, school_id: UUID, fee_schedule_id: UUID, audit: AuditContext
) -> None:
    sched = await db.scalar(
        select(FeeSchedule).where(
            FeeSchedule.id == fee_schedule_id,
            FeeSchedule.school_id == school_id,
            FeeSchedule.deleted_at.is_(None),
        )
    )
    if sched is None:
        raise ResourceNotFoundException("Fee schedule", str(fee_schedule_id))
    sched.deleted_at = _now_utc()
    sched.is_active = False
    record_audit_log(
        db,
        audit,
        action="FEE_SCHEDULE_DELETED",
        resource_type="FeeSchedule",
        resource_id=sched.id,
        diff_payload={"deleted": True},
    )
    await db.commit()


async def clone_fee_schedules(
    db: AsyncSession, school_id: UUID, req: FeeScheduleCloneRequest, audit: AuditContext
) -> dict[str, int]:
    if req.source_term_id == req.target_term_id:
        raise ValidationException("Source and target terms must be different.")

    src_rows = (
        (
            await db.execute(
                select(FeeSchedule).where(
                    FeeSchedule.school_id == school_id,
                    FeeSchedule.academic_term_id == req.source_term_id,
                    FeeSchedule.deleted_at.is_(None),
                    FeeSchedule.is_active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    if not src_rows:
        raise ValidationException("The selected source term has no fee schedules to copy.")

    existing_rows = (
        (
            await db.execute(
                select(FeeSchedule).where(
                    FeeSchedule.school_id == school_id,
                    FeeSchedule.academic_term_id == req.target_term_id,
                    FeeSchedule.deleted_at.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    existing_keys = {
        (
            r.fee_item_id,
            r.target_scope,
            r.target_level_category,
            r.academic_level_id,
            r.department_id,
            r.class_group_id,
        ): r
        for r in existing_rows
    }

    copied = 0
    skipped = 0
    for src in src_rows:
        key = (
            src.fee_item_id,
            src.target_scope,
            src.target_level_category,
            src.academic_level_id,
            src.department_id,
            src.class_group_id,
        )
        if key in existing_keys:
            if req.overwrite_existing:
                existing_keys[key].amount = src.amount
                existing_keys[key].is_active = True
                copied += 1
            else:
                skipped += 1
            continue
        db.add(
            FeeSchedule(
                school_id=school_id,
                academic_term_id=req.target_term_id,
                fee_item_id=src.fee_item_id,
                target_scope=src.target_scope,
                target_level_category=src.target_level_category,
                academic_level_id=src.academic_level_id,
                department_id=src.department_id,
                class_group_id=src.class_group_id,
                amount=src.amount,
                is_active=True,
            )
        )
        copied += 1

    record_audit_log(
        db,
        audit,
        action="FEE_SCHEDULES_CLONED",
        resource_type="AcademicTerm",
        resource_id=req.target_term_id,
        diff_payload={"copied": copied, "skipped": skipped},
    )
    await db.commit()
    return {"copied": copied, "skipped": skipped}


# ---------------------------------------------------------------------------
# Invoice Calculation, Anytime Mid-Term Fee Application & Bulk Generation
# ---------------------------------------------------------------------------


