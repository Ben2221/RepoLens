import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest

from app.core.config import Settings
from app.core.security import (
    ExpiredTokenError,
    InvalidTokenError,
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    password_needs_rehash,
    verify_password,
)


@pytest.fixture
def s() -> Settings:
    return Settings(env="test", secret_key="k" * 48, _env_file=None)  # type: ignore[call-arg]


# --- passwords ------------------------------------------------------------------


async def test_password_hash_roundtrip() -> None:
    h = await hash_password("correct horse battery staple")
    assert h.startswith("$argon2id$")
    assert await verify_password(h, "correct horse battery staple")
    assert not await verify_password(h, "wrong password!!")
    assert not password_needs_rehash(h)


async def test_same_password_gets_unique_salt() -> None:
    assert await hash_password("same-password-123") != await hash_password("same-password-123")


async def test_verify_garbage_hash_is_false_not_error() -> None:
    assert not await verify_password("not-a-hash", "whatever-password")


# --- access tokens --------------------------------------------------------------


def test_access_token_roundtrip(s: Settings) -> None:
    uid = uuid.uuid4()
    now = datetime.now(UTC)
    claims = decode_access_token(create_access_token(uid, settings=s, now=now), settings=s)
    assert claims.user_id == uid
    assert claims.expires_at > now


def test_expired_token_rejected(s: Settings) -> None:
    past = datetime.now(UTC) - timedelta(seconds=s.access_token_ttl_s + 60)
    with pytest.raises(ExpiredTokenError):
        decode_access_token(create_access_token(uuid.uuid4(), settings=s, now=past), settings=s)


def test_wrong_secret_rejected(s: Settings) -> None:
    token = create_access_token(uuid.uuid4(), settings=s, now=datetime.now(UTC))
    other = s.model_copy(update={"secret_key": Settings(secret_key="z" * 48).secret_key})
    with pytest.raises(InvalidTokenError):
        decode_access_token(token, settings=other)


def test_alg_none_rejected(s: Settings) -> None:
    now = datetime.now(UTC)
    forged = jwt.encode(
        {
            "sub": str(uuid.uuid4()),
            "type": "access",
            "iss": s.jwt_issuer,
            "aud": s.jwt_audience,
            "iat": now,
            "exp": now + timedelta(minutes=5),
        },
        key=None,
        algorithm="none",
    )
    with pytest.raises(InvalidTokenError):
        decode_access_token(forged, settings=s)


def _encode(s: Settings, **overrides: object) -> str:
    now = datetime.now(UTC)
    payload: dict[str, object] = {
        "sub": str(uuid.uuid4()),
        "type": "access",
        "iss": s.jwt_issuer,
        "aud": s.jwt_audience,
        "iat": now,
        "exp": now + timedelta(minutes=5),
    }
    payload.update(overrides)
    payload = {k: v for k, v in payload.items() if v is not None}
    return jwt.encode(payload, s.secret_key.get_secret_value(), algorithm="HS256")


@pytest.mark.parametrize(
    "overrides",
    [
        {"type": "refresh"},
        {"aud": "someone-else"},
        {"iss": "evil"},
        {"sub": "not-a-uuid"},
        {"type": None},  # missing required claim
    ],
)
def test_claim_validation(s: Settings, overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidTokenError):
        decode_access_token(_encode(s, **overrides), settings=s)


# --- refresh tokens -------------------------------------------------------------


def test_refresh_tokens_random_and_hash_deterministic() -> None:
    a, b = generate_refresh_token(), generate_refresh_token()
    assert a != b
    assert len(a) >= 43  # 32 bytes urlsafe-base64
    assert hash_refresh_token(a) == hash_refresh_token(a)
    assert len(hash_refresh_token(a)) == 32
