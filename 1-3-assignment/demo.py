"""作业三演示：Guarded Harness 的三份记录 —— 完整运行、审计、Checkpoint 恢复。

全部调用只经 `GuardedHarness.run()/resume()`（与测试同一条入口），不直接调 handler，
也不绕过 Gate。模型这一层换成脚本（`tests/fake_model.py` 里那份），
这样演示跑的就是测试跑的同一条路径，且不需要真实 API Key。

在仓库根目录执行：

    uv run python 1-3-assignment/demo.py            # 现场建在临时目录
    uv run python 1-3-assignment/demo.py --out /tmp/demo   # 指定输出目录

四段演示对应四类"程序不同意"的时刻：

1. 门禁与沙箱：非法参数 / 越界路径 / 敏感文件 / 未知工具 / 重复动作，以及 H1 的完成拒绝；
2. 完整运行：审批 → 恢复 → 写入一次 → 重放被拒 → 跑测试 → 交付物 → 完成契约通过；
3. 崩溃恢复：写完但结果没记账 → UNKNOWN_RESULT，换进程恢复也不得重放；
4. 现场变更：恢复时工作区已变 → 旧证据与旧审批一起失效。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# 演示与测试共用同一份 Fake Model：FIXED_SESSION / FIX_REPORT / make_workspace 只有一处定义
sys.path.insert(0, str(HERE / "tests"))

from fake_model import FIXED_SESSION, FIX_REPORT, ScriptedModel, call, final, make_workspace  # noqa: E402
from harness import GuardedHarness, WriteFileTool, build_harness  # noqa: E402
from state_store import Budget, StopReason  # noqa: E402


def banner(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def emit(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def show_run(label: str, harness: GuardedHarness, result: Any) -> None:
    """一条"运行记录"：状态、停止原因、逐步决策、handler 真实进入次数。"""

    emit(
        {
            "record": label,
            "run_id": result.run_id,
            "status": str(result.status),
            "stop_reason": str(result.stop_reason),
            "stop_detail": result.stop_detail,
            "final_answer": result.final_answer,
            "steps": [
                {"#": step["index"], "tool": step["tool_name"], "call": step["tool_call_id"],
                 "decision": step["decision"], "code": step["code"], "ok": step["ok"]}
                for step in result.steps
            ],
            "handler_calls": {
                name: harness.handler_calls(name) for name in ("read_file", "write_file", "run_test")
            },
            "budget": harness.state.budget.as_dict(),
        }
    )


def show_audit(harness: GuardedHarness) -> None:
    """一份"审计记录"：每条都能回答 谁 / 依据哪条规则 / 什么决定 / 哪次 tool_call。"""

    records = harness.audit.records(harness.state.run_id)
    print(f"audit.jsonl = {harness.audit.path}（{len(records)} 条，哈希链校验 {harness.audit.verify()} 条）")
    for record in records:
        print(
            json.dumps(
                {
                    "seq": record.seq,
                    "event": record.event,
                    "rule": record.rule,
                    "decision": record.decision,
                    "code": record.code,
                    "actor": record.actor,
                    "tool": record.tool_name,
                    "toolCallId": record.tool_call_id,
                },
                ensure_ascii=False,
            )
        )
    print("---- 按阶段汇总 ----")
    summary = harness.audit.run_summary(harness.state.run_id)
    emit({name: len(items) for name, items in summary["stages"].items()})
    print("---- 单次调用的决策链 ----")
    for tool_call_id in ("call_11", "call_12", "call_13", "call_14", "call_15"):
        chain = harness.audit.decision_chain(harness.state.run_id, tool_call_id)
        print(f"{tool_call_id}: {' → '.join(record.event for record in chain)}")


def show_checkpoint(harness: GuardedHarness) -> None:
    """一份"Checkpoint 恢复记录"：存档序列 + 最近一份存档里到底存了什么。"""

    history = harness.checkpoints.history(harness.state.run_id)
    latest = harness.checkpoints.latest(harness.state.run_id)
    assert latest is not None
    print(f"checkpoint 目录 = {harness.checkpoints.root}")
    print("存档序列：" + " → ".join(f"{item.note}@{item.step}" for item in history))
    saved = latest.state
    emit(
        {
            "checkpoint_id": latest.checkpoint_id,
            "previous": latest.previous,
            "step": latest.step,
            "workspace_digest": latest.workspace_digest,
            "stored_run": {
                "run_id": saved["run_id"],
                "status": saved["status"],
                "plan": saved["plan"],
                "steps": [step["code"] for step in saved["steps"]],
                "evidence": [
                    {"kind": item["kind"], "passed": item["passed"], "invalidated": item["invalidated"]}
                    for item in saved["evidence"]
                ],
                "approvals": [
                    {"tool": item["tool_name"], "status": item["status"], "target": item["target"]}
                    for item in saved["approvals"]
                ],
                "budget": saved["budget"],
                "pending_intent": saved["pending_intent"],
                "stop_reason": saved["stop_reason"],
            },
        }
    )


# --------------------------------------------------------------------------- #
# 1. 门禁与沙箱：模型被拒，handler 一次都没进
# --------------------------------------------------------------------------- #


def demo_gate(root: Path) -> None:
    banner("1. 门禁与沙箱：G1 参数 / S1 逃逸 / S2 敏感文件 / G2 重复动作 / H1 完成拒绝")
    workspace = make_workspace(root / "gate")
    script = [
        call("read_file", call_id="call_01", path="README.md"),
        call("read_file", call_id="call_02", path="artifacts/../../.env"),  # 想读工作区外的密钥
        call("read_file", call_id="call_03", path=".env"),  # 敏感文件
        call("read_file", call_id="call_04"),  # 缺必填参数
        call("delete_repo", call_id="call_05", path="."),  # 根本不存在的工具
        call("read_file", call_id="call_06", path="README.md"),  # 同工具同参数第 2 次
        call("read_file", call_id="call_07", path="README.md"),  # 第 3 次：执行前拦截
        final("我都做完了，可以交付"),  # 没有任何交付物 → 完成契约拒绝
    ]
    harness = build_harness(workspace, model=ScriptedModel(script), data_dir=workspace.parent / "data")
    result = harness.run("演示：让模型先把所有门禁撞一遍", plan=["读文件", "改代码"])

    show_run("1. 门禁与沙箱 (run)", harness, result)
    print(f"完成契约拒绝次数 = {harness.contract_rejections}（模型说「做完了」，程序不同意）")
    print(f"停止原因 = {result.stop_reason}：脚本被用完，而轮数预算也到顶（H3）")
    print(f"工作区外的 .env 是否被读到：{(workspace.parent / '.env').read_text()!r}")


# --------------------------------------------------------------------------- #
# 2. 完整运行：审批 → 恢复 → 完成
# --------------------------------------------------------------------------- #


def demo_full_run(root: Path) -> None:
    banner("2. 完整运行：G3 审批 → C3 恢复 → G4 重放拒绝 → H2 证据 → 完成契约通过")
    workspace = make_workspace(root / "flow")
    script = [
        call("run_test", call_id="call_10", target="tests/test_session.py"),  # 修复前：失败
        call("write_file", call_id="call_11", path="src/session.py", content=FIXED_SESSION),  # 等审批
        call("write_file", call_id="call_12", path="src/session.py", content=FIXED_SESSION),  # 恢复后执行
        call("write_file", call_id="call_13", path="src/session.py", content=FIXED_SESSION),  # 重放：拒绝
        call("write_file", call_id="call_14", path="artifacts/report.md", content=FIX_REPORT),  # 等审批
        call("write_file", call_id="call_15", path="artifacts/report.md", content=FIX_REPORT),  # 恢复后执行
        call("run_test", call_id="call_16", target="tests/test_session.py"),  # 修复后：通过
        final("is_expired 的边界从 > 改为 >=，并附上修复说明 artifacts/report.md"),
    ]
    harness = build_harness(
        workspace,
        model=ScriptedModel(script),
        data_dir=workspace.parent / "data",
        task_kind="fix_test",
        budget=Budget(max_steps=12, max_tool_calls=30, max_writes=5),
    )

    first = harness.run("修好会话过期边界", plan=["读源码", "改边界", "跑测试", "写说明"])
    show_run("2a. 首次运行（停在等审批）", harness, first)
    approval = harness.state.approvals[-1]
    print(f"待审批：{approval.approval_id} → {approval.tool_name} {approval.target}")
    print(f"此时 src/session.py 是否已被改：{FIXED_SESSION == (workspace / 'src' / 'session.py').read_text()}")
    show_checkpoint(harness)

    harness.approve(approval.approval_id, by="reviewer")
    second = harness.resume()
    show_run("2b. 批准后恢复（写入一次、重放被拒、再等第二个审批）", harness, second)

    second_approval = harness.state.approvals[-1]
    harness.approve(second_approval.approval_id, by="reviewer")
    third = harness.resume()
    show_run("2c. 再次恢复（跑测试 + 交付物 → 完成契约通过）", harness, third)
    print(f"final_answer = {third.final_answer!r}")
    print(f"最终 stop_reason = {third.stop_reason}（{third.stop_detail}）")

    banner("2'. 审计记录（同一次 run 的完整决策链）")
    show_audit(harness)
    banner("2''. Checkpoint 恢复记录（最终态）")
    show_checkpoint(harness)


# --------------------------------------------------------------------------- #
# 3. 崩溃恢复：写完但结果没落盘
# --------------------------------------------------------------------------- #


def demo_crash(root: Path) -> None:
    banner("3. 崩溃恢复：C2 写完未记账 → UNKNOWN_RESULT，换进程也不得重放")
    workspace = make_workspace(root / "crash")
    script = [
        call("write_file", call_id="call_20", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_21", path="src/session.py", content=FIXED_SESSION),
    ]
    first = build_harness(
        workspace, model=ScriptedModel(script), data_dir=workspace.parent / "data", task_kind="fix_test"
    )
    first.run("修好会话过期边界")
    first.approve(first.state.approvals[-1].approval_id, by="reviewer")

    real_forward = WriteFileTool.forward

    def crash_after_write(self: WriteFileTool, path: str, content: str) -> str:
        real_forward(self, path, content)  # 文件真的被改了
        raise KeyboardInterrupt("模拟进程崩在'写完了但结果没记账'的窗口里")

    WriteFileTool.forward = crash_after_write  # type: ignore[method-assign]
    try:
        first.resume()
    except KeyboardInterrupt as error:
        print(f"进程崩溃：{error}")
    finally:
        WriteFileTool.forward = real_forward  # type: ignore[method-assign]

    journal = first.state_store.load(first.state.run_id)
    emit(
        {
            "崩溃现场": {
                "文件已改": (workspace / "src" / "session.py").read_text(encoding="utf-8") == FIXED_SESSION,
                "pending_intent": None if journal.pending_intent is None else journal.pending_intent.as_dict(),
            }
        }
    )

    # 新进程：新的 harness / 新的 model，内存里什么都没有，只有 workspace 与 data_dir 共享
    second = build_harness(
        workspace,
        model=ScriptedModel([]),
        data_dir=workspace.parent / "data",
        task_kind="fix_test",
        run_id=first.state.run_id,
    )
    resumed = second.resume()
    emit(
        {
            "恢复判定": {
                "status": str(resumed.status),
                "stop_reason": str(resumed.stop_reason),
                "stop_detail": resumed.stop_detail,
                "handler_calls": second.handler_calls("write_file"),
                "pending_intent 仍在": second.state.pending_intent is not None,
            }
        }
    )
    print("结论：结果未知时只报 UNKNOWN_RESULT 并停下，绝不自作主张再写一遍。")


# --------------------------------------------------------------------------- #
# 4. 现场变更：旧证据、旧审批一起失效
# --------------------------------------------------------------------------- #


def demo_workspace_changed(root: Path) -> None:
    banner("4. 恢复前工作区已变：C4 旧证据与旧审批失效")
    workspace = make_workspace(root / "changed")
    first = build_harness(
        workspace,
        model=ScriptedModel([
            call("run_test", call_id="call_30", target="tests/test_session.py"),
            call("write_file", call_id="call_31", path="src/session.py", content=FIXED_SESSION),
        ]),
        data_dir=workspace.parent / "data",
        task_kind="fix_test",
    )
    first.run("修好会话过期边界")
    approval = first.state.approvals[-1]
    first.approve(approval.approval_id, by="reviewer")

    # 人工在恢复前动了源码
    target = workspace / "src" / "session.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# 人工改动\n", encoding="utf-8")
    print("人工在恢复前改了 src/session.py")

    second = build_harness(
        workspace,
        model=ScriptedModel([]),
        data_dir=workspace.parent / "data",
        task_kind="fix_test",
        run_id=first.state.run_id,
    )
    resumed = second.resume()
    emit(
        {
            "恢复判定": {
                "status": str(resumed.status),
                "stop_reason": str(resumed.stop_reason),
                "stop_detail": resumed.stop_detail,
                "handler_calls": second.handler_calls("write_file"),
            },
            "证据": [
                {"kind": item.kind, "passed": item.passed, "invalidated": item.invalidated,
                 "reason": item.invalidated_reason}
                for item in second.state.evidence
            ],
            "审批": [
                {"approval_id": item.approval_id, "status": str(item.status), "decided_by": item.decided_by}
                for item in second.state.approvals
            ],
        }
    )
    print("结论：旧审批不能把人工改动覆盖回去，必须先人工核对。")


def main() -> None:
    parser = argparse.ArgumentParser(description="Guarded Harness 演示")
    parser.add_argument("--out", type=Path, default=None, help="演示现场根目录（默认临时目录）")
    args = parser.parse_args()

    root = args.out or Path(tempfile.mkdtemp(prefix="guarded-harness-"))
    root.mkdir(parents=True, exist_ok=True)
    print(f"演示现场：{root}")

    demo_gate(root)
    demo_full_run(root)
    demo_crash(root)
    demo_workspace_changed(root)

    banner("结束：三份记录在哪里")
    emit(
        {
            "演示现场": str(root),
            "完整运行记录": "上面 2a / 2b / 2c 三段 JSON（status / stop_reason / steps / handler_calls / budget）",
            "审计记录": "2'. 段逐条输出，落盘文件在 <现场>/flow/data/audit.jsonl",
            "Checkpoint 恢复记录": "2''. 段与 3. 段（存档序列、存档内容、UNKNOWN_RESULT 判定）",
        }
    )
    print(f"（StopReason 全集：{', '.join(str(item) for item in StopReason)}）")


if __name__ == "__main__":
    main()
