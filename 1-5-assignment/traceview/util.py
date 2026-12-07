"""时间、文本与格式化小工具。"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any

_WHITESPACE = re.compile(r"\s+")


def iso_to_ms(value: str | None) -> float | None:
    """ISO-8601（含 Z）转 epoch 毫秒；无法解析时返回 None。"""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = _dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp() * 1000.0


def ms_to_iso(value: float | None) -> str | None:
    if value is None:
        return None
    parsed = _dt.datetime.fromtimestamp(value / 1000.0, tz=_dt.timezone.utc)
    return parsed.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ms_to_clock(value: float | None) -> str | None:
    """本地时区的可读时间，用于详情面板的“开始时间”。"""
    if value is None:
        return None
    parsed = _dt.datetime.fromtimestamp(value / 1000.0).astimezone()
    return parsed.isoformat(timespec="milliseconds")


def flatten(text: str, limit: int | None = None) -> str:
    """把多行文本压成单行摘要。"""
    compact = _WHITESPACE.sub(" ", text or "").strip()
    if limit is not None and len(compact) > limit:
        return compact[: max(limit - 1, 0)] + "…"
    return compact


def text_of(content: Any) -> str:
    """从 pi 的 content（字符串或 block 数组）中抽取纯文本。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def json_text(value: Any, limit: int = 8000) -> str:
    """稳定、可读的 JSON 展示；超长截断。"""
    import json

    try:
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        text = str(value)
    if len(text) > limit:
        return text[:limit] + "\n…（已截断）"
    return text


def number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)
