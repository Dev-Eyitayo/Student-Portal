import base64
import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import struct
import time
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import jwt
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Request
from passlib.context import CryptContext

from app.core.config import get_settings
from app.core.redis import get_redis
from app.modules.common.models import generate_uuid7

settings = get_settings()
logger = logging.getLogger(__name__)

# In test mode, reduce Argon2 cost parameters to ensure blazing-fast test execution (< 5ms per hash)
is_testing = settings.ENVIRONMENT in ("testing", "test") or os.getenv("TESTING") == "1"

if is_testing:
    pwd_context = CryptContext(
        schemes=["argon2"],
        deprecated="auto",
        argon2__time_cost=1,
        argon2__memory_cost=512,
        argon2__parallelism=1,
    )
else:
    # OWASP-recommended interactive Argon2id parameters (19 MiB, t=2, p=1)
    pwd_context = CryptContext(
        schemes=["argon2"],
        deprecated="auto",
        argon2__time_cost=2,
        argon2__memory_cost=19456,
        argon2__parallelism=1,
    )

# In-memory revocation/rotation caches for testing or when Redis is offline
_in_memory_revoked_tokens: set[str] = set()
_in_memory_rotated_tokens: set[str] = set()

_DEV_RSA_KEY_PATH = Path("/tmp/olivet_dev_rsa_key.pem")


