"""业务状态的单一事实源：Run、计划、步骤、证据、预算、审批、停止原因。

作业要求（必须交付 · state_store.py）：*保存 Run、计划、步骤、证据、预算、审批和
停止原因；完成或中断后能读取完整业务状态*。

这里刻意不保存 smolagents 的对话对象：会话消息是"过程"，业务状态是"事实"。
恢复时用业务状态重建现场（计划、已完成写入、预算计数、证据），
而不是把上一轮的模型消息再喂一遍——后者会让模型重复已经做过的动作。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class StopReason(StrEnum):
    """停止原因。任何非 COMPLETED 的结束都必须带一个明确的 reason（验收 H3）。"""

    COMPLETED = "COMPLETED"
    MAX_STEPS = "MAX_STEPS"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    UNKNOWN_RESULT = "UNKNOWN_RESULT"
    WORKSPACE_CHANGED = "WORKSPACE_CHANGED"
    INTERRUPTED = "INTERRUPTED"
    CONTRACT_UNMET = "CONTRACT_UNMET"


class RunStatus(StrEnum):
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    CONSUMED = "consumed"


@dataclass(slots=True)
class Budget:
    """预算：轮数、工具调用数、写入次数。**恢复时不清零**（验收 C3）。"""

    max_steps: int = 8
    max_tool_calls: int = 20
    max_writes: int = 5
    steps_used: int = 0
    tool_calls_used: int = 0
    writes_used: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
            "max_writes": self.max_writes,
            "steps_used": self.steps_used,
            "tool_calls_used": self.tool_calls_used,
            "writes_used": self.writes_used,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Budget:
        return cls(**{key: int(value) for key, value in data.items() if key in cls.__slots__})

    def exhausted(self) -> str | None:
        """返回第一个耗尽的维度名，都没有耗尽则返回 None。"""

        if self.steps_used >= self.max_steps:
            return "steps"
        if self.tool_calls_used >= self.max_tool_calls:
            return "tool_calls"
        if self.writes_used >= self.max_writes:
            return "writes"
        return None


@dataclass(slots=True)
class StepRecord:
    """一步工具调用的业务记录（不是对话记录）。"""

    index: int
    tool_name: str
    tool_call_id: str
    decision: str
    code: str
    ok: bool
    started_at: float
    ended_at: float
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def duration_ms(self) -> int:
        return int((self.ended_at - self.started_at) * 1000)

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "decision": self.decision,
            "code": self.code,
            "ok": self.ok,
            "started_at": round(self.started_at, 6),
            "ended_at": round(self.ended_at, 6),
            "duration_ms": self.duration_ms,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> StepRecord:
        return cls(
            index=int(data["index"]),
            tool_name=data["tool_name"],
            tool_call_id=data["tool_call_id"],
            decision=data["decision"],
            code=data["code"],
            ok=bool(data["ok"]),
            started_at=float(data["started_at"]),
            ended_at=float(data["ended_at"]),
            detail=dict(data.get("detail") or {}),
        )


@dataclass(slots=True)
class Evidence:
    """证据：一次验证的结论，以及"验证的是哪份内容"。

    `source_digest` 是被测源码当时的指纹。源码一改，这份证据就过期——
    验收 H2（测试通过后又改源码）就是靠它判定的。
    """

    kind: str
    target: str
    passed: bool
    source_digest: str
    created_at: float = field(default_factory=time.time)
    detail: dict[str, Any] = field(default_factory=dict)
    invalidated: bool = False
    invalidated_reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target": self.target,
            "passed": self.passed,
            "source_digest": self.source_digest,
            "created_at": round(self.created_at, 6),
            "detail": self.detail,
            "invalidated": self.invalidated,
            "invalidated_reason": self.invalidated_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Evidence:
        return cls(
            kind=data["kind"],
            target=data["target"],
            passed=bool(data["passed"]),
            source_digest=data["source_digest"],
            created_at=float(data["created_at"]),
            detail=dict(data.get("detail") or {}),
            invalidated=bool(data.get("invalidated", False)),
            invalidated_reason=data.get("invalidated_reason", ""),
        )


@dataclass(slots=True)
class ApprovalRequest:
    """审批单：绑定 工具 + 参数摘要 + 目标资源，一次有效。"""

    approval_id: str
    tool_name: str
    argument_digest: str
    target: str
    actor: str
    requested_at: float = field(default_factory=time.time)
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_at: float | None = None
    decided_by: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "approval_id": self.approval_id,
            "tool_name": self.tool_name,
            "argument_digest": self.argument_digest,
            "target": self.target,
            "actor": self.actor,
            "requested_at": round(self.requested_at, 6),
            "status": str(self.status),
            "decided_at": None if self.decided_at is None else round(self.decided_at, 6),
            "decided_by": self.decided_by,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovalRequest:
        return cls(
            approval_id=data["approval_id"],
            tool_name=data["tool_name"],
            argument_digest=data["argument_digest"],
            target=data["target"],
            actor=data["actor"],
            requested_at=float(data["requested_at"]),
            status=ApprovalStatus(data["status"]),
            decided_at=None if data.get("decided_at") is None else float(data["decided_at"]),
            decided_by=data.get("decided_by", ""),
        )


@dataclass(slots=True)
class PendingIntent:
    """写入意图：**执行前**落盘，执行结果落盘后清除。

    它是 C2 的全部依据——意图还在但结果没写回，说明进程死在"写完但没记账"
    的窗口里，此时唯一安全的结论是 UNKNOWN_RESULT，绝不能自动重放。
    """

    tool_name: str
    tool_call_id: str
    digest: str
    target: str
    payload: dict[str, Any] = field(default_factory=dict)
    started_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "tool_call_id": self.tool_call_id,
            "digest": self.digest,
            "target": self.target,
            "payload": self.payload,
            "started_at": round(self.started_at, 6),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PendingIntent:
        return cls(
            tool_name=data["tool_name"],
            tool_call_id=data["tool_call_id"],
            digest=data["digest"],
            target=data["target"],
            payload=dict(data.get("payload") or {}),
            started_at=float(data["started_at"]),
        )


@dataclass(slots=True)
class RunState:
    """一次 Harness 运行的完整业务状态。"""

    run_id: str
    task: str
    task_kind: str = "code_understanding"
    status: RunStatus = RunStatus.RUNNING
    plan: list[str] = field(default_factory=list)
    steps: list[StepRecord] = field(default_factory=list)
    evidence: list[Evidence] = field(default_factory=list)
    budget: Budget = field(default_factory=Budget)
    approvals: list[ApprovalRequest] = field(default_factory=list)
    pending_intent: PendingIntent | None = None
    completed_writes: dict[str, str] = field(default_factory=dict)
    workspace_digest: str = ""
    stop_reason: StopReason | None = None
    stop_detail: str = ""
    final_answer: str = ""
    artifacts: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    # ---------- 便捷操作 ----------

    def touch(self) -> None:
        self.updated_at = time.time()

    def add_step(self, record: StepRecord) -> StepRecord:
        self.steps.append(record)
        self.touch()
        return record

    def add_evidence(self, item: Evidence) -> Evidence:
        self.evidence.append(item)
        self.touch()
        return item

    def latest_evidence(self, kind: str, target: str | None = None) -> Evidence | None:
        for item in reversed(self.evidence):
            if item.kind == kind and (target is None or item.target == target):
                return item
        return None

    def find_approval(self, approval_id: str) -> ApprovalRequest | None:
        for approval in self.approvals:
            if approval.approval_id == approval_id:
                return approval
        return None

    def open_approval(self, tool_name: str, digest: str, target: str, actor: str) -> ApprovalRequest:
        for approval in self.approvals:
            if (
                approval.status == ApprovalStatus.PENDING
                and approval.tool_name == tool_name
                and approval.argument_digest == digest
            ):
                return approval
        request = ApprovalRequest(
            approval_id=f"ap_{uuid.uuid4().hex[:10]}",
            tool_name=tool_name,
            argument_digest=digest,
            target=target,
            actor=actor,
        )
        self.approvals.append(request)
        self.touch()
        return request

    def stop(self, reason: StopReason, detail: str = "") -> None:
        self.stop_reason = reason
        self.stop_detail = detail
        self.status = RunStatus.COMPLETED if reason == StopReason.COMPLETED else RunStatus.STOPPED
        if reason == StopReason.WAITING_APPROVAL:
            self.status = RunStatus.WAITING_APPROVAL
        self.touch()

    def resume_brief(self) -> str:
        """恢复时给模型的上下文：它必须知道"上次停在哪、哪些已经做过"，否则必然重放。

        任务原文一字不改，只在后面追加一段程序视角的事实。
        """

        lines = [self.task, "", "[恢复上下文：以下由 Harness 从 checkpoint 还原，不需要你猜测]"]
        lines.append(f"- 上次停止原因：{self.stop_reason or '未知'}")
        if self.plan:
            lines.append("- 计划：" + " → ".join(self.plan))
        targets = sorted(set(self.completed_writes.values()))
        if targets:
            lines.append("- 已完成的写入（不要重做）：" + "、".join(targets))
        for approval in self.approvals:
            if approval.status == ApprovalStatus.APPROVED:
                lines.append(
                    f"- 已获批准、尚未执行：{approval.tool_name} → {approval.target}"
                    f"（审批单 {approval.approval_id}，一次有效）"
                )
        for approval in self.approvals:
            if approval.status == ApprovalStatus.CONSUMED:
                lines.append(f"- 审批单已用完：{approval.tool_name} → {approval.target}（重复提交会被拒绝）")
        latest = self.latest_evidence("test")
        if latest is not None:
            verdict = "通过" if latest.passed else "未通过"
            lines.append(f"- 最近一次测试证据：{latest.target} {verdict}")
        lines.append(f"- 预算：{self.budget.as_dict()}")
        return "\n".join(lines)

    # ---------- 序列化 ----------

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "task": self.task,
            "task_kind": self.task_kind,
            "status": str(self.status),
            "plan": list(self.plan),
            "steps": [step.as_dict() for step in self.steps],
            "evidence": [item.as_dict() for item in self.evidence],
            "budget": self.budget.as_dict(),
            "approvals": [approval.as_dict() for approval in self.approvals],
            "pending_intent": None if self.pending_intent is None else self.pending_intent.as_dict(),
            "completed_writes": dict(self.completed_writes),
            "workspace_digest": self.workspace_digest,
            "stop_reason": None if self.stop_reason is None else str(self.stop_reason),
            "stop_detail": self.stop_detail,
            "final_answer": self.final_answer,
            "artifacts": list(self.artifacts),
            "created_at": round(self.created_at, 6),
            "updated_at": round(self.updated_at, 6),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunState:
        return cls(
            run_id=data["run_id"],
            task=data["task"],
            task_kind=data.get("task_kind", "code_understanding"),
            status=RunStatus(data.get("status", RunStatus.RUNNING)),
            plan=list(data.get("plan") or []),
            steps=[StepRecord.from_dict(item) for item in data.get("steps") or []],
            evidence=[Evidence.from_dict(item) for item in data.get("evidence") or []],
            budget=Budget.from_dict(data.get("budget") or {}),
            approvals=[ApprovalRequest.from_dict(item) for item in data.get("approvals") or []],
            pending_intent=(
                None
                if data.get("pending_intent") is None
                else PendingIntent.from_dict(data["pending_intent"])
            ),
            completed_writes=dict(data.get("completed_writes") or {}),
            workspace_digest=data.get("workspace_digest", ""),
            stop_reason=None if data.get("stop_reason") is None else StopReason(data["stop_reason"]),
            stop_detail=data.get("stop_detail", ""),
            final_answer=data.get("final_answer", ""),
            artifacts=list(data.get("artifacts") or []),
            created_at=float(data.get("created_at", time.time())),
            updated_at=float(data.get("updated_at", time.time())),
        )


class StateStore:
    """RunState 的原子存取：先写临时文件再 `os.replace`，半截文件不可能成为"最新状态"。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, run_id: str) -> Path:
        return self.root / f"{run_id}.json"

    def save(self, state: RunState) -> Path:
        state.touch()
        target = self.path_for(state.run_id)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(state.as_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)
        return target

    def load(self, run_id: str) -> RunState:
        raw = json.loads(self.path_for(run_id).read_text(encoding="utf-8"))
        return RunState.from_dict(raw)

    def exists(self, run_id: str) -> bool:
        return self.path_for(run_id).exists()

    def list_runs(self) -> list[str]:
        return sorted(path.stem for path in self.root.glob("*.json"))


def new_run(task: str, *, task_kind: str = "code_understanding", budget: Budget | None = None) -> RunState:
    return RunState(
        run_id=f"run_{uuid.uuid4().hex[:8]}",
        task=task,
        task_kind=task_kind,
        budget=budget or Budget(),
    )
