"""轨迹发现与加载：样本目录、单文件导入、HTTP 上传共用一套入口。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .generic import parse_generic_trace
from .model import Trace
from .pi import parse_pi_events, parse_pi_file, read_jsonl

_EVENTS_SUFFIX = ".events.jsonl"
_TRACE_SUFFIX = ".trace.json"


class TraceError(ValueError):
    """输入不是可识别的轨迹。"""


class TraceRegistry:
    """扫描目录并缓存解析结果；mtime 变化才重新解析。"""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory).resolve()
        self._cache: dict[str, tuple[tuple[float, int], Trace]] = {}
        self._extra: dict[str, Path] = {}

    # -- 发现 -------------------------------------------------------------
    def _sources(self) -> dict[str, Path]:
        sources: dict[str, Path] = {}
        if self.directory.is_dir():
            for path in sorted(self.directory.iterdir()):
                if not path.is_file():
                    continue
                if path.name.startswith("."):
                    continue
                if path.name.endswith(_EVENTS_SUFFIX):
                    sources[path.name[: -len(_EVENTS_SUFFIX)]] = path
                elif path.name.endswith(_TRACE_SUFFIX):
                    sources[path.name[: -len(_TRACE_SUFFIX)]] = path
        sources.update(self._extra)
        return sources

    def _signature(self, path: Path) -> tuple[float, int]:
        stat = path.stat()
        return stat.st_mtime, stat.st_size

    def add_file(self, path: str | Path, trace_id: str | None = None) -> str:
        """把任意路径注册进当前查看器（CLI --events 使用）。"""
        resolved = Path(path).resolve(strict=True)
        if not resolved.is_file():
            raise TraceError(f"不是文件：{resolved}")
        if trace_id is None:
            name = resolved.name
            trace_id = name.replace(_EVENTS_SUFFIX, "").replace(_TRACE_SUFFIX, "")
            trace_id = Path(trace_id).stem or "trace"
        self._extra[trace_id] = resolved
        return trace_id

    def list(self) -> list[dict[str, Any]]:
        items = []
        for trace_id, path in self._sources().items():
            try:
                trace = self.get(trace_id)
            except (TraceError, OSError, ValueError, json.JSONDecodeError):
                continue
            items.append(trace.summary())
        return items

    def get(self, trace_id: str) -> Trace:
        sources = self._sources()
        if trace_id not in sources:
            raise TraceError(f"未找到轨迹：{trace_id}")
        path = sources[trace_id]
        signature = self._signature(path)
        cached = self._cache.get(trace_id)
        if cached and cached[0] == signature:
            return cached[1]
        trace = load_trace_file(path, trace_id=trace_id)
        self._cache[trace_id] = (signature, trace)
        return trace

    # -- 上传 -------------------------------------------------------------
    def parse_payload(self, payload: bytes | str, filename: str = "") -> Trace:
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        if not text.strip():
            raise TraceError("内容为空")
        digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
        source_name = Path(filename).name if filename else "uploaded-trace"
        suffix = ".trace.json" if source_name.endswith(_TRACE_SUFFIX) else ".events.jsonl"
        name = source_name[: -len(suffix)] if source_name.endswith(suffix) else source_name
        trace_id = f"{name or 'uploaded'}-{digest}"

        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            try:
                data = json.loads(stripped)
            except json.JSONDecodeError:
                # 整个文本不是单个 JSON，按 JSONL 处理。
                return self._parse_events_text(text, trace_id, source_name)
            if isinstance(data, list):
                return self._parse_events_list(data, trace_id, source_name, filename)
            if not isinstance(data, dict):
                raise TraceError("顶层必须是对象或数组")
            if isinstance(data.get("spans"), list):
                return parse_generic_trace({**data, "source_file": source_name}, trace_id=trace_id)
            if isinstance(data.get("events"), list):
                return self._parse_events_list(data["events"], trace_id, source_name, filename)
            if data.get("type") in ("session", "turn_start", "message_end"):
                return self._parse_events_list([data], trace_id, source_name, filename)
            raise TraceError("JSON 中既没有 spans，也不是 pi 事件流")
        return self._parse_events_text(text, trace_id, source_name)

    def _parse_events_text(self, text: str, trace_id: str, filename: str) -> Trace:
        warnings: list[str] = []
        events: list[dict[str, Any]] = []
        for line_no, line in enumerate(text.splitlines(), start=1):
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
        if not events:
            raise TraceError("没有解析到任何事件")
        return parse_pi_events(
            events,
            trace_id=trace_id,
            filename=filename,
            parse_warnings=warnings,
        )

    def _parse_events_list(
        self,
        events: list[Any],
        trace_id: str,
        filename: str,
        original_name: str,
    ) -> Trace:
        clean = [event for event in events if isinstance(event, dict)]
        if not clean:
            raise TraceError("events 数组中没有任何对象")
        return parse_pi_events(clean, trace_id=trace_id, filename=original_name or filename)


def load_trace_file(path: str | Path, *, trace_id: str | None = None) -> Trace:
    """按文件名与内容识别 pi 事件流或 trace/v1。"""
    path = Path(path)
    if not path.is_file():
        raise TraceError(f"文件不存在：{path}")
    if path.name.endswith(_EVENTS_SUFFIX):
        stem = path.name[: -len(_EVENTS_SUFFIX)]
        run_path = path.with_name(f"{stem}.run.json")
        meta_path = path.with_name(f"{stem}.meta.json")
        return parse_pi_file(
            path,
            run_path=run_path if run_path.is_file() else None,
            meta_path=meta_path if meta_path.is_file() else None,
            trace_id=trace_id or stem,
        )
    if path.name.endswith(_TRACE_SUFFIX):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise TraceError(f"JSON 解析失败：{exc.msg}") from exc
        meta_path = path.with_name(path.name[: -len(_TRACE_SUFFIX)] + ".meta.json")
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                meta = {}
            if isinstance(meta, dict):
                data = {**data, **{key: value for key, value in meta.items() if key not in data}}
        return parse_generic_trace(data, trace_id=trace_id or path.name[: -len(_TRACE_SUFFIX)])

    # 后缀不认识：看内容。
    text = path.read_text(encoding="utf-8", errors="replace")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("spans"), list):
            return parse_generic_trace(data, trace_id=trace_id or path.stem)
    events, warnings = read_jsonl(path)
    if not events:
        raise TraceError("无法识别的轨迹文件（既不是 trace/v1，也不是 pi events.jsonl）")
    return parse_pi_events(
        events,
        trace_id=trace_id or path.stem,
        filename=path.name,
        parse_warnings=warnings,
    )