def _int_to_base64url(value: int) -> str:
    byte_length = max(1, (value.bit_length() + 7) // 8)
    raw = value.to_bytes(byte_length, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


@lru_cache(maxsize=1)
def _get_dev_rsa_private_key() -> rsa.RSAPrivateKey:
    """Loads or generates a shared local RSA-2048 keypair for dev/testing."""
    if not is_testing and _DEV_RSA_KEY_PATH.exists():
        try:
            return serialization.load_pem_private_key(_DEV_RSA_KEY_PATH.read_bytes(), password=None)
        except Exception:
            logger.warning("Failed reading cached dev RSA key; regenerating", exc_info=True)
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    if not is_testing:
        try:
            pem = private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
            _DEV_RSA_KEY_PATH.write_bytes(pem)
            os.chmod(_DEV_RSA_KEY_PATH, 0o600)
        except OSError:
            logger.debug("Could not persist dev RSA key to /tmp", exc_info=True)
    return private_key


def _get_signing_key_and_headers() -> tuple[Any, dict[str, str] | None]:
    if settings.ALGORITHM.upper() != "RS256":
        return settings.SECRET_KEY, None

    if settings.JWT_PRIVATE_KEY:
        key = serialization.load_pem_private_key(
            settings.JWT_PRIVATE_KEY.encode("utf-8"), password=None
        )
    else:
        key = _get_dev_rsa_private_key()
    return key, {"kid": settings.JWT_KEY_ID}


def _get_verification_keys() -> list[tuple[str, Any]]:
    if settings.ALGORITHM.upper() != "RS256":
        return [("hmac", settings.SECRET_KEY)]

    keys: list[tuple[str, Any]] = []
    if settings.JWT_PUBLIC_KEY:
        pub = serialization.load_pem_public_key(settings.JWT_PUBLIC_KEY.encode("utf-8"))
        keys.append((settings.JWT_KEY_ID, pub))
    elif settings.JWT_PRIVATE_KEY:
        priv = serialization.load_pem_private_key(
            settings.JWT_PRIVATE_KEY.encode("utf-8"), password=None
        )
        keys.append((settings.JWT_KEY_ID, priv.public_key()))
    else:
        keys.append((settings.JWT_KEY_ID, _get_dev_rsa_private_key().public_key()))

    if settings.JWT_PREVIOUS_PUBLIC_KEY:
        prev_pub = serialization.load_pem_public_key(
            settings.JWT_PREVIOUS_PUBLIC_KEY.encode("utf-8")
        )
        keys.append((settings.JWT_PREVIOUS_KEY_ID or "previous", prev_pub))

    return keys


def get_jwks() -> dict[str, list[dict[str, str]]]:
    """Returns the public JSON Web Key Set (JWKS) for RS256 verification."""
    if settings.ALGORITHM.upper() != "RS256":
        return {"keys": []}
    jwks_keys: list[dict[str, str]] = []
    for kid, pub in _get_verification_keys():
        if not isinstance(pub, rsa.RSAPublicKey):
            continue
        numbers = pub.public_numbers()
        jwks_keys.append(
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": kid,
                "n": _int_to_base64url(numbers.n),
                "e": _int_to_base64url(numbers.e),
            }
        )
    return {"keys": jwks_keys}


def _get_fernet() -> Fernet:
    seed = (settings.MFA_ENCRYPTION_KEY or settings.SECRET_KEY).encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_mfa_secret(secret: str) -> str:
    """Encrypts a TOTP base32 secret for storage at rest."""
    return _get_fernet().encrypt(secret.encode("utf-8")).decode("ascii")


def decrypt_mfa_secret(encrypted_secret: str) -> str:
    """Decrypts a stored TOTP secret (with safe fallback if legacy plaintext)."""
    try:
        return _get_fernet().decrypt(encrypted_secret.encode("ascii")).decode("utf-8")
    except InvalidToken:
        return encrypted_secret


def generate_totp_secret() -> str:
    """Generates a 160-bit RFC 4648 Base32 TOTP secret (without padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def build_otpauth_uri(*, secret: str, account_email: str, issuer: str = "Olive") -> str:
    label = quote(f"{issuer}:{account_email}", safe=":")
    return (
        f"otpauth://totp/{label}"
        f"?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"
    )


def _compute_totp(secret: str, counter: int) -> str:
    padded = secret.upper() + "=" * ((8 - len(secret) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{code_int % 1_000_000:06d}"


def verify_totp_code(secret: str, code: str, window: int = 1) -> int | None:
    """Verifies a 6-digit TOTP code and returns the matched time-step counter, or None."""
    cleaned = code.strip().replace(" ", "")
    if len(cleaned) != 6 or not cleaned.isdigit():
        return None
    current_step = int(time.time()) // 30
    try:
        for offset in range(-window, window + 1):
            step = current_step + offset
            if hmac.compare_digest(_compute_totp(secret, step), cleaned):
                return step
    except Exception:
        return None
    return None


def generate_recovery_codes(count: int = 8) -> list[str]:
    """Generates readable 10-character single-use backup recovery codes."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    codes: list[str] = []
    for _ in range(count):
        part1 = "".join(secrets.choice(alphabet) for _ in range(5))
        part2 = "".join(secrets.choice(alphabet) for _ in range(5))
        codes.append(f"{part1}-{part2}")
    return codes


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def _encode_jwt(payload: dict[str, Any]) -> str:
    key, headers = _get_signing_key_and_headers()
    return jwt.encode(
        payload,
        key,
        algorithm=settings.ALGORITHM,
        headers=headers,
    )


def create_access_token(
    data: dict[str, Any] | None = None,
    expires_delta: timedelta | None = None,
    *,
    subject: str | None = None,
    school_id: Any | None = None,
    role: str | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """
    Creates an access token featuring a unique time-ordered 'jti' (JWT ID).
    The 'jti' allows immediate individual token revocation via Redis blacklist.
    Supports dictionary payload or explicit subject/claims parameters.
    """
    to_encode: dict[str, Any] = {}
    if data:
        to_encode.update(data)
    if subject:
        to_encode["sub"] = str(subject)
    if school_id:
        to_encode["school_id"] = str(school_id)
    if role:
        to_encode["role"] = role
    if extra_claims:
        to_encode.update(extra_claims)

    now = datetime.now(UTC)
    expire = now + (expires_delta or timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES))
    jti = str(generate_uuid7())
    to_encode.update(
        {
            "exp": expire,
            "iat": now,
            "jti": jti,
        }
    )
    return _encode_jwt(to_encode)


def create_refresh_token(
    subject: str,
    school_id: Any | None = None,
    expires_delta: timedelta | None = None,
    extra_claims: dict[str, Any] | None = None,
) -> str:
    """
    Creates a long-lived refresh token for token rotation.
    """
    now = datetime.now(UTC)
    expire = now + (expires_delta or timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS))
    to_encode: dict[str, Any] = {
        "sub": str(subject),
        "school_id": str(school_id) if school_id else None,
        "type": "refresh",
        "jti": str(generate_uuid7()),
        "iat": now,
        "exp": expire,
    }
    if extra_claims:
        to_encode.update(extra_claims)
    return _encode_jwt(to_encode)


