"""轨迹数据模型：一次完整对话 = 若干轮次 + 有序调用区间。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

KINDS = ("llm", "tool", "user", "system", "subagent")
STATUSES = ("ok", "warning", "error", "aborted", "running")
# 同一时间点上先用户输入、再模型请求，随后子 Agent 与工具。
KIND_ORDER = {"user": 0, "llm": 1, "subagent": 2, "tool": 3, "system": 4}


@dataclass
class Span:
    """一次调用（模型请求 / 工具执行 / 用户输入 / 子 Agent）。"""

    id: str
    kind: str
    name: str
    start_ms: float
    duration_ms: float
    status: str = "ok"
    parent_id: str | None = None
    round: int = 1
    summary: str = ""
    input: str | None = None
    output: str | None = None
    error: str | None = None
    model: str | None = None
    tokens: dict[str, int] | None = None
    cost: float | None = None
    attributes: dict[str, Any] = field(default_factory=dict)

    @property
    def end_ms(self) -> float:
        return self.start_ms + max(self.duration_ms, 0.0)

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "start_ms": round(self.start_ms, 3),
            "duration_ms": round(max(self.duration_ms, 0.0), 3),
            "status": self.status,
            "parent_id": self.parent_id,
            "round": self.round,
            "summary": self.summary,
        }
        for key in ("input", "output", "error", "model", "tokens", "cost"):
            value = getattr(self, key)
            if value not in (None, "", {}):
                data[key] = value
        if self.attributes:
            data["attributes"] = self.attributes
        return data


@dataclass
class Round:
    index: int
    user: str = ""
    start_ms: float = 0.0
    end_ms: float = 0.0
    span_ids: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "user": self.user,
            "start_ms": round(self.start_ms, 3),
            "end_ms": round(self.end_ms, 3),
            "span_ids": list(self.span_ids),
        }


@dataclass
class Trace:
    """归一化后的对话轨迹，前端只消费这一份结构。"""

    trace_id: str
    title: str
    spans: list[Span] = field(default_factory=list)
    rounds: list[Round] = field(default_factory=list)
    agent: dict[str, Any] = field(default_factory=dict)
    workspace: str = ""
    source: dict[str, Any] = field(default_factory=dict)
    started_at: str | None = None
    duration_ms: float = 0.0
    status: str = "completed"
    warnings: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    schema: str = "trace/v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "trace_id": self.trace_id,
            "title": self.title,
            "agent": self.agent,
            "workspace": self.workspace,
            "source": self.source,
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 3),
            "status": self.status,
            "warnings": self.warnings,
            "stats": self.stats,
            "rounds": [round_.to_dict() for round_ in self.rounds],
            "spans": [span.to_dict() for span in self.spans],
        }

    def summary(self) -> dict[str, Any]:
        """列表页需要的轻量元信息。"""
        return {
            "id": self.trace_id,
            "title": self.title,
            "agent": self.agent,
            "workspace": self.workspace,
            "source": self.source,
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 3),
            "status": self.status,
            "warnings": len(self.warnings),
            "stats": self.stats,
        }


def finalize_trace(trace: Trace) -> Trace:
    """重算轮次边界、统计与总时长；所有解析器最后都走这里。"""
    trace.spans.sort(key=lambda span: (span.round, span.start_ms, KIND_ORDER.get(span.kind, 9)))
    for span in trace.spans:
        if span.kind not in KINDS:
            span.kind = "system"
        if span.status not in STATUSES:
            span.status = "ok"
        span.duration_ms = max(span.duration_ms, 0.0)
        span.start_ms = max(span.start_ms, 0.0)

    by_round: dict[int, list[Span]] = {}
    for span in trace.spans:
        by_round.setdefault(span.round, []).append(span)

    existing = {round_.index: round_ for round_ in trace.rounds}
    indexes = sorted(set(existing) | set(by_round))
    rounds: list[Round] = []
    for index in indexes:
        spans = by_round.get(index, [])
        round_ = existing.get(index, Round(index=index))
        if not round_.user:
            for span in spans:
                if span.kind == "user" and span.summary:
                    round_.user = span.summary
                    break
        if spans:
            round_.start_ms = min(span.start_ms for span in spans)
            round_.end_ms = max(span.end_ms for span in spans)
        round_.span_ids = [span.id for span in spans]
        rounds.append(round_)
    trace.rounds = rounds

    llm_calls = sum(1 for span in trace.spans if span.kind == "llm")
    tool_calls = sum(1 for span in trace.spans if span.kind == "tool")
    errors = sum(1 for span in trace.spans if span.status == "error")
    aborted = sum(1 for span in trace.spans if span.status == "aborted")
    tokens = {"input": 0, "output": 0, "total": 0}
    cost = 0.0
    has_cost = False
    for span in trace.spans:
        if span.tokens:
            tokens["input"] += int(span.tokens.get("input") or 0)
            tokens["output"] += int(span.tokens.get("output") or 0)
            tokens["total"] += int(span.tokens.get("total") or 0)
        if isinstance(span.cost, (int, float)):
            cost += float(span.cost)
            has_cost = True

    timeline_end = max((span.end_ms for span in trace.spans), default=0.0)
    if trace.duration_ms <= 0:
        trace.duration_ms = timeline_end
    elif trace.duration_ms + 1 < timeline_end:
        trace.warnings.append(
            f"记录的总时长 {trace.duration_ms:.0f}ms 小于时间轴跨度 {timeline_end:.0f}ms，已按时间轴跨度显示"
        )
        trace.duration_ms = timeline_end

    trace.stats = {
        "rounds": len(trace.rounds),
        "llm_calls": llm_calls,
        "tool_calls": tool_calls,
        "user_messages": sum(1 for span in trace.spans if span.kind == "user"),
        "errors": errors,
        "aborted": aborted,
        "tokens": tokens,
        "cost": round(cost, 8) if has_cost else None,
        "span_count": len(trace.spans),
    }
    if trace.status in ("completed", "ok") and (errors or aborted):
        trace.status = "aborted" if aborted else "completed_with_errors"
    return trace
