"""append-only 审计账本：一行一条 JSON，哈希链证明没有被回填或改写。

作业要求（必须交付 · audit.py）：*append-only 记录放行、拒绝、审批、执行和结果，
能按 run_id、tool_call_id 还原决策链*。

设计要点：
- **只追加**：文件以 `O_APPEND` 打开，进程崩溃也不会截断已有行；
- **可证伪**：每行带 `prev_hash` 与 `hash`，`verify()` 一旦发现断链即抛错，
  "偷偷改一条历史记录"不可能不留下痕迹；
- **可还原**：`decision_chain(run_id, tool_call_id)` 按 seq 顺序返回这条调用的
  gate 判定 → 审批 → sandbox → 执行结果，A2 要求的"能互相关联"就是它。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Iterable, Iterator


class AuditEvent(StrEnum):
    """审计事件类型。阶段前缀（guard/approval/sandbox/exec/state）就是决策链的顺序。"""

    GUARD_ALLOW = "guard.allow"
    GUARD_DENY = "guard.deny"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_GRANTED = "approval.granted"
    APPROVAL_DENIED = "approval.denied"
    APPROVAL_CONSUMED = "approval.consumed"
    SANDBOX_DENY = "sandbox.deny"
    EXEC_START = "exec.start"
    EXEC_OK = "exec.ok"
    EXEC_ERROR = "exec.error"
    CHECKPOINT_SAVED = "checkpoint.saved"
    CHECKPOINT_LOADED = "checkpoint.loaded"
    STATE_CHANGED = "state.changed"
    RUN_STOP = "run.stop"


class AuditTampered(RuntimeError):
    """哈希链断裂：历史记录被改写、删除或插入。"""


# 事件前缀 → 汇总阶段。`guard.*` 是 Gate 的判定事件，必须落进 gate 桶，
# 否则 A2 要求的"Gate 阶段留痕"会静默丢失；checkpoint/run 事件归到 state。
STAGE_OF_PREFIX: dict[str, str] = {
    "guard": "gate",
    "approval": "approval",
    "sandbox": "sandbox",
    "exec": "exec",
    "state": "state",
    "checkpoint": "state",
    "run": "state",
}


@dataclass(slots=True)
class AuditRecord:
    """一条审计记录。字段名对齐验收表 A1 的 rule / decision / actor / toolCallId。"""

    seq: int
    run_id: str
    event: str
    ts: float = field(default_factory=time.time)
    actor: str = "harness"
    rule: str = "NONE"
    decision: str = "allow"
    code: str = "OK"
    tool_name: str = ""
    tool_call_id: str = ""
    digest: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    prev_hash: str = ""
    hash: str = ""

    @property
    def toolCallId(self) -> str:
        """验收表里写的是 `toolCallId`，Python 侧统一用 snake_case，这里给出别名。"""

        return self.tool_call_id

    def payload(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": round(self.ts, 6),
            "run_id": self.run_id,
            "event": self.event,
            "actor": self.actor,
            "rule": self.rule,
            "decision": self.decision,
            "code": self.code,
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "digest": self.digest,
            "detail": self.detail,
            "prev_hash": self.prev_hash,
        }

    def to_dict(self) -> dict[str, Any]:
        """落盘形态：同时给出 `toolCallId` 别名，方便按验收表字段名检索。"""

        data = self.payload()
        data["hash"] = self.hash
        data["toolCallId"] = self.tool_call_id
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AuditRecord:
        known = {f for f in cls.__slots__}
        return cls(**{key: value for key, value in data.items() if key in known})


def _digest(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    """append-only 审计日志。所有写入串行化，读取按需回放。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self._seq = sum(1 for _ in self._iter_lines())
        self._last_hash = self._tail_hash()

    # ---------- 写入 ----------

    def append(
        self,
        run_id: str,
        event: AuditEvent | str,
        *,
        actor: str = "harness",
        rule: str = "NONE",
        decision: str = "allow",
        code: str = "OK",
        tool_name: str = "",
        tool_call_id: str = "",
        digest: str = "",
        detail: dict[str, Any] | None = None,
    ) -> AuditRecord:
        record = AuditRecord(
            seq=self._seq + 1,
            run_id=run_id,
            event=str(event),
            actor=actor,
            rule=rule,
            decision=decision,
            code=code,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            digest=digest,
            detail=dict(detail or {}),
            prev_hash=self._last_hash,
        )
        record.hash = _digest(record.payload())
        line = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True)

        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

        self._seq = record.seq
        self._last_hash = record.hash
        return record

    # ---------- 读取 ----------

    def _iter_lines(self) -> Iterator[str]:
        with self.path.open(encoding="utf-8") as handle:
            for line in handle:
                if line.strip():
                    yield line

    def _tail_hash(self) -> str:
        last = ""
        for line in self._iter_lines():
            record = AuditRecord.from_dict(json.loads(line))
            last = record.hash
        return last

    def records(self, run_id: str | None = None) -> list[AuditRecord]:
        items = [AuditRecord.from_dict(json.loads(line)) for line in self._iter_lines()]
        if run_id is not None:
            items = [record for record in items if record.run_id == run_id]
        return items

    def by_tool_call(self, tool_call_id: str, *, run_id: str | None = None) -> list[AuditRecord]:
        return [
            record
            for record in self.records(run_id)
            if record.tool_call_id == tool_call_id
        ]

    def decision_chain(self, run_id: str, tool_call_id: str) -> list[AuditRecord]:
        """A1/A2：一次调用从 Gate 判定到执行结果的完整链路，按发生顺序。"""

        return sorted(self.by_tool_call(tool_call_id, run_id=run_id), key=lambda record: record.seq)

    def run_summary(self, run_id: str) -> dict[str, Any]:
        """A2：把 gate / sandbox / state / approval / exec 各自留痕汇总到一处。"""

        records = self.records(run_id)
        stages: dict[str, list[dict[str, Any]]] = {
            "gate": [],
            "approval": [],
            "sandbox": [],
            "state": [],
            "exec": [],
        }
        for record in records:
            stage = STAGE_OF_PREFIX.get(record.event.split(".")[0])
            if stage is None:
                continue
            stages[stage].append(
                {
                    "seq": record.seq,
                    "event": record.event,
                    "rule": record.rule,
                    "decision": record.decision,
                    "code": record.code,
                    "tool_call_id": record.tool_call_id,
                }
            )
        return {
            "run_id": run_id,
            "total": len(records),
            "stages": stages,
            # 一次调用可能留下两条 deny（sandbox 拒绝 + gate 判定），按调用去重
            "denied": list(
                dict.fromkeys(record.tool_call_id for record in records if record.decision == "deny")
            ),
            "approved": [
                record.detail.get("approval_id", "")
                for record in records
                if record.event == AuditEvent.APPROVAL_GRANTED
            ],
            "executed": list(
                dict.fromkeys(
                    record.tool_call_id
                    for record in records
                    if record.event in {AuditEvent.EXEC_OK, AuditEvent.EXEC_ERROR}
                )
            ),
        }

    # ---------- 完整性 ----------

    def verify(self, *, run_id: str | None = None) -> int:
        """重算哈希链。返回校验通过的条数，断链抛 `AuditTampered`。"""

        previous = ""
        checked = 0
        for index, line in enumerate(self._iter_lines(), start=1):
            record = AuditRecord.from_dict(json.loads(line))
            if record.seq != index:
                raise AuditTampered(f"seq 断号：第 {index} 行声明 seq={record.seq}")
            if record.prev_hash != previous:
                raise AuditTampered(f"prev_hash 与上一条不匹配：seq={record.seq}")
            if _digest(record.payload()) != record.hash:
                raise AuditTampered(f"内容与 hash 不一致：seq={record.seq}")
            previous = record.hash
            if run_id is None or record.run_id == run_id:
                checked += 1
        return checked

    def tail(self, count: int = 5) -> list[AuditRecord]:
        return self.records()[-count:]


def iter_events(records: Iterable[AuditRecord]) -> list[str]:
    """把记录压成事件序列，测试里用来断言"顺序",不用逐字段比对。"""

    return [record.event for record in records]
