"""登录会话：创建、校验、过期判定。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

# 会话有效期（分钟）。业务口径写在这里，测试与文档都以它为准。
SESSION_TTL_MINUTES = 15


@dataclass
class Session:
    user_id: str
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def expires_at(self) -> datetime:
        return self.created_at + timedelta(minutes=SESSION_TTL_MINUTES)


def validate_session(session: Session, now: datetime | None = None) -> bool:
    """会话仍有效返回 True；超过有效期返回 False（有效期末尾那一秒仍算有效）。"""
    moment = now or datetime.now(timezone.utc)
    return moment <= session.expires_at
