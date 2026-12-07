"""通用 `trace/v1` 归一化轨迹解析。

pi 事件只是其中一种来源。任何 Agent 只要导出下面这份结构，就能复用同一个查看器，
包括 Multi-Agent / Subagent 的父子调用：`spans[].parent_id` 指向父 span 的 id。

```json
{
  "schema": "trace/v1",
  "title": "一次完整对话",
  "started_at": "2026-11-20T09:30:00Z",
  "duration_ms": 12400,
  "status": "completed",
  "agent": {"name": "supervisor", "model": "deepseek-chat"},
  "workspace": "orders-service",
  "rounds": [{"index": 1, "user": "检查订单接口"}],
  "spans": [
    {"id": "s1", "kind": "llm", "name": "supervisor", "start_ms": 0,
     "duration_ms": 1200, "status": "ok", "summary": "拆分子任务"},
    {"id": "s2", "parent_id": "s1", "kind": "subagent", "name": "security",
     "start_ms": 1200, "duration_ms": 2400, "summary": "并行安全审查"}
  ]
}
```
"""

from __future__ import annotations

from typing import Any

from .model import KINDS, Round, Span, Trace, finalize_trace
from .redact import redact_text, redact_value
from .util import flatten, json_text, number


def _as_bool(value: Any) -> bool:
    return value is True


def _clean_status(value: Any) -> str:
    text = str(value or "ok")
    return text if text in ("ok", "warning", "error", "aborted", "running") else "ok"


def _depth(span_id: str, parents: dict[str, str | None], cache: dict[str, int]) -> int:
    if span_id in cache:
        return cache[span_id]
    seen = {span_id}
    depth = 0
    current = parents.get(span_id)
    while current:
        if current in seen:  # 环：交给调用方降级处理
            return 10**6
        seen.add(current)
        depth += 1
        current = parents.get(current)
    cache[span_id] = depth
    return depth


def parse_generic_trace(data: dict[str, Any], *, trace_id: str = "trace") -> Trace:
    if not isinstance(data, dict):
        raise ValueError("轨迹必须是 JSON 对象")
    schema = data.get("schema", "trace/v1")
    if schema not in (None, "", "trace/v1"):
        raise ValueError(f"不支持的 schema：{schema}")
    raw_spans = data.get("spans")
    if not isinstance(raw_spans, list) or not raw_spans:
        raise ValueError("spans 必须是非空数组")

    warnings: list[str] = []
    if isinstance(data.get("warnings"), list):
        warnings.extend(str(item) for item in data["warnings"])

    rounds: dict[int, Round] = {}
    raw_rounds = data.get("rounds")
    if isinstance(raw_rounds, list):
        for position, item in enumerate(raw_rounds, start=1):
            if not isinstance(item, dict):
                continue
            index = int(number(item.get("index")) or position)
            rounds[index] = Round(index=index, user=flatten(redact_text(str(item.get("user") or "")), 240))

    spans: list[Span] = []
    seen_ids: set[str] = set()
    for position, item in enumerate(raw_spans, start=1):
        if not isinstance(item, dict):
            warnings.append(f"第 {position} 个 span 不是对象，已跳过")
            continue
        raw_id = item.get("id")
        span_id = str(raw_id) if raw_id not in (None, "") else f"span-{position}"
        if span_id in seen_ids:
            warnings.append(f"span id 重复：{span_id}，已重命名为 {span_id}-{position}")
            span_id = f"{span_id}-{position}"
        seen_ids.add(span_id)

        kind = str(item.get("kind") or "system")
        if kind not in KINDS:
            warnings.append(f"span {span_id} 的 kind={kind} 未知，按 system 处理")
            kind = "system"
        start = number(item.get("start_ms"))
        duration = number(item.get("duration_ms"))
        if start is None:
            warnings.append(f"span {span_id} 缺少 start_ms，按 0 处理")
            start = 0.0
        if duration is None:
            warnings.append(f"span {span_id} 缺少 duration_ms，按 0 处理")
            duration = 0.0

        status = _clean_status(item.get("status"))
        if status == "error" and _as_bool(item.get("aborted")):
            status = "aborted"
        tokens = item.get("tokens") if isinstance(item.get("tokens"), dict) else None
        cost = number(item.get("cost"))
        attributes = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
        round_index = int(number(item.get("round")) or 1)

        span = Span(
            id=span_id,
            kind=kind,
            name=str(item.get("name") or kind),
            start_ms=start,
            duration_ms=duration,
            status=status,
            parent_id=str(item["parent_id"]) if item.get("parent_id") not in (None, "") else None,
            round=round_index,
            summary=flatten(redact_text(str(item.get("summary") or "")), 240),
            input=redact_text(str(item["input"])) if item.get("input") not in (None, "") else None,
            output=redact_text(str(item["output"])) if item.get("output") not in (None, "") else None,
            error=redact_text(str(item["error"])) if item.get("error") not in (None, "") else None,
            model=str(item["model"]) if item.get("model") not in (None, "") else None,
            tokens={str(key): int(number(value) or 0) for key, value in tokens.items()} if tokens else None,
            cost=cost,
            attributes=redact_value(attributes),
        )
        if span.kind == "tool" and span.input is None:
            span.input = json_text(span.attributes) if span.attributes else None
        if round_index not in rounds:
            rounds[round_index] = Round(index=round_index, user=span.summary if span.kind == "user" else "")
        spans.append(span)

    # 父引用必须存在，且不能成环；否则降级为顶层，避免前端无限递归。
    by_id = {span.id: span for span in spans}
    parents = {span.id: span.parent_id for span in spans}
    for span in spans:
        if span.parent_id and span.parent_id not in by_id:
            warnings.append(f"span {span.id} 的 parent_id={span.parent_id} 不存在，已按顶层处理")
            span.parent_id = None
            parents[span.id] = None
        elif span.parent_id == span.id:
            warnings.append(f"span {span.id} 的 parent_id 指向自己，已按顶层处理")
            span.parent_id = None
            parents[span.id] = None
    depth_cache: dict[str, int] = {}
    for span in spans:
        if span.parent_id and _depth(span.id, parents, depth_cache) >= 10**6:
            warnings.append(f"span {span.id} 的父子关系成环，已按顶层处理")
            span.parent_id = None
            parents[span.id] = None

    duration_ms = number(data.get("duration_ms")) or 0.0
    trace = Trace(
        trace_id=str(data.get("trace_id") or trace_id),
        title=str(data.get("title") or "对话轨迹"),
        spans=spans,
        rounds=list(rounds.values()),
        agent=data.get("agent") if isinstance(data.get("agent"), dict) else {},
        workspace=str(data.get("workspace") or ""),
        source={"kind": "trace/v1", "file": str(data.get("source_file") or "")},
        started_at=str(data.get("started_at") or "") or None,
        duration_ms=duration_ms,
        status=str(data.get("status") or "completed"),
        warnings=warnings,
    )
    trace.source = {key: value for key, value in trace.source.items() if value}
    return finalize_trace(trace)
