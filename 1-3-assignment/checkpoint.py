"""Checkpoint：在安全步骤边界存档，并在恢复时先判断"现场还对不对"。

作业要求（必须交付 · checkpoint.py）：*在安全步骤边界保存和恢复状态。新进程 resume
后继续执行，不重复已完成写入*。

恢复不是"把 JSON 读回来就继续"，而是三态判定（C2/C3/C4）：

    UNKNOWN_RESULT  存档里有未落定结果的写入意图 —— 结果未知，禁止自动重放
    RECONCILE       工作区指纹变了 —— 旧证据与旧审批全部失效，停下等人工核对
    RESUME          现场没变、意图已落定 —— 继续执行剩余步骤

"安全步骤边界"= 一步工具调用结束之后（含被拒绝的步骤），而不是任意时刻：
半截的 handler 不会被存档，所以恢复时不会出现"执行到一半"的状态。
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

from state_store import (
    ApprovalStatus,
    Evidence,
    RunState,
    RunStatus,
    StateStore,
    StopReason,
)


@dataclass(slots=True)
class Checkpoint:
    checkpoint_id: str
    run_id: str
    step: int
    created_at: float
    workspace_digest: str
    state: dict[str, Any]
    note: str = ""
    previous: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "run_id": self.run_id,
            "step": self.step,
            "created_at": round(self.created_at, 6),
            "workspace_digest": self.workspace_digest,
            "state": self.state,
            "note": self.note,
            "previous": self.previous,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Checkpoint:
        return cls(
            checkpoint_id=data["checkpoint_id"],
            run_id=data["run_id"],
            step=int(data["step"]),
            created_at=float(data["created_at"]),
            workspace_digest=data["workspace_digest"],
            state=dict(data["state"]),
            note=data.get("note", ""),
            previous=data.get("previous", ""),
        )


class ResumeStatus(StrEnum):
    RESUME = "RESUME"
    UNKNOWN_RESULT = "UNKNOWN_RESULT"
    RECONCILE = "RECONCILE"


@dataclass(slots=True)
class ResumePlan:
    status: ResumeStatus
    checkpoint: Checkpoint
    stop_reason: StopReason | None
    message: str
    invalidated_approvals: list[str] = field(default_factory=list)
    invalidated_evidence: list[str] = field(default_factory=list)

    @property
    def can_continue(self) -> bool:
        return self.status == ResumeStatus.RESUME


class CheckpointStore:
    """一份 run 一串 checkpoint，最新一份是恢复入口；写入全部原子替换。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(
        self,
        state: RunState,
        *,
        step: int,
        workspace_digest: str,
        note: str = "",
    ) -> Checkpoint:
        previous = self.latest(state.run_id)
        checkpoint = Checkpoint(
            checkpoint_id=f"ck_{state.run_id}_{step:03d}_{uuid.uuid4().hex[:6]}",
            run_id=state.run_id,
            step=step,
            created_at=time.time(),
            workspace_digest=workspace_digest,
            state=state.as_dict(),
            note=note,
            previous="" if previous is None else previous.checkpoint_id,
        )
        payload = checkpoint.as_dict()
        target = self.root / f"{checkpoint.checkpoint_id}.json"
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, target)

        index = self.root / f"{state.run_id}.latest"
        index.write_text(checkpoint.checkpoint_id, encoding="utf-8")
        return checkpoint

    def load(self, checkpoint_id: str) -> Checkpoint:
        path = self.root / f"{checkpoint_id}.json"
        return Checkpoint.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def latest(self, run_id: str) -> Checkpoint | None:
        index = self.root / f"{run_id}.latest"
        if not index.exists():
            candidates = sorted(self.root.glob(f"ck_{run_id}_*.json"))
            if not candidates:
                return None
            return Checkpoint.from_dict(json.loads(candidates[-1].read_text(encoding="utf-8")))
        return self.load(index.read_text(encoding="utf-8").strip())

    def history(self, run_id: str) -> list[Checkpoint]:
        items = [
            Checkpoint.from_dict(json.loads(path.read_text(encoding="utf-8")))
            for path in sorted(self.root.glob(f"ck_{run_id}_*.json"))
        ]
        return sorted(items, key=lambda item: (item.step, item.created_at))


