"""脱敏规则：命中真密钥，放过普通文本。"""

from __future__ import annotations

import pytest

from traceview.redact import redact_text, redact_value


@pytest.mark.parametrize(
    "text, marker",
    [
        ("export OPENAI_API_KEY=sk-abcdefghijklmnopqrstuvwxyz", "[REDACTED_API_KEY]"),
        ("token: ghp_" + "a" * 36, "[REDACTED_GITHUB_TOKEN]"),
        ("key AKIAABCDEFGHIJKLMNOP", "[REDACTED_AWS_KEY]"),
        ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "[REDACTED_TOKEN]"),
        ('api_key = "supersecretvalue123"', "[REDACTED]"),
        ("password: hunter2hunter2", "[REDACTED]"),
    ],
)
def test_secrets_are_redacted(text: str, marker: str) -> None:
    cleaned = redact_text(text)
    assert marker in cleaned
    assert "supersecretvalue123" not in cleaned
    assert "hunter2hunter2" not in cleaned


def test_plain_text_is_untouched() -> None:
    text = "read src/pages/loginOrders.tsx，会话超时 30 分钟，未使用密钥。"
    assert redact_text(text) == text


def test_nested_values_and_sensitive_keys() -> None:
    payload = {
        "headers": {"Authorization": "Bearer abcdefghijklmnopqrstuvwxyz"},
        "password": "p@ssw0rd-long",
        "nested": [{"client_secret": "abcdefgh12345678"}],
        "note": "普通说明",
    }
    cleaned = redact_value(payload)
    assert cleaned["password"] == "[REDACTED]"
    assert cleaned["nested"][0]["client_secret"] == "[REDACTED]"
    assert cleaned["note"] == "普通说明"
    assert "abcdefghijklmnopqrstuvwxyz" not in str(cleaned)


def test_deep_recursion_is_capped() -> None:
    value: dict = {}
    current = value
    for index in range(12):
        current["child"] = {}
        current = current["child"]
    cleaned = redact_value(value)
    assert "[REDACTED]" in str(cleaned)


def test_non_string_values_pass_through() -> None:
    assert redact_value(3) == 3
    assert redact_value(None) is None
    assert redact_value(True) is True
