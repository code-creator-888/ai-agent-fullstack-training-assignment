"""通用 trace/v1：多 Agent 父子调用、状态与坏数据降级。"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from traceview.generic import parse_generic_trace
from traceview.loader import load_trace_file


def test_multi_agent_sample(generic_sample) -> None:
    trace = load_trace_file(generic_sample)

    assert trace.title == "多 Agent 订单巡检 · 冲突仲裁"
    assert trace.status == "completed_with_errors"
    assert trace.duration_ms == pytest.approx(19500)
    assert trace.stats["rounds"] == 2
    assert trace.stats["llm_calls"] == 3
    assert trace.stats["tool_calls"] == 7
    assert trace.stats["errors"] == 1
    assert trace.stats["aborted"] == 1
    assert trace.stats["span_count"] == 15
    assert trace.stats["tokens"] == {"input": 24510, "output": 2622, "total": 27132}
    assert len(trace.warnings) == 2


def test_subagent_parent_chain(generic_sample) -> None:
    trace = load_trace_file(generic_sample)
    by_id = {span.id: span for span in trace.spans}

    assert by_id["sub-test"].kind == "subagent"
    assert by_id["sub-test"].parent_id == "sup-plan"
    assert by_id["test-run"].parent_id == "sub-test"
    assert by_id["test-run"].status == "error"
    assert by_id["sub-doc"].status == "aborted"
    assert by_id["sec-audit"].status == "warning"

    # 子 Agent 的工具不能挂到 supervisor 上。
    assert by_id["report-format"].parent_id == "sup-summary"


def test_spans_sorted_by_round_then_start(generic_sample) -> None:
    trace = load_trace_file(generic_sample)
    keys = [(span.round, span.start_ms) for span in trace.spans]
    assert keys == sorted(keys)
    # 同一时刻，用户输入排在模型请求之前。
    first = [span for span in trace.spans if span.round == 1 and span.start_ms == 0]
    assert [span.kind for span in first] == ["user", "llm"]


def test_user_precedes_llm_at_same_offset(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][0]["start_ms"] = 100  # 与 llm 同一时间点
    trace = parse_generic_trace(payload)
    same = [span for span in trace.spans if span.start_ms == 100]
    assert [span.kind for span in same] == ["user", "llm"]


def test_missing_parent_is_downgraded(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][2]["parent_id"] = "not-exist"
    trace = parse_generic_trace(payload)
    tool = next(span for span in trace.spans if span.id == "t1")
    assert tool.parent_id is None
    assert any("不存在" in warning for warning in trace.warnings)


def test_parent_cycle_is_downgraded(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][1]["parent_id"] = "t1"  # l1 <-> t1
    payload["spans"][2]["parent_id"] = "l1"
    trace = parse_generic_trace(payload)
    by_id = {span.id: span for span in trace.spans}
    assert by_id["l1"].parent_id is None or by_id["t1"].parent_id is None
    assert any("成环" in warning for warning in trace.warnings)


def test_self_parent_is_downgraded(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][1]["parent_id"] = "l1"
    trace = parse_generic_trace(payload)
    llm = next(span for span in trace.spans if span.id == "l1")
    assert llm.parent_id is None
    assert any("指向自己" in warning for warning in trace.warnings)


def test_duplicate_ids_are_renamed(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][1]["id"] = "u1"
    trace = parse_generic_trace(payload)
    ids = [span.id for span in trace.spans]
    assert len(ids) == len(set(ids))
    assert any("id 重复" in warning for warning in trace.warnings)


def test_unknown_kind_becomes_system(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][0]["kind"] = "alien"
    trace = parse_generic_trace(payload)
    assert trace.spans[0].kind == "system"


def test_missing_time_fields_default_to_zero(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"][1].pop("start_ms")
    payload["spans"][1].pop("duration_ms")
    trace = parse_generic_trace(payload)
    llm = next(span for span in trace.spans if span.id == "l1")
    assert llm.start_ms == 0
    assert llm.duration_ms == 0
    assert any("缺少 start_ms" in warning for warning in trace.warnings)


def test_bad_schema_rejected(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["schema"] = "trace/v9"
    with pytest.raises(ValueError):
        parse_generic_trace(payload)


def test_empty_spans_rejected(trace_payload: dict[str, Any]) -> None:
    payload = deepcopy(trace_payload)
    payload["spans"] = []
    with pytest.raises(ValueError):
        parse_generic_trace(payload)


def test_non_dict_payload_rejected() -> None:
    with pytest.raises(ValueError):
        parse_generic_trace([{"id": "x"}])  # type: ignore[arg-type]