def create_mfa_pending_token(subject: str, remember_me: bool = False) -> str:
    """Creates a short-lived (5-minute) token representing step-1 password authentication."""
    now = datetime.now(UTC)
    return _encode_jwt(
        {
            "sub": str(subject),
            "type": "mfa_pending",
            "remember_me": remember_me,
            "jti": str(generate_uuid7()),
            "iat": now,
            "exp": now + timedelta(minutes=5),
        }
    )


def create_archive_download_token(
    *, school_id: str, storage_path: str, expires_days: int = 7
) -> str:
    """Creates a signed 7-day download token for an exported school data archive."""
    now = datetime.now(UTC)
    return _encode_jwt(
        {
            "sub": school_id,
            "school_id": school_id,
            "storage_path": storage_path,
            "type": "archive_download",
            "jti": str(generate_uuid7()),
            "iat": now,
            "exp": now + timedelta(days=expires_days),
        }
    )


def decode_access_token(token: str) -> dict[str, Any]:
    keys = _get_verification_keys()
    try:
        header = jwt.get_unverified_header(token)
        token_kid = header.get("kid")
    except jwt.PyJWTError:
        token_kid = None

    if token_kid:
        ordered = [k for k in keys if k[0] == token_kid] + [k for k in keys if k[0] != token_kid]
    else:
        ordered = keys

    last_exc: Exception | None = None
    for _, key in ordered:
        try:
            return jwt.decode(token, key, algorithms=[settings.ALGORITHM])
        except jwt.PyJWTError as exc:
            last_exc = exc
    if last_exc is not None:
        raise last_exc
    raise jwt.InvalidTokenError("No verification key available.")


decode_token = decode_access_token


async def revoke_access_token(jti: str, expires_in_seconds: int = 900) -> None:
    """
    Instantly blacklists a specific access token by its jti.
    Key will automatically expire in Redis after token's remaining lifespan.
    """
    _in_memory_revoked_tokens.add(jti)
    if is_testing:
        return
    try:
        client = get_redis()
        await client.set(f"token:revoked:{jti}", "1", ex=max(1, expires_in_seconds))
    except Exception:
        # Falls back to the in-memory store in local dev or during Redis outages.
        logger.warning(
            "Could not persist token revocation in Redis; using in-memory fallback",
            exc_info=True,
        )


async def is_token_revoked(jti: str) -> bool:
    """Checks whether a token jti has been blacklisted."""
    if jti in _in_memory_revoked_tokens:
        return True
    if is_testing:
        return False
    try:
        client = get_redis()
        return bool(await client.exists(f"token:revoked:{jti}"))
    except Exception:
        logger.debug("Redis unavailable while checking token revocation", exc_info=True)
        return False


