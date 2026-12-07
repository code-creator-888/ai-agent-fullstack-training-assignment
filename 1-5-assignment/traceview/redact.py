"""敏感信息脱敏：轨迹会被展示、导出甚至提交到仓库，密钥不能跟着走。"""

from __future__ import annotations

import re
from typing import Any

# 只匹配“像密钥”的形态，避免把普通单词当密钥整段替换。
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), "Bearer [REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd)"
            r"(\s*[:=]\s*)([\"']?)([A-Za-z0-9._~+/=-]{8,})\3"
        ),
        r"\1\2\3[REDACTED]\3",
    ),
)

_REDACTED = "[REDACTED]"


def redact_text(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_value(value: Any, depth: int = 0) -> Any:
    """递归脱敏；保留结构，只改字符串叶子。"""
    if depth > 8:
        return _REDACTED
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(word in lowered for word in ("password", "secret", "api_key", "apikey", "token")):
                cleaned[key] = _REDACTED if isinstance(item, str) and item else item
            else:
                cleaned[key] = redact_value(item, depth + 1)
        return cleaned
    if isinstance(value, list):
        return [redact_value(item, depth + 1) for item in value]
    return value
