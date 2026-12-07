"""交付物守卫：样本不含敏感信息，页面保留必填信息与关键交互。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ASSIGNMENT_DIR = Path(__file__).resolve().parents[1]
SAMPLES = ASSIGNMENT_DIR / "samples"
WEB = ASSIGNMENT_DIR / "web"
DOC = ASSIGNMENT_DIR / "doc"

SENSITIVE = (
    "/Users/",
    "sk-",
    "ghp_",
    "Bearer ",
    "api_key",
    "API_KEY",
    "password",
)


@pytest.mark.parametrize("name", ["login-orders-session.events.jsonl", "login-orders-session.run.json"])
def test_samples_have_no_local_paths_or_keys(name: str) -> None:
    text = (SAMPLES / name).read_text(encoding="utf-8")
    for needle in SENSITIVE:
        assert needle not in text, f"{name} 仍包含 {needle}"


def test_pi_sample_is_small_enough_to_commit() -> None:
    path = SAMPLES / "login-orders-session.events.jsonl"
    # 系统提示正文与 message_update 增量已剔除；真实事件仍在。
    assert path.stat().st_size < 120_000
    assert len(path.read_text(encoding="utf-8").splitlines()) >= 60


def test_sample_metadata_is_present() -> None:
    meta = (SAMPLES / "login-orders-session.meta.json").read_text(encoding="utf-8")
    assert "真实运行记录" in meta
    assert "脱敏" in meta
    assert "/Users/" not in meta


def test_screenshot_deliverable_exists() -> None:
    screenshot = DOC / "screenshot.png"
    assert screenshot.is_file()
    assert screenshot.stat().st_size > 50_000


def test_web_page_keeps_required_fields() -> None:
    html = (WEB / "index.html").read_text(encoding="utf-8")
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for required in ("总运行时长", "轮次", "开始时间", "持续时长", "内容摘要"):
        assert required in html + js
    for element_id in ("trace-list", "rows", "detail-body", "detail-empty", "kpis"):
        assert f'id="{element_id}"' in html


def test_web_page_has_no_inline_script_or_remote_assets() -> None:
    html = (WEB / "index.html").read_text(encoding="utf-8")
    assert "<script>" not in html
    assert not re.search(r"<(?:script|link)[^>]+https?://", html)


def test_detail_panel_hidden_rule_exists() -> None:
    """hidden 属性必须真的隐藏；否则详情面板会与空状态同时显示。"""
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    assert re.search(r"\[hidden\]\s*\{[^}]*display:\s*none\s*!important", css)


def test_app_renders_required_sections() -> None:
    js = (WEB / "app.js").read_text(encoding="utf-8")
    for marker in (
        "renderTraceOverview",
        "renderDetail",
        "renderRows",
        "开始时间",
        "持续时长",
        "内容摘要",
        "子 Agent",
    ):
        assert marker in js


def test_app_escapes_dynamic_text() -> None:
    js = (WEB / "app.js").read_text(encoding="utf-8")
    assert "const esc = " in js
    # 模型/工具返回的文本一律经 esc() 后再拼进模板。
    assert "${esc(span.name)}" in js
    assert "${esc(span.summary" in js
    assert "innerHTML = span" not in js