async def consume_refresh_token(
    jti: str, expires_in_seconds: int = 86400
) -> Literal["ok", "rotated", "revoked"]:
    """
    Atomically consumes a refresh token jti for rotation.
    Distinguishes explicit logout ('revoked') from already-rotated replay ('rotated').
    """
    if jti in _in_memory_revoked_tokens:
        return "revoked"
    if jti in _in_memory_rotated_tokens:
        return "rotated"
    if is_testing:
        _in_memory_rotated_tokens.add(jti)
        return "ok"
    try:
        client = get_redis()
        if await client.exists(f"token:revoked:{jti}"):
            _in_memory_revoked_tokens.add(jti)
            return "revoked"
        claimed = await client.set(
            f"token:rotated:{jti}",
            "1",
            ex=max(1, expires_in_seconds),
            nx=True,
        )
        if not claimed:
            _in_memory_rotated_tokens.add(jti)
            return "rotated"
        _in_memory_rotated_tokens.add(jti)
        return "ok"
    except Exception:
        logger.warning(
            "Redis unavailable while consuming refresh token; using in-memory fallback",
            exc_info=True,
        )
        if jti in _in_memory_rotated_tokens:
            return "rotated"
        _in_memory_rotated_tokens.add(jti)
        return "ok"


def is_trusted_proxy_ip(peer_ip: str | None) -> bool:
    """Returns True if `peer_ip` matches any exact IP or CIDR in `settings.TRUSTED_PROXY_IPS`."""
    if not peer_ip:
        return False
    trusted = settings.TRUSTED_PROXY_IPS
    if peer_ip in trusted:
        return True
    try:
        addr = ipaddress.ip_address(peer_ip)
    except ValueError:
        return False
    for entry in trusted:
        if "/" in entry:
            try:
                if addr in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
    return False


def get_client_ip(request: Request) -> str | None:
    """
    Resolves the originating client IP for rate-limiting and audit logging.

    Only trusts `X-Forwarded-For` / `X-Real-IP` when the direct TCP peer is in
    `settings.TRUSTED_PROXY_IPS`, and walks `X-Forwarded-For` from right to left
    so a client-supplied spoofed header prepended to the left cannot bypass
    rate limits.
    """
    peer_ip = request.client.host if request.client else None
    trusted = set(settings.TRUSTED_PROXY_IPS)

    if is_trusted_proxy_ip(peer_ip):
        forwarded_for = request.headers.get("x-forwarded-for")
        if forwarded_for:
            hops = [h.strip() for h in forwarded_for.split(",") if h.strip()]
            for hop in reversed(hops):
                if hop not in trusted:
                    return hop
            if hops:
                return hops[0]
        real_ip = request.headers.get("x-real-ip")
        if real_ip and real_ip.strip():
            return real_ip.strip()

    return peer_ip


def normalize_host(raw: str | None) -> str | None:
    """Normalizes a Host / X-Forwarded-Host header to a lowercase hostname without port."""
    if not raw:
        return None
    candidate = raw.split(",")[0].strip().lower()
    if not candidate:
        return None
    if candidate.startswith("["):
        end_bracket = candidate.find("]")
        if end_bracket != -1:
            candidate = candidate[1:end_bracket]
    elif ":" in candidate:
        candidate = candidate.split(":", 1)[0]
    candidate = candidate.rstrip(".")
    return candidate or None


def get_request_host(request: Request) -> str | None:
    """
    Resolves the effective request hostname.

    Only trusts `X-Forwarded-Host` when the direct TCP peer is in
    `settings.TRUSTED_PROXY_IPS`.
    """
    peer_ip = request.client.host if request.client else None
    if is_trusted_proxy_ip(peer_ip):
        forwarded_host = request.headers.get("x-forwarded-host")
        if forwarded_host:
            return normalize_host(forwarded_host)
    return normalize_host(request.headers.get("host"))


def get_ip_subnet(client_ip: str | None) -> str | None:
    """Returns a /24 (IPv4) or /48 (IPv6) subnet key for distributed-abuse defense."""
    if not client_ip:
        return None
    try:
        addr = ipaddress.ip_address(client_ip)
        prefix = 24 if addr.version == 4 else 48
        return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))
    except ValueError:
        return None
