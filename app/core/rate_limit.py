"""Shared Redis rate-limiting helpers, global circuit breakers, and Discord security alerts."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Literal

import httpx
from fastapi import HTTPException, status

from app.core.config import get_settings
from app.core.security import get_ip_subnet

logger = logging.getLogger(__name__)

_BACKGROUND_ALERT_TASKS: set[asyncio.Task[None]] = set()
_IN_MEMORY_ALERT_COOLDOWN: dict[str, float] = {}
_HTTP_CLIENT: httpx.AsyncClient | None = None
_LOOPBACK_IPS = {"127.0.0.1", "::1", "0.0.0.0"}

_ATOMIC_INCR_EXPIRE_LUA = """
local c = redis.call('INCR', KEYS[1])
if c == 1 or redis.call('TTL', KEYS[1]) == -1 then
    redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return c
"""


def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(timeout=3.0)
    return _HTTP_CLIENT


async def increment_window_counter(redis: Any, key: str, window_seconds: int) -> int:
    """Atomically increments a Redis counter and ensures its TTL is set."""
    if hasattr(redis, "eval"):
        try:
            return int(await redis.eval(_ATOMIC_INCR_EXPIRE_LUA, 1, key, str(window_seconds)))
        except Exception:
            pass
    count = int(await redis.incr(key))
    if count == 1:
        await redis.expire(key, window_seconds)
    return count


async def enforce_ip_and_subnet_limits(
    redis: Any,
    *,
    prefix: str,
    client_ip: str | None,
    ip_limit: int,
    subnet_limit: int,
    window_seconds: int,
    detail_ip: str,
    detail_subnet: str,
    is_testing_env: bool = False,
) -> None:
    """Enforces per-IP and per-/24-subnet window limits in Redis."""
    if not client_ip or (is_testing_env and client_ip in _LOOPBACK_IPS):
        return

    try:
        ip_count = await increment_window_counter(
            redis, f"rl:{prefix}:ip:{client_ip}", window_seconds
        )
        if ip_count > ip_limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail_ip,
            )
    except HTTPException:
        raise
    except Exception:
        logger.warning("Redis rate-limit check failed for prefix=%s (failing open)", prefix)

    subnet = get_ip_subnet(client_ip)
    if subnet:
        try:
            sub_count = await increment_window_counter(
                redis, f"rl:{prefix}:sub:{subnet}", window_seconds
            )
            if sub_count > subnet_limit:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=detail_subnet,
                )
        except HTTPException:
            raise
        except Exception:
            logger.warning(
                "Redis subnet rate-limit check failed for prefix=%s (failing open)", prefix
            )


async def _post_discord_webhook(webhook_url: str, payload: dict[str, Any]) -> None:
    try:
        client = _get_http_client()
        res = await client.post(webhook_url, json=payload)
        if res.status_code >= 400:
            logger.warning(
                "Discord security alert webhook returned status %s",
                res.status_code,
            )
    except Exception:
        logger.warning("Failed to deliver Discord security alert", exc_info=True)


async def send_discord_security_alert(
    alert_key: str,
    *,
    title: str,
    description: str,
    fields: dict[str, str] | None = None,
    severity: Literal["warning", "critical"] = "warning",
    redis: Any | None = None,
) -> bool:
    """Sends a deduplicated Discord webhook embed when rate limits or abuse thresholds trip."""
    settings = get_settings()
    webhook_url = (settings.DISCORD_SECURITY_WEBHOOK_URL or "").strip()
    if not webhook_url:
        return False

    cooldown = max(60, settings.SECURITY_ALERT_COOLDOWN_SECONDS)
    deduped = False
    if redis is not None:
        try:
            is_new = await redis.set(
                f"rl:alert:{alert_key}",
                "1",
                ex=cooldown,
                nx=True,
            )
            if not is_new:
                return False
            deduped = True
        except Exception:
            logger.warning("Redis alert dedup failed for %s; using in-memory fallback", alert_key)

    if not deduped:
        now = time.monotonic()
        if len(_IN_MEMORY_ALERT_COOLDOWN) > 512:
            expired = [k for k, exp in _IN_MEMORY_ALERT_COOLDOWN.items() if exp <= now]
            for k in expired:
                del _IN_MEMORY_ALERT_COOLDOWN[k]
        if _IN_MEMORY_ALERT_COOLDOWN.get(alert_key, 0.0) > now:
            return False
        _IN_MEMORY_ALERT_COOLDOWN[alert_key] = now + cooldown

    color = 0xDC2626 if severity == "critical" else 0xD97706
    embed_fields = [
        {"name": str(k)[:256], "value": str(v)[:1024], "inline": True}
        for k, v in (fields or {}).items()
    ]
    embed_fields.append({"name": "Environment", "value": settings.ENVIRONMENT, "inline": True})

    payload: dict[str, Any] = {
        "username": f"{settings.APP_NAME} Security",
        "embeds": [
            {
                "title": title[:256],
                "description": description[:2000],
                "color": color,
                "fields": embed_fields[:25],
            }
        ],
    }

    task = asyncio.create_task(_post_discord_webhook(webhook_url, payload))
    _BACKGROUND_ALERT_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_ALERT_TASKS.discard)
    return True


async def enforce_global_circuit_breaker(
    redis: Any,
    *,
    feature: str,
    limit: int,
    window_seconds: int,
    alert_title: str,
    alert_description: str,
    detail_message: str,
    client_ip: str | None = None,
    severity: Literal["warning", "critical"] = "critical",
    is_testing_env: bool = False,
) -> None:
    """Trips a feature-wide rate limit and alerts Discord when distributed abuse spikes."""
    if is_testing_env or limit <= 0:
        return
    try:
        count = await increment_window_counter(
            redis, f"rl:global:{feature}:{window_seconds}", window_seconds
        )
    except Exception:
        logger.warning("Global circuit breaker check failed for %s (failing open)", feature)
        return

    if count > limit:
        fields = {
            "Feature": feature,
            "Count in Window": f"{count} / {limit}",
            "Window": f"{window_seconds}s",
        }
        if client_ip:
            fields["Latest IP"] = client_ip
        await send_discord_security_alert(
            f"global:{feature}",
            title=alert_title,
            description=alert_description,
            fields=fields,
            severity=severity,
            redis=redis,
        )
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=detail_message,
        )
