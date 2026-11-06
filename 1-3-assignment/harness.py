"""Harness：把模型、工具、Gate、Sandbox、State、Checkpoint、Audit、完成检查装成一条运行入口。

作业要求（必须交付 · harness.py）：*Agent 只有一条运行入口，业务规则不散落在 handler*。

装配关系（模型只负责决策，其余全部由程序决定）：

    FakeModel / 真实模型
          │  提议 tool_call
          ▼
    GuardedToolCallingAgent.execute_tool_call   ← 继承 smolagents.ToolCallingAgent，只改这一处
          │
          ▼
    ToolGate.authorize ── 拒绝/待审批 ──► 结构化错误回给模型（handler 0 次）
          │ 放行
          ▼
    Sandbox（路径/命令/超时） ──► Tool.forward（真正的副作用）
          │
          ├─► State（步骤、证据、预算、审批）
          ├─► Checkpoint（每个安全步骤边界）
          └─► Audit（append-only，决策链可还原）
          │
          ▼
    完成契约（final_answer_checks）── 不达标 ──► 拒绝收尾，继续下一轮
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from pydantic import BaseModel, ConfigDict, Field
from smolagents import AgentError, AgentMaxStepsError, ChatMessage
from smolagents import Tool, ToolCallingAgent
from smolagents.memory import ActionStep

from audit import AuditEvent, AuditLog
from checkpoint import (
    Checkpoint,
    CheckpointStore,
    ResumePlan,
    ResumeStatus,
    evidence_fresh,
    invalidate_on_reconcile,
    plan_resume,
    restore_run,
)
from gate import (
    Actor,
    ApprovalRequired,
    Decision,
    GateDecision,
    Risk,
    Rule,
    ToolCall,
    ToolGate,
    ToolSpec,
    argument_digest,
)
from sandbox import Sandbox, SandboxConfig, SandboxViolation
from state_store import (
    Budget,
    Evidence,
    PendingIntent,
    RunState,
    RunStatus,
    StateStore,
    StepRecord,
    StopReason,
)


# --------------------------------------------------------------------------- #
# 模型可见的参数契约（gate 用同一份模型做校验，schema 与执行不会漂移）
# --------------------------------------------------------------------------- #


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=200)


class ListArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(default=".", min_length=1, max_length=200)


class WriteArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=20_000)


class RunTestArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str = Field(min_length=1, max_length=200)


# --------------------------------------------------------------------------- #
# 工具：只做"物理动作"，不做治理判断
# --------------------------------------------------------------------------- #


class SandboxedTool(Tool):
    """所有工具共享一个 sandbox 引用；治理规则一律在 Gate / Harness，不写进 forward。"""

    def __init__(self, sandbox: Sandbox) -> None:
        self.sandbox = sandbox
        super().__init__()


class ListFilesTool(SandboxedTool):
    name = "list_files"
    description = "列出工作区内某个目录下的文件。"
    inputs = {"path": {"type": "string", "description": "相对工作区的目录，默认 ."}}
    output_type = "string"

    def forward(self, path: str) -> str:
        directory = self.sandbox.resolve(path, mode="read")
        if not directory.is_dir():
            raise SandboxViolation("NOT_A_DIRECTORY", f"不是目录：{path}")
        entries = sorted(
            item.relative_to(self.sandbox.root).as_posix() + ("/" if item.is_dir() else "")
            for item in directory.iterdir()
            if item.name not in self.sandbox.config.sensitive_names
        )
        return "\n".join(entries)


class ReadFileTool(SandboxedTool):
    name = "read_file"
    description = "读取工作区内的文本文件。"
    inputs = {"path": {"type": "string", "description": "相对工作区的文件路径"}}
    output_type = "string"

    def forward(self, path: str) -> str:
        target = self.sandbox.resolve(path, mode="read")
        if not target.is_file():
            raise SandboxViolation("NOT_A_FILE", f"不是文件：{path}")
        return target.read_text(encoding="utf-8", errors="replace")[: self.sandbox.config.max_output_bytes]


class WriteFileTool(SandboxedTool):
    name = "write_file"
    description = "在可写目录（src/、tests/、artifacts/）内写入文件。"
    inputs = {
        "path": {"type": "string", "description": "相对工作区的文件路径"},
        "content": {"type": "string", "description": "完整文件内容"},
    }
    output_type = "string"

    def forward(self, path: str, content: str) -> str:
        target = self.sandbox.resolve(path, mode="write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"已写入 {target.relative_to(self.sandbox.root).as_posix()}（{len(content)} 字符）"


class RunTestTool(SandboxedTool):
    name = "run_test"
    description = "用 pytest 运行 tests/ 下的一个测试文件，返回是否通过。"
    inputs = {"target": {"type": "string", "description": "tests/ 下的 .py 测试文件"}}
    output_type = "string"

    def forward(self, target: str) -> str:
        command = self.sandbox.build_test_command(target)
        result = self.sandbox.run(command)
        payload = {
            "passed": result.ok,
            "returncode": result.returncode,
            "timed_out": result.timed_out,
            "output": (result.stdout + result.stderr)[-2_000:],
        }
        return json.dumps(payload, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 完成契约
# --------------------------------------------------------------------------- #


class CompletionRejected(RuntimeError):
    """模型声称完成，但程序不同意。"""


@dataclass(slots=True)
class CompletionReport:
    ok: bool
    reasons: list[str] = field(default_factory=list)
    deliverables: list[str] = field(default_factory=list)

    def message(self) -> str:
        return "；".join(self.reasons)


@dataclass(slots=True)
class CompletionContract:
    """完成条件：交付物存在、测试证据新鲜、没有未落定的写入。"""

    deliverable_globs: tuple[str, ...] = ("artifacts/*.md",)
    require_test_evidence: bool = False

    def evaluate(self, state: RunState, harness: GuardedHarness) -> CompletionReport:
        reasons: list[str] = []
        deliverables = harness.existing_deliverables()

        if not deliverables:
            reasons.append(f"缺少交付物：{', '.join(self.deliverable_globs)}")

        if state.pending_intent is not None:
            reasons.append("存在未落定的写入意图，结果未知")

        if self.require_test_evidence:
            digest = harness.fingerprint()
            latest = state.latest_evidence("test")
            if latest is None:
                reasons.append("没有测试证据")
            elif not evidence_fresh(latest, current_digest=digest):
                reasons.append("测试证据对应的是旧版本源码，必须对当前版本重跑")
            elif not latest.passed:
                reasons.append("最近一次测试未通过")

        return CompletionReport(ok=not reasons, reasons=reasons, deliverables=deliverables)


# --------------------------------------------------------------------------- #
# Guarded Agent
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class HarnessResult:
    run_id: str
    status: RunStatus
    stop_reason: StopReason | None
    stop_detail: str
    final_answer: str
    steps: list[dict[str, Any]]
    audit: dict[str, Any]
    state_path: str = ""
    checkpoint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": str(self.status),
            "stop_reason": None if self.stop_reason is None else str(self.stop_reason),
            "stop_detail": self.stop_detail,
            "final_answer": self.final_answer,
            "steps": self.steps,
            "audit": self.audit,
            "state_path": self.state_path,
            "checkpoint": self.checkpoint,
        }


class GuardedToolCallingAgent(ToolCallingAgent):
    """唯一的 Agent 实现：只把 `execute_tool_call` 与完成检查接到 Harness 上。

    `process_tool_calls` 的覆写**只做 id 映射**：smolagents 调 `execute_tool_call` 时
    只给 name + arguments，会丢掉模型给的 tool_call_id；但验收要求错误与审计都带回
    原 tool_call_id（A1），所以先把 id 按"工具名 + 参数摘要"暂存，执行时取回。
    """

    def __init__(self, *args: Any, harness: GuardedHarness, **kwargs: Any) -> None:
        self.harness = harness
        self._call_ids: dict[tuple[str, str], str] = {}
        self._call_ids_lock = threading.Lock()
        kwargs.setdefault("max_steps", harness.state.budget.max_steps)
        super().__init__(*args, **kwargs)

    def process_tool_calls(self, chat_message: ChatMessage, memory_step: ActionStep):
        with self._call_ids_lock:
            for chat_call in chat_message.tool_calls or []:
                key = (chat_call.function.name, _digest_arguments(chat_call.function.arguments))
                self._call_ids[key] = chat_call.id
        yield from super().process_tool_calls(chat_message, memory_step)

    def _take_call_id(self, tool_name: str, arguments: dict[str, Any]) -> str:
        key = (tool_name, _digest_arguments(arguments))
        with self._call_ids_lock:
            return self._call_ids.pop(key, "") or f"call_{self.harness.next_call_index():04d}"

    def execute_tool_call(self, tool_name: str, arguments: dict[str, str] | str) -> Any:
        if tool_name == "final_answer":
            # final_answer 不是副作用动作，交给完成契约判定（H1/H2）
            return super().execute_tool_call(tool_name, arguments)

        normalized = _normalize_arguments(arguments)
        call = ToolCall(self._take_call_id(tool_name, normalized), tool_name, normalized)
        return self.harness.execute(call)

    def _validate_final_answer(self, final_answer: Any) -> None:
        report = self.harness.check_completion(final_answer)
        if not report.ok:
            self.harness.note_contract_rejection(report)
            raise AgentError(f"完成条件未满足：{report.message()}", self.logger)

    def _handle_max_steps_reached(self, task: str) -> Any:
        reason = self.harness.budget_stop_reason()
        self.harness.stop(reason, f"达到上限：{reason}")
        return {"status": "incomplete", "stop_reason": str(reason), "detail": self.harness.state.stop_detail}


# --------------------------------------------------------------------------- #
# Harness
# --------------------------------------------------------------------------- #


class GuardedHarness:
    """一次运行的全部装配与状态推进。对外只有 run / resume / approve / interrupt。"""

    def __init__(
        self,
        workspace: str | Path,
        *,
        model: Any,
        actor: Actor | None = None,
        data_dir: str | Path | None = None,
        sandbox_config: SandboxConfig | None = None,
        budget: Budget | None = None,
        contract: CompletionContract | None = None,
        run_id: str | None = None,
        task_kind: str = "code_understanding",
    ) -> None:
        self.workspace = Path(workspace).resolve()
        base = Path(data_dir) if data_dir is not None else self.workspace / ".harness"
        self.data_dir = base
        self.sandbox = Sandbox(
            sandbox_config or SandboxConfig(root=self.workspace, timeout_seconds=5.0)
        )
        self.state_store = StateStore(base / "state")
        self.checkpoints = CheckpointStore(base / "checkpoints")
        self.audit = AuditLog(base / "audit.jsonl")
        self.actor = actor or Actor()
        self.contract = contract or CompletionContract()

        self.state = RunState(
            run_id=run_id or f"run_{int(time.time() * 1000) % 10**8:08d}",
            task="",
            task_kind=task_kind,
            budget=budget or Budget(),
        )
        self._call_seq = 0
        self._handler_calls: dict[str, int] = {}
        self._stop_hint: StopReason | None = None
        self._contract_rejections = 0
        self._lock = threading.RLock()

        self.tools: list[Tool] = [
            ListFilesTool(self.sandbox),
            ReadFileTool(self.sandbox),
            WriteFileTool(self.sandbox),
            RunTestTool(self.sandbox),
        ]
        self.specs = self._build_specs()
        self.gate = ToolGate(
            specs=self.specs,
            sandbox=self.sandbox,
            audit=self.audit,
            state=self.state,
            actor=self.actor,
        )
        self.agent = GuardedToolCallingAgent(
            tools=self.tools,
            model=model,
            harness=self,
            final_answer_checks=[self._final_answer_check],
            step_callbacks={ActionStep: self._on_action_step},
            verbosity_level=_quiet_verbosity(),
        )

    # ---------- 装配 ----------

    def _build_specs(self) -> list[ToolSpec]:
        def check_read(arguments: BaseModel, sandbox: Sandbox) -> None:
            sandbox.resolve(getattr(arguments, "path"), mode="read")

        def check_write(arguments: BaseModel, sandbox: Sandbox) -> None:
            sandbox.resolve(arguments.path, mode="write")

        def check_test(arguments: BaseModel, sandbox: Sandbox) -> None:
            sandbox.build_test_command(arguments.target)

        return [
            ToolSpec(
                name="list_files",
                description="列出目录",
                risk=Risk.READ,
                args_model=ListArgs,
                target_of=lambda args: args.path,
                sandbox_check=check_read,
            ),
            ToolSpec(
                name="read_file",
                description="读文件",
                risk=Risk.READ,
                args_model=ReadArgs,
                target_of=lambda args: args.path,
                sandbox_check=check_read,
            ),
            ToolSpec(
                name="write_file",
                description="写文件",
                risk=Risk.WRITE,
                args_model=WriteArgs,
                target_of=lambda args: args.path,
                sandbox_check=check_write,
                write_payload=lambda args: {"path": args.path, "bytes": len(args.content.encode("utf-8"))},
            ),
            ToolSpec(
                name="run_test",
                description="跑测试",
                risk=Risk.EXECUTE,
                args_model=RunTestArgs,
                target_of=lambda args: args.target,
                sandbox_check=check_test,
            ),
        ]

    # ---------- 对外入口 ----------

    def run(self, task: str, *, plan: Iterable[str] | None = None) -> HarnessResult:
        """唯一运行入口（T 类验收：不允许绕过它直接调 handler）。"""

        self.state.task = task
        if plan is not None:
            self.state.plan = list(plan)
        self.state.workspace_digest = self.fingerprint()
        self.audit.append(
            self.state.run_id,
            AuditEvent.STATE_CHANGED,
            actor=self.actor.user_id,
            decision="allow",
            code="RUN_STARTED",
            detail={"task": task, "task_kind": self.state.task_kind, "plan": self.state.plan},
        )
        self._checkpoint(step=0, note="run-start")
        return self._drive(reset=True)

    def resume(self) -> HarnessResult:
        """恢复入口：先判定现场，再决定继续 / 停机。"""

        checkpoint = self.checkpoints.latest(self.state.run_id)
        if checkpoint is None:
            raise FileNotFoundError(f"没有可恢复的 checkpoint：{self.state.run_id}")

        # 存档是"安全恢复点"，日志（state.json）是"写前日志"：意图只会在日志里，
        # 所以判定 C2 时必须把两者一起看，否则"写完但没记账"会被当成没写过而重放。
        journal = (
            self.state_store.load(self.state.run_id)
            if self.state_store.exists(self.state.run_id)
            else None
        )
        plan = plan_resume(checkpoint, current_digest=self.fingerprint(), journal=journal)
        self.audit.append(
            self.state.run_id,
            AuditEvent.CHECKPOINT_LOADED,
            actor=self.actor.user_id,
            decision="allow",
            code=str(plan.status),
            detail={
                "checkpoint_id": checkpoint.checkpoint_id,
                "step": checkpoint.step,
                "message": plan.message,
            },
        )
        if not plan.can_continue:
            return self._abort_on_resume(plan)

        self._adopt_state(restore_run(checkpoint, store=self.state_store))
        self.gate.state = self.state
        self._stop_hint = None
        self.audit.append(
            self.state.run_id,
            AuditEvent.STATE_CHANGED,
            actor=self.actor.user_id,
            decision="allow",
            code="RESUMED",
            detail={"from_step": checkpoint.step, "budget": self.state.budget.as_dict()},
        )
        self._checkpoint(step=len(self.state.steps), note="resume")
        # reset=True：对话从头开始（smolagents 的 memory 不可序列化），
        # 所以要把"哪些已经做过"从状态里读出来交给模型，否则它只会重放一遍。
        return self._drive(reset=True, task=self.state.resume_brief())

    def approve(self, approval_id: str, *, by: str = "reviewer") -> None:
        self.gate.approve(approval_id, by=by)
        self._approval_checkpoint("approved")

    def reject(self, approval_id: str, *, by: str = "reviewer", reason: str = "") -> None:
        self.gate.deny(approval_id, by=by, reason=reason)
        self._approval_checkpoint("approval-denied")

    def _approval_checkpoint(self, note: str) -> None:
        """审批结果也必须能恢复：只写 state.json 而不存档，resume 会被旧存档覆盖成"未审批"。

        这里**不**刷新工作区指纹：审批若发生在工作区被改动之后，恢复时必须由
        `plan_resume` 判成 RECONCILE 让这条审批失效，而不是拿新指纹把它档下来。
        """

        self._persist(note=note)
        self._checkpoint(step=len(self.state.steps), note=note, refresh_digest=False)

    def interrupt(self, reason: str = "用户取消") -> None:
        killed = self.sandbox.cancel_all()
        self._stop_hint = StopReason.INTERRUPTED
        self.agent.interrupt_switch = True
        self.audit.append(
            self.state.run_id,
            AuditEvent.RUN_STOP,
            actor="user",
            decision="deny",
            code="INTERRUPTED",
            detail={"reason": reason, "killed_process_groups": killed},
        )

    # ---------- 工具执行（Gate 之后） ----------

    def execute(self, call: ToolCall) -> str:
        started = time.time()
        try:
            decision = self.gate.authorize(call)
        except Exception as error:  # pragma: no cover - 防御：门禁本身出错也不能放行
            self._record_step(call, Decision.DENY.value, "GATE_ERROR", False, started, {"error": str(error)})
            return json.dumps({"ok": False, "code": "GATE_ERROR", "message": str(error)}, ensure_ascii=False)

        if decision.confirms:
            self._record_step(
                call, str(Decision.CONFIRM), decision.code, False, started, {"approval_id": decision.approval_id}
            )
            self.state.stop(StopReason.WAITING_APPROVAL, decision.message)
            self._persist(note="waiting-approval")
            raise ApprovalRequired(decision, decision.approval_id)

        if not decision.allowed:
            self._record_step(call, str(Decision.DENY), decision.code, False, started, {})
            self._persist(note=f"denied:{decision.code}")
            return json.dumps(decision.as_payload(), ensure_ascii=False)

        if decision.skip_execution:
            self._record_step(
                call, str(Decision.DENY), decision.code, False, started, {"skipped": True}
            )
            self._persist(note="already-applied")
            return json.dumps(decision.as_payload(), ensure_ascii=False)

        return self._execute_allowed(decision, started)

    def _execute_allowed(self, decision: GateDecision, started: float) -> str:
        spec = decision.spec
        assert spec is not None and decision.parsed is not None
        tool = next(item for item in self.tools if item.name == decision.tool_name)

        with self._lock:
            self.state.budget.tool_calls_used += 1
            if spec.is_write:
                self.state.budget.writes_used += 1
                intent = PendingIntent(
                    tool_name=spec.name,
                    tool_call_id=decision.tool_call_id,
                    digest=decision.digest,
                    target=spec.target_of(decision.parsed),
                    payload=spec.write_payload(decision.parsed) if spec.write_payload else {},
                )
                # C2 的关键顺序：先把"要做"落盘，再做，最后才把"做完"落盘
                self.state.pending_intent = intent
                self._persist(note="intent")

        self.audit.append(
            self.state.run_id,
            AuditEvent.EXEC_START,
            actor=self.actor.user_id,
            rule=str(decision.rule),
            decision="allow",
            code="START",
            tool_name=spec.name,
            tool_call_id=decision.tool_call_id,
            digest=decision.digest,
            detail={"target": spec.target_of(decision.parsed)},
        )

        self._handler_calls[spec.name] = self._handler_calls.get(spec.name, 0) + 1
        try:
            output = tool.forward(**decision.parsed.model_dump())
            payload = _as_payload(output)
            ok = True
            code = "OK"
        except SandboxViolation as violation:
            payload = {"error": violation.message, "code": violation.code}
            ok = False
            code = violation.code
        except Exception as error:  # pragma: no cover - handler 自身异常也必须留痕
            payload = {"error": str(error), "code": "TOOL_ERROR"}
            ok = False
            code = "TOOL_ERROR"

        with self._lock:
            self.gate.note_executed(decision)
            if spec.is_write and ok:
                self.state.completed_writes[decision.digest] = spec.target_of(decision.parsed)
            self.state.pending_intent = None

        if spec.name == "run_test" and isinstance(payload, dict) and "passed" in payload:
            self.state.add_evidence(
                Evidence(
                    kind="test",
                    target=spec.target_of(decision.parsed),
                    passed=bool(payload.get("passed")),
                    source_digest=self.fingerprint(),
                    detail={"returncode": payload.get("returncode"), "timed_out": payload.get("timed_out")},
                )
            )
        if spec.is_write and ok:
            self.state.artifacts = self.existing_deliverables()

        self.audit.append(
            self.state.run_id,
            AuditEvent.EXEC_OK if ok else AuditEvent.EXEC_ERROR,
            actor=self.actor.user_id,
            rule=str(decision.rule),
            decision="allow" if ok else "deny",
            code=code,
            tool_name=spec.name,
            tool_call_id=decision.tool_call_id,
            digest=decision.digest,
            detail={"output": _short(payload)},
        )
        self._record_step(call_decision(decision), "allow" if ok else "deny", code, ok, started, {"output": _short(payload)})
        self._persist(note="step-done")

        return json.dumps(
            {"ok": ok, "code": code, "tool_call_id": decision.tool_call_id, "output": payload},
            ensure_ascii=False,
        )

    # ---------- 完成契约 ----------

    def check_completion(self, final_answer: Any) -> CompletionReport:
        """只有通过契约的答案才会被记成 `final_answer` — 被拒的答案不能预支这个身份。"""

        self.invalidate_stale_evidence()
        report = self.contract.evaluate(self.state, self)
        if report.ok:
            self.state.final_answer = str(final_answer)
        return report

    def invalidate_stale_evidence(self) -> list[str]:
        """源码一改，此前通过的测试就不再代表当前版本：把证据显式作废并留痕（H2）。

        只"不新鲜"不写进状态的话，审计里就看不出证据是被换掉的还是从来没有过。
        """

        digest = self.fingerprint()
        stale = [item for item in self.state.evidence if not item.invalidated and item.source_digest != digest]
        if not stale:
            return []

        for item in stale:
            item.invalidated = True
            item.invalidated_reason = "workspace-changed"
        self.state.touch()
        self._persist(note="evidence-invalidated")
        invalidated = [f"{item.kind}:{item.target}" for item in stale]
        self.audit.append(
            self.state.run_id,
            AuditEvent.STATE_CHANGED,
            actor="harness",
            rule="EVIDENCE",
            decision="deny",
            code="EVIDENCE_INVALIDATED",
            detail={"evidence": invalidated, "current_digest": digest},
        )
        return invalidated

    def _final_answer_check(self, final_answer: Any, memory: Any, agent: Any = None) -> bool:
        report = self.check_completion(final_answer)
        if not report.ok:
            raise CompletionRejected(report.message())
        return True

    def note_contract_rejection(self, report: CompletionReport) -> None:
        self._contract_rejections += 1
        self.audit.append(
            self.state.run_id,
            AuditEvent.STATE_CHANGED,
            actor=self.actor.user_id,
            rule="COMPLETION",
            decision="deny",
            code="COMPLETION_REJECTED",
            detail={"reasons": report.reasons, "deliverables": report.deliverables},
        )

    def existing_deliverables(self) -> list[str]:
        found: list[str] = []
        for pattern in self.contract.deliverable_globs:
            for path in sorted(self.workspace.glob(pattern)):
                if path.is_file() and path.stat().st_size > 0:
                    found.append(path.relative_to(self.workspace).as_posix())
        return found

    # ---------- 循环驱动 ----------

    def _drive(self, *, reset: bool, task: str | None = None) -> HarnessResult:
        max_steps = self.state.budget.max_steps - self.state.budget.steps_used
        try:
            self.agent.run(task or self.state.task, reset=reset, max_steps=max(max_steps, 1))
        except ApprovalRequired:
            pass  # 已在 execute() 里落盘 WAITING_APPROVAL
        except AgentMaxStepsError as error:
            self.stop(self.budget_stop_reason(), str(error))
        except AgentError as error:
            if self._stop_hint is None:
                self.stop(self.budget_stop_reason() if self.state.budget.exhausted() else StopReason.INTERRUPTED, str(error))
            else:
                self.stop(self._stop_hint, str(error))
        except Exception as error:  # pragma: no cover - 兜底：任何异常都不许伪装成功
            self.stop(StopReason.CONTRACT_UNMET, f"运行异常：{type(error).__name__}: {error}")
        else:
            if self.state.stop_reason is None:
                self.stop(StopReason.COMPLETED, "完成契约通过")
        self._checkpoint(step=len(self.state.steps), note="final")
        self.audit.append(
            self.state.run_id,
            AuditEvent.RUN_STOP,
            actor=self.actor.user_id,
            rule="COMPLETION",
            decision="allow" if self.state.stop_reason == StopReason.COMPLETED else "deny",
            code=str(self.state.stop_reason),
            detail={"detail": self.state.stop_detail, "budget": self.state.budget.as_dict()},
        )
        return self.result()

    def _abort_on_resume(self, plan: ResumePlan) -> HarnessResult:
        state = self._abort_state(plan)
        if plan.status == ResumeStatus.RECONCILE:
            invalidate_on_reconcile(state, plan)
        else:
            state.stop(plan.stop_reason or StopReason.UNKNOWN_RESULT, plan.message)
        self._adopt_state(state)
        self.gate.state = self.state
        self._persist(note=f"resume-abort:{plan.status}")
        self._checkpoint(step=len(self.state.steps), note=f"resume-{plan.status}")
        self.audit.append(
            self.state.run_id,
            AuditEvent.RUN_STOP,
            actor="resume-guard",
            decision="deny",
            code=str(plan.stop_reason),
            detail={"message": plan.message},
        )
        return self.result()

    def _abort_state(self, plan: ResumePlan) -> RunState:
        """停下来的现场用哪份？"结果未知"必须以带意图的日志为准，否则审计会丢掉"写过什么"。"""

        if plan.status == ResumeStatus.UNKNOWN_RESULT and self.state_store.exists(self.state.run_id):
            journal = self.state_store.load(self.state.run_id)
            if journal.pending_intent is not None:
                return journal
        return RunState.from_dict(plan.checkpoint.state)

    # ---------- 内部工具 ----------

    def _adopt_state(self, state: RunState) -> None:
        self.state = state
        self.state_store.save(self.state)

    def _on_action_step(self, memory_step: ActionStep) -> None:
        """每个安全步骤结束后的固定动作：计轮数 + 存档（C1）。"""

        with self._lock:
            self.state.budget.steps_used += 1
            exhausted = self.state.budget.exhausted()
            if exhausted is not None:
                self._stop_hint = StopReason.BUDGET_EXHAUSTED
        self._checkpoint(step=len(self.state.steps), note=f"step-{memory_step.step_number}")

    def _record_step(
        self,
        call: ToolCall,
        decision: str,
        code: str,
        ok: bool,
        started: float,
        detail: dict[str, Any],
    ) -> StepRecord:
        record = StepRecord(
            index=len(self.state.steps) + 1,
            tool_name=call.name,
            tool_call_id=call.tool_call_id,
            decision=decision,
            code=code,
            ok=ok,
            started_at=started,
            ended_at=time.time(),
            detail=detail,
        )
        self.state.add_step(record)
        return record

    def _persist(self, *, note: str = "") -> None:
        self.state_store.save(self.state)

    def _checkpoint(self, *, step: int, note: str, refresh_digest: bool = True) -> Checkpoint:
        if refresh_digest:
            self.state.workspace_digest = self.fingerprint()
        self.state_store.save(self.state)
        checkpoint = self.checkpoints.save(
            self.state,
            step=step,
            workspace_digest=self.state.workspace_digest,
            note=note,
        )
        self.audit.append(
            self.state.run_id,
            AuditEvent.CHECKPOINT_SAVED,
            actor="harness",
            decision="allow",
            code="SAVED",
            detail={"checkpoint_id": checkpoint.checkpoint_id, "step": step, "note": note},
        )
        return checkpoint

    # ---------- 查询 ----------

    def fingerprint(self) -> str:
        return self.sandbox.fingerprint()

    def handler_calls(self, tool_name: str) -> int:
        """handler 真实进入次数。G1/G2 用它证明"拒绝时 handler 0 次"。"""

        return self._handler_calls.get(tool_name, 0)

    @property
    def contract_rejections(self) -> int:
        """被完成契约拒绝的次数（H1：模型说完了，但程序不同意）。"""

        return self._contract_rejections

    def next_call_index(self) -> int:
        self._call_seq += 1
        return self._call_seq

    def budget_stop_reason(self) -> StopReason:
        if self._stop_hint is not None:
            return self._stop_hint
        if self.state.budget.exhausted() is not None:
            return StopReason.BUDGET_EXHAUSTED
        return StopReason.MAX_STEPS

    def stop(self, reason: StopReason, detail: str = "") -> None:
        self.state.stop(reason, detail)

    def result(self) -> HarnessResult:
        checkpoint = self.checkpoints.latest(self.state.run_id)
        return HarnessResult(
            run_id=self.state.run_id,
            status=self.state.status,
            stop_reason=self.state.stop_reason,
            stop_detail=self.state.stop_detail,
            final_answer=self.state.final_answer,
            steps=[step.as_dict() for step in self.state.steps],
            audit=self.audit.run_summary(self.state.run_id),
            state_path=str(self.state_store.path_for(self.state.run_id)),
            checkpoint="" if checkpoint is None else checkpoint.checkpoint_id,
        )


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _quiet_verbosity() -> Any:
    from smolagents import LogLevel

    return LogLevel.OFF


def _normalize_arguments(arguments: dict[str, Any] | str | None) -> dict[str, Any]:
    if arguments is None:
        return {}
    if isinstance(arguments, str):
        try:
            loaded = json.loads(arguments)
        except json.JSONDecodeError:
            return {"__raw__": arguments}
        return loaded if isinstance(loaded, dict) else {"__raw__": loaded}
    return dict(arguments)


def _digest_arguments(arguments: Any) -> str:
    normalized = _normalize_arguments(arguments)
    return json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _as_payload(output: Any) -> Any:
    if isinstance(output, str):
        try:
            return json.loads(output)
        except json.JSONDecodeError:
            return output
    return output


def _short(payload: Any, limit: int = 400) -> Any:
    text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
    return text[:limit]


def call_decision(decision: GateDecision) -> ToolCall:
    return ToolCall(decision.tool_call_id, decision.tool_name, dict(decision.arguments or {}))


def default_actor() -> Actor:
    return Actor(user_id="agent", permissions=frozenset({"repo:read", "repo:write", "repo:test"}))


def build_harness(
    workspace: str | Path,
    *,
    model: Any,
    task_kind: str = "code_understanding",
    budget: Budget | None = None,
    data_dir: str | Path | None = None,
    actor: Actor | None = None,
    run_id: str | None = None,
    timeout_seconds: float = 5.0,
) -> GuardedHarness:
    """工厂：把"代码理解"与"测试修复"两类任务的差异收敛成两个参数。

    `run_id` 显式传入是为了 C3：换一个进程（新的 model / 新的内存状态）恢复同一个 run。
    """

    contract = (
        CompletionContract(deliverable_globs=("artifacts/*.md",), require_test_evidence=False)
        if task_kind == "code_understanding"
        else CompletionContract(deliverable_globs=("artifacts/*.md",), require_test_evidence=True)
    )
    return GuardedHarness(
        workspace,
        model=model,
        actor=actor or default_actor(),
        data_dir=data_dir,
        sandbox_config=SandboxConfig(root=Path(workspace).resolve(), timeout_seconds=timeout_seconds),
        budget=budget,
        contract=contract,
        run_id=run_id,
        task_kind=task_kind,
    )


def iter_handler_calls(harness: GuardedHarness, names: Iterable[str]) -> dict[str, int]:
    return {name: harness.handler_calls(name) for name in names}
