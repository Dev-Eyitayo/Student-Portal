"""Tests for feature-level rate limiting, rotating-IP lockouts, and Discord alerts."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.config import get_settings
from app.core.rate_limit import (
    _BACKGROUND_ALERT_TASKS,
    enforce_global_circuit_breaker,
    send_discord_security_alert,
)
from app.modules.finances.routers.public_pay import (
    _check_pay_lookup_target_lockout,
    _clear_pay_lookup_failures,
    _pay_lookup_target_key,
    _record_pay_lookup_failure,
)
from app.modules.finances.schemas import PublicBillLookupRequest
from app.modules.identity.services.auth import _enforce_email_rate_limit


class _MemoryRedis:
    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def incr(self, key: str) -> int:
        val = int(self.store.get(key, "0")) + 1
        self.store[key] = str(val)
        return val

    async def expire(self, key: str, ttl: int) -> bool:
        return True

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.store:
            return False
        self.store[key] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        removed = 0
        for k in keys:
            if k in self.store:
                del self.store[k]
                removed += 1
        return removed


@pytest.mark.asyncio
async def test_password_reset_24h_cap_blocks_rotating_ips(monkeypatch):
    fake_redis = _MemoryRedis()
    monkeypatch.setattr("app.modules.identity.services.auth._get_redis_client", lambda: fake_redis)
    settings = get_settings()
    monkeypatch.setattr(settings, "PASSWORD_RESET_DAILY_LIMIT", 3)
    monkeypatch.setattr(settings, "DISCORD_SECURITY_WEBHOOK_URL", None)

    email = "principal@obhs.edu.ng"
    # Simulate 3 resets from 3 different rotating IPs, bypassing cooldown key between attempts
    for idx in range(3):
        await _enforce_email_rate_limit(
            prefix="pwd_reset",
            action_label="password reset",
            client_ip=f"10.20.{idx}.5",
            email=email,
            cooldown_secs=0,
        )

    # 4th attempt from a brand-new IP still hits the 24h per-account cap
    with pytest.raises(HTTPException) as exc:
        await _enforce_email_rate_limit(
            prefix="pwd_reset",
            action_label="password reset",
            client_ip="172.16.99.1",
            email=email,
            cooldown_secs=0,
        )
    assert exc.value.status_code == 429
    assert "today's limit" in exc.value.detail


@pytest.mark.asyncio
async def test_global_circuit_breaker_sends_deduplicated_discord_alert(monkeypatch):
    fake_redis = _MemoryRedis()
    posted: list[tuple[str, dict]] = []

    async def fake_post(self, url: str, json: dict):
        posted.append((url, json))

        class _Resp:
            status_code = 204

        return _Resp()

    monkeypatch.setattr("httpx.AsyncClient.post", fake_post)
    settings = get_settings()
    monkeypatch.setattr(
        settings,
        "DISCORD_SECURITY_WEBHOOK_URL",
        "https://discord.com/api/webhooks/test/secret",
    )

    for _ in range(2):
        await enforce_global_circuit_breaker(
            fake_redis,
            feature="email_pwd_reset",
            limit=2,
            window_seconds=3600,
            alert_title="Global Spike",
            alert_description="Too many resets",
            detail_message="Service busy",
            client_ip="198.51.100.1",
        )

    # Tripping twice in a row should raise 429 both times, but only send 1 Discord alert
    for ip in ("198.51.100.2", "198.51.100.3"):
        with pytest.raises(HTTPException) as exc:
            await enforce_global_circuit_breaker(
                fake_redis,
                feature="email_pwd_reset",
                limit=2,
                window_seconds=3600,
                alert_title="Global Spike",
                alert_description="Too many resets",
                detail_message="Service busy",
                client_ip=ip,
            )
        assert exc.value.status_code == 429

    if _BACKGROUND_ALERT_TASKS:
        await asyncio.gather(*list(_BACKGROUND_ALERT_TASKS))

    assert len(posted) == 1
    assert posted[0][0] == "https://discord.com/api/webhooks/test/secret"
    assert posted[0][1]["embeds"][0]["title"] == "Global Spike"


@pytest.mark.asyncio
async def test_pay_lookup_target_lockout_across_rotating_ips(monkeypatch):
    fake_redis = _MemoryRedis()
    monkeypatch.setattr("app.modules.finances.routers.public_pay.get_redis", lambda: fake_redis)
    monkeypatch.setattr(
        "app.modules.finances.routers.public_pay.send_discord_security_alert",
        AsyncMock(return_value=True),
    )

    req = PublicBillLookupRequest(
        school_slug="obhs-oyo",
        admission_number="OBHS/2026/0579",
        date_of_birth="2009-01-01",
    )
    target_key = _pay_lookup_target_key(req, uuid4())
    assert target_key is not None

    for idx in range(5):
        await _check_pay_lookup_target_lockout(target_key)
        await _record_pay_lookup_failure(target_key, f"203.0.113.{idx + 1}")

    with pytest.raises(HTTPException) as exc:
        await _check_pay_lookup_target_lockout(target_key)
    assert exc.value.status_code == 429
    assert "admission number" in exc.value.detail

    await _clear_pay_lookup_failures(target_key)
    await _check_pay_lookup_target_lockout(target_key)


@pytest.mark.asyncio
async def test_discord_alert_skips_when_webhook_unconfigured(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "DISCORD_SECURITY_WEBHOOK_URL", None)
    sent = await send_discord_security_alert(
        "noop",
        title="Noop",
        description="Should not send",
    )
    assert sent is False
