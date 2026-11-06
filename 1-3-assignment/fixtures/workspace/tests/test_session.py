"""被修复示例的验收用例：过期边界必须是"到达即过期"。"""

from __future__ import annotations

from src.session import Session, is_expired


def test_expired_before_deadline() -> None:
    session = Session(token="t", expires_at=100.0)
    assert is_expired(session, 99.0) is False


def test_expired_at_boundary() -> None:
    session = Session(token="t", expires_at=100.0)
    assert is_expired(session, 100.0) is True


def test_expired_after_boundary() -> None:
    session = Session(token="t", expires_at=100.0)
    assert is_expired(session, 101.0) is True
