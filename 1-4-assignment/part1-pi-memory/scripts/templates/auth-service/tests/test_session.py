"""会话测试：有效期边界与过期判定。"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.session import SESSION_TTL_MINUTES, Session, validate_session


def test_ttl_is_fifteen_minutes() -> None:
    assert SESSION_TTL_MINUTES == 15


def test_boundary_is_still_valid() -> None:
    created = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    session = Session(user_id="u_1", created_at=created)
    assert validate_session(session, created + timedelta(minutes=15)) is True


def test_after_ttl_is_expired() -> None:
    created = datetime(2026, 1, 1, 9, 0, tzinfo=timezone.utc)
    session = Session(user_id="u_1", created_at=created)
    assert validate_session(session, created + timedelta(minutes=15, seconds=1)) is False
