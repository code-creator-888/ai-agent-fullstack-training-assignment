"""会话过期判定（这是被 Harness 修复的示例缺陷）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Session:
    token: str
    expires_at: float


def is_expired(session: Session, now: float) -> bool:
    """`now` 已经到达过期时刻时应视为过期。

    当前实现用 `>` 判严格大于，导致"恰好过期的那一秒"仍被判为有效。
    """

    return now > session.expires_at