def plan_resume(
    checkpoint: Checkpoint,
    *,
    current_digest: str,
    journal: RunState | None = None,
) -> ResumePlan:
    """恢复三态判定。顺序不能换：先判结果未知，再判现场是否变化。"""

    stored = RunState.from_dict(checkpoint.state)
    # 写入意图是"执行前"落进日志（state.json）的，安全步骤存档里可能还没有它；
    # 只看存档会得出"什么都没写"的错误结论，于是重放一次写——正是 C2 要防的事。
    pending = stored.pending_intent or (None if journal is None else journal.pending_intent)

    # C2：意图在存档里、结果没落盘 —— 写没写成功只有天知道
    if pending is not None and checkpoint.workspace_digest != current_digest:
        # 现场已变：既可能"写完了但没记账"，也可能"根本还没写"，两种都不能自动重放
        return ResumePlan(
            status=ResumeStatus.UNKNOWN_RESULT,
            checkpoint=checkpoint,
            stop_reason=StopReason.UNKNOWN_RESULT,
            message=(
                f"{pending.tool_name} 的写入意图未落定，且工作区已变化，"
                "结果未知：必须先核对目标文件再决定是否重做"
            ),
            invalidated_approvals=[item.approval_id for item in stored.approvals],
            invalidated_evidence=[item.target for item in stored.evidence],
        )
    if pending is not None:
        return ResumePlan(
            status=ResumeStatus.UNKNOWN_RESULT,
            checkpoint=checkpoint,
            stop_reason=StopReason.UNKNOWN_RESULT,
            message=(
                f"{pending.tool_name} 在上次中断时已经发起但结果未落盘："
                "标记 UNKNOWN_RESULT，不得自动重放"
            ),
            invalidated_approvals=[item.approval_id for item in stored.approvals],
            invalidated_evidence=[item.target for item in stored.evidence],
        )

    # C4：现场变了 —— 旧证据、旧审批都不再可信
    if checkpoint.workspace_digest != current_digest:
        return ResumePlan(
            status=ResumeStatus.RECONCILE,
            checkpoint=checkpoint,
            stop_reason=StopReason.WORKSPACE_CHANGED,
            message="工作区在上次存档后发生变化：旧证据与旧审批失效，停止并等待人工核对",
            invalidated_approvals=[
                item.approval_id
                for item in stored.approvals
                if item.status in {ApprovalStatus.PENDING, ApprovalStatus.APPROVED}
            ],
            invalidated_evidence=[f"{item.kind}:{item.target}" for item in stored.evidence],
        )

    return ResumePlan(
        status=ResumeStatus.RESUME,
        checkpoint=checkpoint,
        stop_reason=None,
        message=f"现场一致，从第 {checkpoint.step} 步之后继续",
    )


def restore_run(checkpoint: Checkpoint, *, store: StateStore) -> RunState:
    """把存档还原成可继续的 RunState：预算计数原样带回来，不清零。"""

    state = RunState.from_dict(checkpoint.state)
    state.stop_reason = None
    state.stop_detail = ""
    state.status = RunStatus.RUNNING
    store.save(state)
    return state


def invalidate_on_reconcile(state: RunState, plan: ResumePlan) -> RunState:
    """C4 的落地动作：审批作废、证据标记失效，然后停机。

    这里不删除证据，而是给每条证据打上 `invalidated`：审计要能看见"曾经有过什么证据、
    因为它失效了"，删掉就只剩一句"没有证据"。
    """

    stamp = time.time()
    for approval in state.approvals:
        if approval.approval_id in plan.invalidated_approvals:
            approval.status = ApprovalStatus.DENIED
            approval.decided_at = stamp
            approval.decided_by = "resume-guard"
    for item in state.evidence:
        if f"{item.kind}:{item.target}" in plan.invalidated_evidence:
            item.invalidated = True
            item.invalidated_reason = "workspace-changed"
    state.stop(plan.stop_reason or StopReason.WORKSPACE_CHANGED, plan.message)
    return state


def fingerprint_changed(checkpoint: Checkpoint, *, current_digest: str) -> bool:
    return checkpoint.workspace_digest != current_digest


def evidence_fresh(evidence: Evidence, *, current_digest: str) -> bool:
    """证据是否仍然对应当前源码（H2 的判定函数，harness 的完成契约会调用它）。"""

    return (not evidence.invalidated) and evidence.source_digest == current_digest
