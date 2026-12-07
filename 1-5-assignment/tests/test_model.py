"""归一化模型的统计、排序与总时长兜底。"""

from __future__ import annotations

import pytest

from traceview.model import Round, Span, Trace, finalize_trace


def _span(span_id: str, kind: str, start: float, duration: float, **kwargs) -> Span:
    return Span(id=span_id, kind=kind, name=span_id, start_ms=start, duration_ms=duration, **kwargs)


def test_stats_and_status() -> None:
    trace = Trace(
        trace_id="t",
        title="t",
        spans=[
            _span("l1", "llm", 0, 100, tokens={"input": 3, "output": 2, "total": 5}, cost=0.5),
            _span("t1", "tool", 100, 50, status="error", parent_id="l1"),
            _span("t2", "tool", 160, 20, status="aborted", parent_id="l1"),
        ],
    )
    finalize_trace(trace)

    assert trace.stats["llm_calls"] == 1
    assert trace.stats["tool_calls"] == 2
    assert trace.stats["errors"] == 1
    assert trace.stats["aborted"] == 1
    assert trace.stats["tokens"] == {"input": 3, "output": 2, "total": 5}
    assert trace.stats["cost"] == pytest.approx(0.5)
    assert trace.stats["span_count"] == 3
    assert trace.status == "aborted"
    assert trace.duration_ms == pytest.approx(180)


def test_completed_with_errors() -> None:
    trace = Trace(trace_id="t", title="t", spans=[_span("t1", "tool", 0, 10, status="error")])
    finalize_trace(trace)
    assert trace.status == "completed_with_errors"


def test_duration_shorter_than_timeline_is_corrected() -> None:
    trace = Trace(trace_id="t", title="t", spans=[_span("l1", "llm", 0, 2000)], duration_ms=500)
    finalize_trace(trace)
    assert trace.duration_ms == pytest.approx(2000)
    assert any("小于时间轴跨度" in warning for warning in trace.warnings)


def test_recorded_duration_wins_when_longer() -> None:
    trace = Trace(trace_id="t", title="t", spans=[_span("l1", "llm", 0, 500)], duration_ms=3000)
    finalize_trace(trace)
    assert trace.duration_ms == pytest.approx(3000)
    assert trace.warnings == []


def test_round_bounds_and_user_text() -> None:
    trace = Trace(
        trace_id="t",
        title="t",
        rounds=[Round(index=2)],
        spans=[
            _span("u1", "user", 10, 0, round=1, summary="第一问"),
            _span("l1", "llm", 20, 100, round=1),
            _span("u2", "user", 500, 0, round=2, summary="第二问"),
            _span("l2", "llm", 520, 200, round=2),
        ],
    )
    finalize_trace(trace)
    assert [round_.index for round_ in trace.rounds] == [1, 2]
    assert trace.rounds[0].user == "第一问"
    assert trace.rounds[1].user == "第二问"
    assert (trace.rounds[0].start_ms, trace.rounds[0].end_ms) == (10, 120)
    assert trace.rounds[1].span_ids == ["u2", "l2"]


def test_unknown_kind_and_status_normalized() -> None:
    trace = Trace(trace_id="t", title="t", spans=[_span("x", "alien", -5, -10, status="weird")])
    finalize_trace(trace)
    span = trace.spans[0]
    assert span.kind == "system"
    assert span.status == "ok"
    assert span.start_ms == 0
    assert span.duration_ms == 0


def test_same_start_order_user_then_llm_then_tool() -> None:
    trace = Trace(
        trace_id="t",
        title="t",
        spans=[
            _span("tool", "tool", 0, 10),
            _span("llm", "llm", 0, 10),
            _span("user", "user", 0, 0),
        ],
    )
    finalize_trace(trace)
    assert [span.id for span in trace.spans] == ["user", "llm", "tool"]


def test_to_dict_omits_empty_fields() -> None:
    trace = Trace(trace_id="t", title="标题", spans=[_span("l1", "llm", 0, 1, summary="摘要")])
    finalize_trace(trace)
    data = trace.to_dict()
    assert data["schema"] == "trace/v1"
    assert data["spans"][0]["summary"] == "摘要"
    assert "input" not in data["spans"][0]
    assert data["stats"]["llm_calls"] == 1
