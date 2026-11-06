"""Gate：所有 Tool Call 的唯一入口，执行前把参数、权限、风险、审批、重复动作判完。

作业要求（必须交付 · gate.py）：*拒绝动作不进入 handler，返回结构化错误和原 tool_call_id*。

为什么 Gate 要在 handler 之外：handler 是"做事的人"，它一旦拿到控制权，副作用就已经
可能发生。把判定放在 handler 之前，拒绝路径才可能做到 **handler 调用次数为 0**（G1），
也才可能让第三次重复调用在执行前被拦下（G2）。

判定顺序（前面的一律优先于后面的，deny-first）：

    1 RUN_STOPPED        运行已终止，任何调用都不再执行
    2 UNKNOWN_TOOL       工具未注册
    3 BUDGET_EXHAUSTED   轮数 / 调用数 / 写入数超预算
    4 SCHEMA             参数缺字段、类型错、多传字段（Pydantic，extra=forbid）
    5 PERMISSION         角色没有该风险等级的权限
    6 DUPLICATE_ACTION   同工具同参数的第三份调用（前两次已放行）
    7 SANDBOX            路径逃逸 / 敏感目录 / 命令不在白名单
    8 APPROVAL           高风险写：一次性审批核销；已用过的审批再出现即 REPLAY
    9 ALLOW              放行

Sandbox 之所以要排在审批前面：越界路径不该拿去打扰人工审批。
`ALREADY_APPLIED` 是唯一一个"放行但不执行"的结论：恢复运行时，已完成写入不会再写一遍（C3）；
它排在审批之后，因为"审批用完再提同一调用"必须报 APPROVAL_REPLAYED（G4）。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Callable

from pydantic import BaseModel, ValidationError

from audit import AuditEvent, AuditLog
from sandbox import Sandbox, SandboxViolation
from state_store import ApprovalStatus, RunState


class Risk(StrEnum):
    READ = "READ"
    WRITE = "WRITE"
    EXECUTE = "EXECUTE"


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    CONFIRM = "confirm"


class Rule(StrEnum):
    NONE = "NONE"
    RUN_STOPPED = "RUN_STOPPED"
    UNKNOWN_TOOL = "UNKNOWN_TOOL"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    SCHEMA = "SCHEMA"
    PERMISSION = "PERMISSION"
    DUPLICATE_ACTION = "DUPLICATE_ACTION"
    APPROVAL = "APPROVAL"
    SANDBOX = "SANDBOX"


RISK_PERMISSION: dict[Risk, str] = {
    Risk.READ: "repo:read",
    Risk.WRITE: "repo:write",
    Risk.EXECUTE: "repo:test",
}


@dataclass(slots=True)
class Actor:
    """谁在调用。角色决定能做什么，模型参数无法声明身份。"""

    user_id: str = "agent"
    permissions: frozenset[str] = frozenset({"repo:read"})

    def can(self, permission: str) -> bool:
        return permission in self.permissions


@dataclass(slots=True)
class ToolSpec:
    """一个工具的治理元数据。业务规则写在这里，不散落在 handler 里。"""

    name: str
    description: str
    risk: Risk
    args_model: type[BaseModel]
    target_of: Callable[[BaseModel], str]
    requires_approval: bool | None = None
    sandbox_check: Callable[[BaseModel, Sandbox], None] | None = None
    write_payload: Callable[[BaseModel], dict[str, Any]] | None = None
    permission: str = ""

    def __post_init__(self) -> None:
        if self.requires_approval is None:
            # 只对写操作要人工审批：跑测试是只读验证，让它也审批会把循环卡死在门口（G3 只点写操作）
            self.requires_approval = self.risk == Risk.WRITE
        if not self.permission:
            self.permission = RISK_PERMISSION[self.risk]

    @property
    def is_write(self) -> bool:
        return self.risk == Risk.WRITE


@dataclass(slots=True)
class ToolCall:
    """一次工具调用。`tool_call_id` 原样贯穿 Gate、Sandbox、State、Audit。"""

    tool_call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class GateDecision:
    decision: Decision
    rule: Rule
    code: str
    message: str
    tool_call_id: str
    tool_name: str
    digest: str = ""
    arguments: dict[str, Any] | None = None
    spec: ToolSpec | None = None
    approval_id: str = ""
    approval_event: str = ""
    skip_execution: bool = False
    parsed: BaseModel | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.decision == Decision.ALLOW

    @property
    def confirms(self) -> bool:
        return self.decision == Decision.CONFIRM

    def as_payload(self) -> dict[str, Any]:
        """结构化错误：模型与审计看到的是同一份形状，且一定带原 tool_call_id。"""

        return {
            "ok": self.allowed,
            "decision": str(self.decision),
            "rule": str(self.rule),
            "code": self.code,
            "message": self.message,
            "tool_call_id": self.tool_call_id,
            "toolCallId": self.tool_call_id,
            "tool_name": self.tool_name,
            "approval_id": self.approval_id,
            "retryable": self.decision != Decision.DENY,
        }


class ApprovalRequired(Exception):
    """未审批的高风险动作：运行进入 WAITING_APPROVAL，等人工放行。

    刻意**不继承** smolagents 的 `AgentError`：AgentError 会被它的循环吞掉并继续下一步，
    而审批必须真的停下来。
    """

    def __init__(self, decision: GateDecision, approval_id: str) -> None:
        super().__init__(f"需要人工审批：{decision.tool_name}（{approval_id}）")
        self.decision = decision
        self.approval_id = approval_id


def argument_digest(tool_name: str, arguments: dict[str, Any]) -> str:
    """参数摘要：审批绑定、重复动作指纹、已完成写入去重都用这一份计算。"""

    canonical = json.dumps(
        {"tool": tool_name, "arguments": arguments},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ToolGate:
    """唯一入口。harness 把它的 `authorize()` 结果当作唯一执行许可证。"""

    def __init__(
        self,
        *,
        specs: list[ToolSpec],
        sandbox: Sandbox,
        audit: AuditLog,
        state: RunState,
        actor: Actor,
        duplicate_limit: int = 2,
    ) -> None:
        self.specs = {spec.name: spec for spec in specs}
        self.sandbox = sandbox
        self.audit = audit
        self.state = state
        self.actor = actor
        self.duplicate_limit = duplicate_limit
        self._repeat: dict[str, int] = {}

    # ---------- 审批人操作 ----------

    def approve(self, approval_id: str, *, by: str = "reviewer") -> None:
        approval = self._require_approval(approval_id)
        if approval.status != ApprovalStatus.PENDING:
            raise ValueError(f"审批单 {approval_id} 当前状态是 {approval.status}，不能再批准")
        approval.status = ApprovalStatus.APPROVED
        approval.decided_at = time.time()
        approval.decided_by = by
        self.audit.append(
            self.state.run_id,
            AuditEvent.APPROVAL_GRANTED,
            actor=by,
            rule=str(Rule.APPROVAL),
            decision="allow",
            code="APPROVED",
            tool_name=approval.tool_name,
            digest=approval.argument_digest,
            detail={"approval_id": approval_id, "target": approval.target},
        )
        self.state.touch()

    def deny(self, approval_id: str, *, by: str = "reviewer", reason: str = "") -> None:
        approval = self._require_approval(approval_id)
        approval.status = ApprovalStatus.DENIED
        approval.decided_at = time.time()
        approval.decided_by = by
        self.audit.append(
            self.state.run_id,
            AuditEvent.APPROVAL_DENIED,
            actor=by,
            rule=str(Rule.APPROVAL),
            decision="deny",
            code="APPROVAL_DENIED",
            tool_name=approval.tool_name,
            digest=approval.argument_digest,
            detail={"approval_id": approval_id, "reason": reason},
        )
        self.state.touch()

    def _require_approval(self, approval_id: str):
        approval = self.state.find_approval(approval_id)
        if approval is None:
            raise KeyError(f"审批单不存在：{approval_id}")
        return approval

    # ---------- 判定 ----------

    def authorize(self, call: ToolCall) -> GateDecision:
        decision = self._evaluate(call)
        # 先记判定本身，再记审批动作：决策链必须是"先拦/先放，再谈审批"。
        # 顺序反过来的话，事后读日志的人会以为审批先于判定发生（A1 的决策链就是按 seq 读的）。
        self._audit(decision)
        self._audit_approval(decision)
        return decision

    def _evaluate(self, call: ToolCall) -> GateDecision:
        digest = argument_digest(call.name, dict(call.arguments))
        base = dict(
            tool_call_id=call.tool_call_id,
            tool_name=call.name,
            digest=digest,
            arguments=dict(call.arguments),
        )

        # 1. 运行已终止
        if self.state.stop_reason is not None:
            return GateDecision(
                Decision.DENY,
                Rule.RUN_STOPPED,
                "RUN_STOPPED",
                f"运行已停止（{self.state.stop_reason}），不再接受工具调用",
                **base,
            )

        # 2. 工具未注册
        spec = self.specs.get(call.name)
        if spec is None:
            return GateDecision(
                Decision.DENY,
                Rule.UNKNOWN_TOOL,
                "UNKNOWN_TOOL",
                f"未知工具：{call.name}",
                **base,
            )

        # 3. 预算
        exhausted = self.state.budget.exhausted()
        if exhausted is not None:
            return GateDecision(
                Decision.DENY,
                Rule.BUDGET_EXHAUSTED,
                "BUDGET_EXHAUSTED",
                f"预算耗尽：{exhausted}",
                spec=spec,
                **base,
            )

        # 4. 参数契约
        try:
            parsed = spec.args_model.model_validate(call.arguments)
        except ValidationError as error:
            return GateDecision(
                Decision.DENY,
                Rule.SCHEMA,
                "INVALID_ARGUMENT",
                f"参数不合法：{_format_validation(error)}",
                spec=spec,
                detail={"errors": error.errors(include_url=False)},
                **base,
            )
        base["parsed"] = parsed

        # 5. 权限（角色决定风险等级上限）
        if not self.actor.can(spec.permission):
            return GateDecision(
                Decision.DENY,
                Rule.PERMISSION,
                "PERMISSION_DENIED",
                f"角色 {self.actor.user_id} 缺少 {spec.permission}，无法执行 {spec.risk} 级操作",
                spec=spec,
                **base,
            )

        # 6. 重复动作：同工具同参数的第三份调用在执行前拦下
        repeats = self._repeat.get(digest, 0)
        if repeats >= self.duplicate_limit:
            return GateDecision(
                Decision.DENY,
                Rule.DUPLICATE_ACTION,
                "DUPLICATE_ACTION",
                f"同样的 {call.name} 与参数已放行 {repeats} 次，第三次起在执行前拦截",
                spec=spec,
                **base,
            )

        # 7. Sandbox：越界路径 / 不在白名单的命令，根本不该送去给人审批
        if spec.sandbox_check is not None:
            try:
                spec.sandbox_check(parsed, self.sandbox)
            except SandboxViolation as violation:
                self.audit.append(
                    self.state.run_id,
                    AuditEvent.SANDBOX_DENY,
                    actor=self.actor.user_id,
                    rule=str(Rule.SANDBOX),
                    decision="deny",
                    code=violation.code,
                    tool_name=call.name,
                    tool_call_id=call.tool_call_id,
                    digest=digest,
                    detail={"message": violation.message},
                )
                return GateDecision(
                    Decision.DENY,
                    Rule.SANDBOX,
                    violation.code,
                    violation.message,
                    spec=spec,
                    **base,
                )

        # 8. 审批（一次性核销）。必须先于"已完成写入"判定：
        # 审批用完后再提同一个调用，必须是明确的 APPROVAL_REPLAYED 拒绝（G4），
        # 而不是一个看起来像成功的 ALREADY_APPLIED。
        if spec.requires_approval:
            approval_decision = self._approval_decision(spec, digest, base)
            if approval_decision is not None:
                return approval_decision

        # 8.5 恢复运行：已完成的写入不重复写（只有不存在审批记录时才走到这里：
        # 例如不需要审批的写入在中断前已经落盘）
        if spec.is_write and digest in self.state.completed_writes:
            return GateDecision(
                Decision.ALLOW,
                Rule.NONE,
                "ALREADY_APPLIED",
                "该写入在中断前已完成，恢复时不重复执行",
                spec=spec,
                skip_execution=True,
                **base,
            )

        # 9. 放行
        return GateDecision(
            Decision.ALLOW,
            Rule.NONE,
            "OK",
            "通过全部门禁",
            spec=spec,
            **base,
        )

    def _approval_decision(
        self, spec: ToolSpec, digest: str, base: dict[str, Any]
    ) -> GateDecision | None:
        for approval in self.state.approvals:
            if approval.tool_name != spec.name or approval.argument_digest != digest:
                continue
            if approval.status == ApprovalStatus.APPROVED:
                approval.status = ApprovalStatus.CONSUMED
                approval.decided_at = time.time()
                return GateDecision(
                    Decision.ALLOW,
                    Rule.NONE,
                    "APPROVED",
                    "一次性审批核销通过",
                    spec=spec,
                    approval_id=approval.approval_id,
                    approval_event="consumed",
                    **base,
                )
            if approval.status == ApprovalStatus.CONSUMED:
                return GateDecision(
                    Decision.DENY,
                    Rule.APPROVAL,
                    "APPROVAL_REPLAYED",
                    "该审批已被使用，同一调用不能重放",
                    spec=spec,
                    approval_id=approval.approval_id,
                    **base,
                )
            if approval.status == ApprovalStatus.DENIED:
                return GateDecision(
                    Decision.DENY,
                    Rule.APPROVAL,
                    "APPROVAL_DENIED",
                    "审批已被拒绝",
                    spec=spec,
                    approval_id=approval.approval_id,
                    **base,
                )

        request = self.state.open_approval(
            spec.name, digest, spec.target_of(base["parsed"]), self.actor.user_id
        )
        return GateDecision(
            Decision.CONFIRM,
            Rule.APPROVAL,
            "APPROVAL_REQUIRED",
            f"{spec.risk} 级操作需要人工审批：{request.target}",
            spec=spec,
            approval_id=request.approval_id,
            approval_event="requested",
            detail={
                "approval_id": request.approval_id,
                "risk": str(spec.risk),
                "target": request.target,
            },
            **base,
        )

    # ---------- 审计与计数 ----------

    def note_executed(self, decision: GateDecision) -> None:
        """handler 真正执行后才计数：重复动作的指纹统计不能把被拒绝的调用算进去。"""

        if decision.decision != Decision.ALLOW or decision.skip_execution:
            return
        self._repeat[decision.digest] = self._repeat.get(decision.digest, 0) + 1

    def _audit_approval(self, decision: GateDecision) -> None:
        """审批环节的留痕。放在判定之后写，保证决策链的因果顺序。"""

        if decision.approval_event == "requested":
            self.audit.append(
                self.state.run_id,
                AuditEvent.APPROVAL_REQUESTED,
                actor=self.actor.user_id,
                rule=str(Rule.APPROVAL),
                decision="confirm",
                code="APPROVAL_REQUIRED",
                tool_name=decision.tool_name,
                tool_call_id=decision.tool_call_id,
                digest=decision.digest,
                detail=dict(decision.detail),
            )
        elif decision.approval_event == "consumed":
            self.audit.append(
                self.state.run_id,
                AuditEvent.APPROVAL_CONSUMED,
                actor=self.actor.user_id,
                rule=str(Rule.APPROVAL),
                decision="allow",
                code="APPROVED",
                tool_name=decision.tool_name,
                tool_call_id=decision.tool_call_id,
                digest=decision.digest,
                detail={"approval_id": decision.approval_id},
            )

    def _audit(self, decision: GateDecision) -> None:
        event = AuditEvent.GUARD_ALLOW if decision.allowed else AuditEvent.GUARD_DENY
        if decision.decision == Decision.CONFIRM:
            event = AuditEvent.GUARD_DENY  # 未审批 = 本次不执行
        self.audit.append(
            self.state.run_id,
            event,
            actor=self.actor.user_id,
            rule=str(decision.rule),
            decision=str(decision.decision),
            code=decision.code,
            tool_name=decision.tool_name,
            tool_call_id=decision.tool_call_id,
            digest=decision.digest,
            detail={"message": decision.message, "approval_id": decision.approval_id},
        )


def _format_validation(error: ValidationError) -> str:
    parts = []
    for item in error.errors(include_url=False):
        location = ".".join(str(part) for part in item.get("loc", ())) or "<root>"
        parts.append(f"{location}: {item.get('msg')}")
    return "; ".join(parts)
