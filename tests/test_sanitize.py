from __future__ import annotations

import pytest

from sanitize import sanitize


def test_url_redaction_cannot_consume_other_messages_or_path_text() -> None:
    text = ("See https://example.test:8443/path:section for details.\n\n"
            "**Assistant:** Keep the decision about @scope/package.\n"
            "https://example.test/docs/a:b@c")

    assert sanitize(text) == text


@pytest.mark.parametrize("credentials", ["user:x", "user:p%40ss:word", ":password"])
def test_url_redaction_keeps_host_and_path(credentials: str) -> None:
    assert sanitize(f"postgresql://{credentials}@db.example/db") == (
        f"postgresql://{credentials.split(':')[0]}:[REDACTED]@db.example/db"
    )


def test_sanitize_redacts_bearer_and_env_secrets() -> None:
    text = """
Authorization: Bearer sk-secret-token-value-1234567890
OPENAI_API_KEY=sk-realistic-openai-key-1234567890
"""

    sanitized = sanitize(text)

    assert "sk-secret-token" not in sanitized
    assert "sk-realistic-openai-key" not in sanitized
    assert "[REDACTED" in sanitized


@pytest.mark.parametrize("header", ["Authorization", "Proxy-Authorization", "authorization"])
def test_sanitize_redacts_basic_credentials_and_preserves_following_line(header: str) -> None:
    credential = "dXNlcjpwYXNz"  # Synthetic user:pass, shorter than generic blob patterns.
    sanitized = sanitize(f"{header}: Basic {credential}\nERROR authentication failed")
    assert credential not in sanitized
    assert "[REDACTED" in sanitized
    assert "\nERROR authentication failed" in sanitized
