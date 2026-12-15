"""Security primitives: password hashing, access tokens, refresh tokens.

Passwords -> argon2id
    Memory-hard KDF (winner of the Password Hashing Competition). Memory
    hardness makes GPU/ASIC brute force expensive, unlike plain SHA-256 or
    even bcrypt. We use argon2-cffi's defaults (RFC 9106 "low memory" profile)
    and transparently re-hash on login when parameters are raised later.

    Hashing deliberately takes tens of milliseconds of CPU. Running it directly
    in an ``async def`` would block the event loop -- and every other request
    on this worker -- for that long, so it runs in a thread pool.

Access tokens -> short-lived JWT (HS256)
    Stateless: verifying one needs no DB lookup. The *allowed algorithm list is
    pinned* when decoding; trusting the token's own ``alg`` header is the
    classic "alg=none" / algorithm-confusion vulnerability.

Refresh tokens -> opaque random strings, stored as SHA-256
    256 bits of randomness cannot be brute forced, so a fast hash is enough
    (a slow KDF only matters for low-entropy secrets such as passwords).
    Storing only the hash means a DB leak does not leak usable tokens.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from starlette.concurrency import run_in_threadpool

from app.core.config import Settings

_hasher = PasswordHasher()

# Verifying against this when a user does not exist makes "unknown email" take
# the same time as "wrong password", so response timing does not reveal which
# emails are registered.
_DUMMY_HASH = _hasher.hash("repolens-dummy-password-for-timing")

JWT_ALGORITHM = "HS256"
ACCESS_TOKEN_TYPE = "access"  # noqa: S105 - token type label, not a secret


# --- Passwords -----------------------------------------------------------------


async def hash_password(password: str) -> str:
    return await run_in_threadpool(_hasher.hash, password)


def _verify_sync(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


async def verify_password(password_hash: str, password: str) -> bool:
    return await run_in_threadpool(_verify_sync, password_hash, password)


async def burn_dummy_verification(password: str) -> None:
    await run_in_threadpool(_verify_sync, _DUMMY_HASH, password)


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


# --- Access tokens (JWT) ----------------------------------------------------


class InvalidTokenError(Exception):
    """Token is malformed, has a bad signature, wrong audience/issuer or type."""


class ExpiredTokenError(InvalidTokenError):
    pass


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    user_id: uuid.UUID
    token_id: str
    expires_at: datetime


def create_access_token(user_id: uuid.UUID, *, settings: Settings, now: datetime) -> str:
    payload = {
        "sub": str(user_id),
        "type": ACCESS_TOKEN_TYPE,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(seconds=settings.access_token_ttl_s),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, settings.secret_key.get_secret_value(), algorithm=JWT_ALGORITHM)


def decode_access_token(token: str, *, settings: Settings) -> AccessTokenClaims:
    try:
        payload = jwt.decode(
            token,
            settings.secret_key.get_secret_value(),
            algorithms=[JWT_ALGORITHM],  # pinned: never trust the header's alg
            audience=settings.jwt_audience,
            issuer=settings.jwt_issuer,
            options={"require": ["sub", "exp", "iat", "iss", "aud", "type"]},
            leeway=5,  # tolerate small clock skew between hosts
        )
    except jwt.ExpiredSignatureError as exc:
        raise ExpiredTokenError("access token expired") from exc
    except jwt.PyJWTError as exc:
        raise InvalidTokenError("invalid access token") from exc

    if payload.get("type") != ACCESS_TOKEN_TYPE:
        raise InvalidTokenError("wrong token type")
    try:
        user_id = uuid.UUID(payload["sub"])
    except (ValueError, TypeError) as exc:
        raise InvalidTokenError("invalid subject") from exc

    return AccessTokenClaims(
        user_id=user_id,
        token_id=str(payload.get("jti", "")),
        expires_at=datetime.fromtimestamp(payload["exp"], tz=UTC),
    )


# --- Refresh tokens ---------------------------------------------------------


def generate_refresh_token() -> str:
    return secrets.token_urlsafe(32)  # 256 bits


def hash_refresh_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()
