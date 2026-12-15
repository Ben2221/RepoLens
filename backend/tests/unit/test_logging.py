from app.core.logging import _redact_secrets


def test_redacts_secret_like_keys_case_insensitively() -> None:
    event = {"event": "login", "Password": "p", "access_token": "t", "user_id": 7}
    out = _redact_secrets(None, "info", event)
    assert out["Password"] == "[REDACTED]"
    assert out["access_token"] == "[REDACTED]"
    assert out["user_id"] == 7
    assert out["event"] == "login"
