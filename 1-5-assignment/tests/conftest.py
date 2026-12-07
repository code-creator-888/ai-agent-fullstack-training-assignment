"""让测试从仓库根目录直接 `uv run python -m pytest 1-5-assignment -q`。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ASSIGNMENT_DIR = Path(__file__).resolve().parents[1]
if str(ASSIGNMENT_DIR) not in sys.path:
    sys.path.insert(0, str(ASSIGNMENT_DIR))

SAMPLES = ASSIGNMENT_DIR / "samples"
WEB = ASSIGNMENT_DIR / "web"
PI_SAMPLE = SAMPLES / "login-orders-session.events.jsonl"
GENERIC_SAMPLE = SAMPLES / "multi-agent-review.trace.json"


@pytest.fixture(scope="session")
def assignment_dir() -> Path:
    return ASSIGNMENT_DIR


@pytest.fixture(scope="session")
def pi_sample() -> Path:
    return PI_SAMPLE


@pytest.fixture(scope="session")
def generic_sample() -> Path:
    return GENERIC_SAMPLE


@pytest.fixture()
def trace_payload() -> dict[str, Any]:
    """最小合法 trace/v1，供解析与上传测试复用。"""
    return {
        "schema": "trace/v1",
        "title": "最小轨迹",
        "started_at": "2026-11-20T09:30:00.000Z",
        "duration_ms": 3000,
        "status": "completed",
        "workspace": "demo",
        "rounds": [{"index": 1, "user": "跑一下测试"}],
        "spans": [
            {
                "id": "u1",
                "kind": "user",
                "name": "user",
                "start_ms": 0,
                "duration_ms": 0,
                "summary": "跑一下测试",
            },
            {
                "id": "l1",
                "kind": "llm",
                "name": "assistant",
                "start_ms": 100,
                "duration_ms": 1400,
                "summary": "调用工具",
                "tokens": {"input": 10, "output": 5, "total": 15},
            },
            {
                "id": "t1",
                "parent_id": "l1",
                "kind": "tool",
                "name": "bash",
                "start_ms": 1600,
                "duration_ms": 400,
                "status": "error",
                "summary": "pytest -q",
                "error": "1 failed",
            },
        ],
    }


@pytest.fixture()
def write_json(tmp_path: Path):
    def _write(payload: dict[str, Any], name: str = "sample.trace.json") -> Path:
        path = tmp_path / name
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return path

    return _write
