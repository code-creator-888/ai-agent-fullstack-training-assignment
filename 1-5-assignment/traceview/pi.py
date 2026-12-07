"""把 pi / DeepSeek Harness 的 events.jsonl 还原成可比较的时间轴。

pi 事件本身只记录了每个模型请求的 `timestamp`（开始时间）与 `durationMs`，
工具调用的结束时刻记录在 `turn_end.toolResults[].timestamp`。据此可以重建出
每一段的 [start, end]，中间的空隙如实保留（启动、调度、事件落盘开销），
不把耗时“凑”成一段连续时间。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from .model import Round, Span, Trace, finalize_trace
from .redact import redact_text, redact_value
from .util import flatten, iso_to_ms, json_text, number, text_of

# run.json 里的运行状态 → 轨迹状态
_RUN_FAILURES = {
    "timeout": "failed",
    "process_error": "failed",
    "model_error": "failed",
    "event_parse_error": "failed",
}

_TOOL_ARG_NAMES = ("path", "file_path", "pattern", "command", "query", "url", "name")


def read_jsonl(path: str | Path) -> tuple[list[dict[str, Any]], list[str]]:
    """逐行解析；坏行跳过并留下告警，不让一条脏数据毁掉整份轨迹。"""
    events: list[dict[str, Any]] = []
    warnings: list[str] = []
    path = Path(path)
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_no, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                warnings.append(f"第 {line_no} 行不是合法 JSON，已跳过：{exc.msg}")
                continue
            if isinstance(item, dict):
                events.append(item)
            else:
                warnings.append(f"第 {line_no} 行不是对象，已跳过")
    return events, warnings


def _assistant_message(event: dict[str, Any]) -> dict[str, Any] | None:
    message = event.get("message")
    if event.get("type") != "message_end" or not isinstance(message, dict):
        return None
    return message if message.get("role") == "assistant" else None


def _tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    for block in message.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "toolCall":
            calls.append(block)
    return calls


def _result_text(result: Any) -> str:
    if isinstance(result, str):
        return result
    if isinstance(result, list):
        text = text_of(result)
        return text if text else json_text(result, limit=8000)
    if isinstance(result, dict):
        if isinstance(result.get("error"), str) and result["error"]:
            return result["error"]
        content = result.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            text = text_of(content)
            if text:
                return text
        return json_text(result, limit=8000)
    return "" if result is None else str(result)


def _tool_summary(name: str, arguments: Any) -> str:
    if not isinstance(arguments, dict):
        return flatten(name, 80)
    for key in _TOOL_ARG_NAMES:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return flatten(f"{name} · {value}", 110)
    for value in arguments.values():
        if isinstance(value, (str, int, float)) and str(value):
            return flatten(f"{name} · {value}", 110)
    return flatten(name, 80)


def _usage(message: dict[str, Any]) -> tuple[dict[str, int] | None, float | None]:
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return None, None
    tokens = {
        "input": int(number(usage.get("input")) or 0),
        "output": int(number(usage.get("output")) or 0),
        "total": int(number(usage.get("totalTokens")) or 0),
    }
    if not any(tokens.values()):
        return None, None
    cost_block = usage.get("cost")
    cost = number(cost_block.get("total")) if isinstance(cost_block, dict) else None
    return tokens, cost


def _status_of(message: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    stop = message.get("stopReason")
    if stop in ("error", "aborted"):
        return "error" if stop == "error" else "aborted", {"stop_reason": stop}
    if stop in ("length", "max_tokens"):
        # 正文被截断不是正常完成，但也不是工具错误。
        return "warning", {"stop_reason": stop, "truncated": True}
    if stop == "toolUse":
        return "ok", {"stop_reason": stop}
    return "ok", {"stop_reason": stop} if stop else {}


def _workspace_name(cwd: str) -> str:
    parts = [part for part in Path(cwd).parts if part not in ("/", "")]
    if not parts:
        return ""
    return "/".join(parts[-2:]) if len(parts) >= 2 else parts[-1]


def parse_pi_events(
    events: Iterable[dict[str, Any]],
    *,
    trace_id: str = "trace",
    filename: str = "",
    run_meta: dict[str, Any] | None = None,
    meta: dict[str, Any] | None = None,
    parse_warnings: list[str] | None = None,
) -> Trace:
    """events 为已解析的事件列表；run_meta 是可选 run.json。"""
    events = [event for event in events if isinstance(event, dict)]
    run_meta = run_meta or {}
    meta = meta or {}
    warnings: list[str] = list(parse_warnings or [])

    session = next((e for e in events if e.get("type") == "session"), {})
    cwd = session.get("cwd") if isinstance(session.get("cwd"), str) else ""
    t0 = iso_to_ms(session.get("timestamp"))

    # 先扫描一次，找绝对时间基准；没有 session 时间就用最早的消息时间。
    if t0 is None:
        stamps = [
            message["timestamp"]
            for event in events
            if (message := _assistant_message(event))
            and isinstance(message.get("timestamp"), (int, float))
        ]
        t0 = min(stamps) if stamps else 0.0

    spans: list[Span] = []
    rounds: dict[int, Round] = {}
    round_index = 0
    cursor = 0.0
    pending_starts: dict[str, dict[str, Any]] = {}
    tool_ends: dict[str, dict[str, Any]] = {}
    call_parent: dict[str, str] = {}
    consumed_results: set[str] = set()
    last_llm_id: str | None = None
    aborted = False
    explicit_turns = any(event.get("type") == "turn_start" for event in events)

    def round_for(index: int) -> Round:
        if index not in rounds:
            rounds[index] = Round(index=index)
        return rounds[index]

    for event in events:
        kind = event.get("type")
        if kind == "turn_start":
            round_index += 1
            round_for(round_index)
            continue
        if kind == "agent_settled" and event.get("aborted") is True:
            aborted = True
            continue
        if kind == "tool_execution_start":
            call_id = event.get("toolCallId")
            if isinstance(call_id, str):
                pending_starts[call_id] = event
            continue
        if kind == "tool_execution_end":
            call_id = event.get("toolCallId")
            if isinstance(call_id, str):
                tool_ends[call_id] = event
            continue
        if kind != "message_end":
            continue

        message = event.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "user":
            text = text_of(message.get("content"))
            if not text:
                continue
            index = max(round_index, 1)
            marker = message.get("timestamp")
            start = float(marker) - t0 if isinstance(marker, (int, float)) else cursor
            start = max(start, 0.0)
            span = Span(
                id=f"user-{len(spans) + 1}",
                kind="user",
                name="user",
                start_ms=start,
                duration_ms=0.0,
                round=index,
                summary=flatten(redact_text(text), 240),
                output=redact_text(text),
            )
            span.attributes["timestamp_ms"] = float(marker) if isinstance(marker, (int, float)) else None
            spans.append(span)
            round_for(index).user = span.summary
            cursor = max(cursor, start)
            continue
        if role != "assistant":
            continue

        # 有的轨迹（例如手工构造的事件片段）没有 turn_start：
        # 此时每个新的 assistant 消息视为新的一轮，而不是全部塞进第 1 轮。
        if not explicit_turns and any(span.kind == "llm" and span.round == max(round_index, 1) for span in spans):
            round_index += 1

        index = max(round_index, 1)
        round_index = index  # 隐式分轮时让下一次 assistant 能继续往后推
        marker = message.get("timestamp")
        duration = number(message.get("durationMs"))
        if duration is None:
            warnings.append(f"第 {index} 轮的模型调用缺少 durationMs，按 0 处理")
            duration = 0.0
        start = float(marker) - t0 if isinstance(marker, (int, float)) else cursor
        start = max(start, 0.0)
        text = text_of(message.get("content"))
        calls = _tool_calls(message)
        status, extra = _status_of(message)
        tokens, cost = _usage(message)
        llm_id = f"llm-{sum(1 for s in spans if s.kind == 'llm') + 1}"
        summary = flatten(text, 240) if text else "（仅工具调用）"
        span = Span(
            id=llm_id,
            kind="llm",
            name="assistant",
            start_ms=start,
            duration_ms=duration,
            status=status,
            round=index,
            summary=summary,
            output=redact_text(text) if text else None,
            model=message.get("model"),
            tokens=tokens,
            cost=cost,
            attributes={
                **extra,
                "provider": message.get("provider"),
                "api": message.get("api"),
                "tool_call_count": len(calls),
                "timestamp_ms": float(marker) if isinstance(marker, (int, float)) else None,
            },
        )
        if calls:
            span.attributes["tool_calls"] = [
                {
                    "id": call.get("id"),
                    "name": call.get("name"),
                    "arguments": redact_value(call.get("arguments")),
                }
                for call in calls
            ]
            for call in calls:
                call_id = call.get("id")
                if isinstance(call_id, str):
                    call_parent[call_id] = llm_id
        spans.append(span)
        last_llm_id = llm_id
        cursor = max(cursor, start + duration)
        round_for(index)

    def add_tool(
        call_id: str,
        name: str,
        *,
        end: float,
        duration: float,
        is_error: bool,
        output: Any,
        start_event: dict[str, Any] | None,
        fallback_round: int,
        fallback_parent: str | None,
        timestamp_ms: float | None,
    ) -> None:
        nonlocal cursor
        start = max(end - max(duration, 0.0), 0.0)
        arguments = start_event.get("args") if isinstance(start_event, dict) else None
        text = _result_text(output)
        parent = call_parent.get(call_id) or fallback_parent
        parent_span = next((s for s in spans if s.id == parent), None)
        round_index_value = parent_span.round if parent_span else fallback_round
        span = Span(
            id=f"tool-{call_id}" if call_id else f"tool-{len(spans) + 1}",
            kind="tool",
            name=name,
            start_ms=start,
            duration_ms=duration,
            status="error" if is_error else "ok",
            parent_id=parent,
            round=round_index_value,
            summary=_tool_summary(name, arguments),
            input=json_text(redact_value(arguments)) if arguments is not None else None,
            output=redact_text(text) if text else None,
            error=redact_text(text) if is_error and text else ("工具返回错误" if is_error else None),
            attributes={
                "tool_call_id": call_id,
                "timestamp_ms": timestamp_ms,
                "is_error": bool(is_error),
            },
        )
        spans.append(span)
        round_for(round_index_value)
        cursor = max(cursor, end)

    # 1) 优先使用 turn_end.toolResults：它同时带 toolCallId、timestamp、durationMs。
    turn_index = 0
    for event in events:
        if event.get("type") == "turn_start":
            turn_index += 1
            continue
        if event.get("type") != "turn_end":
            continue
        results = event.get("toolResults")
        if not isinstance(results, list):
            continue
        for result in results:
            if not isinstance(result, dict):
                continue
            call_id = result.get("toolCallId")
            if not isinstance(call_id, str) or call_id in consumed_results:
                continue
            timestamp = number(result.get("timestamp"))
            duration = number(result.get("durationMs")) or 0.0
            end = (timestamp - t0) if timestamp is not None else cursor
            end = max(end, 0.0)
            add_tool(
                call_id,
                str(result.get("toolName") or "tool"),
                end=end,
                duration=duration,
                is_error=result.get("isError") is True,
                output=result.get("content"),
                start_event=pending_starts.get(call_id),
                fallback_round=max(turn_index, round_index, 1),
                fallback_parent=last_llm_id,
                timestamp_ms=timestamp,
            )
            consumed_results.add(call_id)

    # 2) 只有执行结束、没有 turn_end 的情况也要保留（如轨迹被截断）。
    for call_id, end_event in tool_ends.items():
        if call_id in consumed_results:
            continue
        timestamp = number(end_event.get("timestamp"))
        duration = number(end_event.get("durationMs")) or 0.0
        end = (timestamp - t0) if timestamp is not None else cursor
        add_tool(
            call_id,
            str(end_event.get("toolName") or "tool"),
            end=max(end, 0.0),
            duration=duration,
            is_error=end_event.get("isError") is True,
            output=end_event.get("result"),
            start_event=pending_starts.get(call_id),
            fallback_round=max(round_index, 1),
            fallback_parent=last_llm_id,
            timestamp_ms=timestamp,
        )
        consumed_results.add(call_id)

    # 3) 只有开始、没有结束：标成 running，绝不假装成功。
    for call_id, start_event in pending_starts.items():
        if call_id in consumed_results:
            continue
        name = str(start_event.get("toolName") or "tool")
        span = Span(
            id=f"tool-{call_id}",
            kind="tool",
            name=name,
            start_ms=cursor,
            duration_ms=0.0,
            status="running",
            parent_id=call_parent.get(call_id) or last_llm_id,
            round=max(round_index, 1),
            summary=_tool_summary(name, start_event.get("args")),
            input=json_text(redact_value(start_event.get("args"))),
            attributes={"tool_call_id": call_id, "is_error": False},
        )
        spans.append(span)
        round_for(span.round)
        warnings.append(f"工具 {name}（{call_id}）只有开始事件、没有结束事件，状态标为 running")

    if not events:
        warnings.append("事件流为空，无法还原对话")
    if not any(span.kind == "llm" for span in spans):
        warnings.append("没有找到任何模型调用（message_end / assistant）")

    first_user = next((s.summary for s in spans if s.kind == "user" and s.summary), "")
    title = str(meta.get("title") or "").strip() or (f"{flatten(first_user, 56)} · pi 对话" if first_user else "pi 对话轨迹")
    model = next((span.model for span in spans if span.kind == "llm" and span.model), None)
    agent = {
        "name": str(meta.get("agent") or "pi"),
        "version": run_meta.get("config", {}).get("pi_version") if isinstance(run_meta.get("config"), dict) else None,
        "model": model or (run_meta.get("config", {}) or {}).get("model_requested"),
    }
    run_status = str(run_meta.get("status") or "")
    status = "aborted" if aborted else _RUN_FAILURES.get(run_status, "completed")
    if run_status in ("exited", "") and not aborted:
        status = "completed"

    duration_ms = number(run_meta.get("latency_seconds"))
    duration_ms = duration_ms * 1000.0 if duration_ms is not None else 0.0

    trace = Trace(
        trace_id=trace_id,
        title=title,
        spans=spans,
        rounds=list(rounds.values()),
        agent={key: value for key, value in agent.items() if value},
        workspace=str(meta.get("workspace") or _workspace_name(cwd)),
        source={
            "kind": "pi-events",
            "file": filename,
            "run_id": run_meta.get("run_id"),
            "run_status": run_status or None,
            "note": meta.get("description"),
        },
        started_at=str(session.get("timestamp") or "") or None,
        duration_ms=duration_ms,
        status=status,
        warnings=warnings,
    )
    trace.source = {key: value for key, value in trace.source.items() if value not in (None, "")}
    return finalize_trace(trace)


def parse_pi_file(
    path: str | Path,
    *,
    run_path: str | Path | None = None,
    meta_path: str | Path | None = None,
    trace_id: str | None = None,
) -> Trace:
    """便捷入口：从 events.jsonl（可带同名 run.json / meta.json）解析。"""
    path = Path(path)
    events, warnings = read_jsonl(path)
    run_meta = _read_json(run_path) if run_path else None
    meta = _read_json(meta_path) if meta_path else None
    return parse_pi_events(
        events,
        trace_id=trace_id or path.name.split(".")[0],
        filename=path.name,
        run_meta=run_meta,
        meta=meta,
        parse_warnings=warnings,
    )


def _read_json(path: str | Path) -> dict[str, Any]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}
