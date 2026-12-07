"""pi events.jsonl 还原：时间、轮次、父子关系与状态。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from traceview.loader import load_trace_file
from traceview.pi import parse_pi_events

SESSION_TS = "2026-10-14T14:52:02.310Z"
T0_MS = 1791989522310  # SESSION_TS 的 epoch 毫秒


def _session() -> dict:
    return {"type": "session", "timestamp": SESSION_TS, "cwd": "/workspace/project"}


def _assistant(
    *,
    timestamp: float,
    duration: float,
    text: str = "好的",
    calls: list[dict] | None = None,
    stop_reason: str = "stop",
    usage: dict | None = None,
) -> dict:
    content: list[dict] = [{"type": "text", "text": text}]
    for call in calls or []:
        content.append({"type": "toolCall", **call})
    message = {
        "role": "assistant",
        "content": content,
        "timestamp": timestamp,
        "durationMs": duration,
        "stopReason": stop_reason,
        "model": "deepseek-chat",
    }
    if usage:
        message["usage"] = usage
    return {"type": "message_end", "message": message}


def _user(timestamp: float, text: str) -> dict:
    return {
        "type": "message_end",
        "message": {"role": "user", "content": [{"type": "text", "text": text}], "timestamp": timestamp},
    }


# ---------------------------------------------------------------- 真实样本
def test_real_sample_timeline(pi_sample: Path) -> None:
    trace = load_trace_file(pi_sample)

    assert trace.trace_id == "login-orders-session"
    assert trace.status == "completed_with_errors"
    assert trace.started_at == SESSION_TS
    assert trace.duration_ms == pytest.approx(59814.0)
    assert trace.warnings == []

    stats = trace.stats
    assert stats["rounds"] == 8
    assert stats["llm_calls"] == 8
    assert stats["tool_calls"] == 7
    assert stats["user_messages"] == 1
    assert stats["errors"] == 2
    assert stats["aborted"] == 0
    assert stats["span_count"] == 16
    assert stats["tokens"] == {"input": 88441, "output": 694, "total": 89135}
    assert stats["cost"] == pytest.approx(0.02347863)


def test_real_sample_starts_are_absolute_offsets(pi_sample: Path) -> None:
    trace = load_trace_file(pi_sample)
    by_id = {span.id: span for span in trace.spans}

    # 用户输入：session 之后 145ms；模型请求：message.timestamp - session.timestamp。
    assert by_id["user-1"].start_ms == pytest.approx(145.0)
    assert by_id["llm-1"].start_ms == pytest.approx(159.0)
    assert by_id["llm-1"].duration_ms == pytest.approx(5872.0)

    # 工具结束时刻来自 turn_end.toolResults[].timestamp，start = end - duration。
    tool = by_id["tool-call_AExJJ8ELWd1hUW4Gthod4PKX"]
    assert tool.start_ms == pytest.approx(6034.0)
    assert tool.duration_ms == pytest.approx(3.0)
    assert tool.end_ms == pytest.approx(6037.0)


def test_real_sample_tool_parents_and_rounds(pi_sample: Path) -> None:
    trace = load_trace_file(pi_sample)
    by_id = {span.id: span for span in trace.spans}

    tool = by_id["tool-call_AExJJ8ELWd1hUW4Gthod4PKX"]
    assert tool.parent_id == "llm-1"
    assert tool.round == 1
    assert by_id[tool.parent_id].round == 1

    # 每个工具都挂在发起它的那次模型请求下，不会全挂到最后一个 llm。
    for span in trace.spans:
        if span.kind != "tool":
            continue
        assert span.parent_id in by_id
        assert by_id[span.parent_id].kind == "llm"

    assert [round_.index for round_ in trace.rounds] == list(range(1, 9))
    assert trace.rounds[0].user.startswith("检查登录订单列表")
    # 其余轮次由工具结果回传自动推进，不重复展示用户输入。
    assert [round_.user for round_ in trace.rounds[1:]] == [""] * 7


def test_real_sample_error_text_is_plain(pi_sample: Path) -> None:
    trace = load_trace_file(pi_sample)
    tool = next(span for span in trace.spans if span.status == "error")
    assert tool.error == (
        "ENOENT: no such file or directory, access '/workspace/project/src/pages/loginOrders.tsx'"
    )
    # 之前会把 [{'type': 'text', ...}] 的 Python repr 直接塞进错误信息。
    assert "type': 'text'" not in tool.error
    assert "ENOENT" in tool.output


# ---------------------------------------------------------------- 边界情况
def test_turn_start_drives_rounds() -> None:
    events = [
        _session(),
        {"type": "turn_start"},
        _user(T0_MS + 100, "第一轮"),
        _assistant(timestamp=T0_MS + 120, duration=500),
        {"type": "turn_start"},
        _assistant(timestamp=T0_MS + 700, duration=300),
    ]
    trace = parse_pi_events(events)
    assert len(trace.rounds) == 2
    assert [span.round for span in trace.spans if span.kind == "llm"] == [1, 2]


def test_without_turn_start_each_assistant_is_a_round() -> None:
    events = [
        _session(),
        _user(T0_MS + 100, "看一下"),
        _assistant(timestamp=T0_MS + 120, duration=500),
        _assistant(timestamp=T0_MS + 700, duration=300),
    ]
    trace = parse_pi_events(events)
    assert len(trace.rounds) == 2
    assert [span.round for span in trace.spans if span.kind == "llm"] == [1, 2]


def test_truncated_answer_is_warning_not_success() -> None:
    events = [
        _session(),
        _assistant(timestamp=T0_MS, duration=900, text="半句话", stop_reason="length"),
    ]
    trace = parse_pi_events(events)
    llm = next(span for span in trace.spans if span.kind == "llm")
    assert llm.status == "warning"
    assert llm.attributes["truncated"] is True
    assert llm.attributes["stop_reason"] == "length"


def test_tool_without_end_is_running() -> None:
    events = [
        _session(),
        {"type": "turn_start"},
        _assistant(
            timestamp=T0_MS + 10,
            duration=100,
            calls=[{"id": "call-1", "name": "bash", "arguments": {"command": "sleep 9"}}],
            stop_reason="toolUse",
        ),
        {"type": "tool_execution_start", "toolCallId": "call-1", "toolName": "bash", "args": {"command": "sleep 9"}},
    ]
    trace = parse_pi_events(events)
    tool = next(span for span in trace.spans if span.kind == "tool")
    assert tool.status == "running"
    assert tool.duration_ms == 0
    assert any("running" in warning for warning in trace.warnings)


def test_aborted_session_marks_trace_aborted() -> None:
    events = [
        _session(),
        _assistant(timestamp=T0_MS, duration=100, stop_reason="aborted"),
        {"type": "agent_settled", "aborted": True},
    ]
    trace = parse_pi_events(events)
    assert trace.status == "aborted"
    assert trace.stats["aborted"] == 1


def test_bad_json_line_is_skipped_with_warning(tmp_path: Path) -> None:
    path = tmp_path / "broken.events.jsonl"
    path.write_text(
        json.dumps(_session()) + "\n{not json}\n" + json.dumps(_assistant(timestamp=T0_MS, duration=10)) + "\n",
        encoding="utf-8",
    )
    trace = load_trace_file(path)
    assert trace.stats["llm_calls"] == 1
    assert any("不是合法 JSON" in warning for warning in trace.warnings)


def test_missing_duration_is_reported() -> None:
    event = _assistant(timestamp=T0_MS, duration=0)
    event["message"].pop("durationMs")
    trace = parse_pi_events([_session(), event])
    assert any("缺少 durationMs" in warning for warning in trace.warnings)


def test_run_json_failure_status() -> None:
    trace = parse_pi_events([_session(), _assistant(timestamp=T0_MS, duration=10)], run_meta={"status": "timeout"})
    assert trace.status == "failed"
