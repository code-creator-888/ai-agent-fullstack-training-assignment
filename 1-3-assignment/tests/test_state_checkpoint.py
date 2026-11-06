"""State / Checkpoint 验收 C1–C4：安全步骤存档、结果未知、跨进程恢复、现场变更。

四个用例分别钉住一条语义契约：

- C1：每个安全步骤后都有一份完整存档（run/step/计划/证据/预算/待审批）；
- C2：写完了但结果没落盘 → UNKNOWN_RESULT，禁止自动重放；
- C3：换一个进程恢复，不重复已完成写入，预算计数不清零；
- C4：恢复时工作区已变 → 旧证据、旧审批全部失效，停下等人工核对。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from checkpoint import ResumeStatus, plan_resume
from fake_model import FIXED_SESSION, ScriptedModel, call, final, make_harness, make_workspace
from gate import ToolCall
from harness import WriteFileTool
from state_store import ApprovalStatus, StopReason

PLAN = ["读源码", "改边界", "跑测试", "写说明"]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


def approval_run(workspace: Path, *, plan: list[str] | None = None):
    """跑到"等审批"为止：这是一次真实的、带证据与待审批的安全边界。"""

    script = [
        call("run_test", call_id="call_t1", target="tests/test_session.py"),
        call("write_file", call_id="call_w1", path="src/session.py", content=FIXED_SESSION),
    ]
    harness = make_harness(workspace, script=script)
    result = harness.run("把过期边界改对", plan=plan or PLAN)
    return harness, result


# --------------------------------------------------------------------------- #
# C1：每个安全步骤都有一份完整存档
# --------------------------------------------------------------------------- #


def test_c1_every_safe_step_has_a_full_checkpoint(workspace: Path) -> None:
    harness, result = approval_run(workspace)

    assert result.stop_reason == StopReason.WAITING_APPROVAL
    latest = harness.checkpoints.latest(harness.state.run_id)
    assert latest is not None
    saved = latest.state

    assert saved["run_id"] == harness.state.run_id
    assert saved["plan"] == PLAN
    assert saved["steps"], "存档里没有步骤记录"
    assert saved["budget"]["steps_used"] >= 1
    assert saved["budget"]["tool_calls_used"] == 1
    assert saved["evidence"][0]["kind"] == "test"
    assert saved["approvals"][0]["status"] == "pending"
    assert saved["approvals"][0]["target"] == "src/session.py"


def test_c1_checkpoint_history_covers_each_boundary(workspace: Path) -> None:
    harness, _ = approval_run(workspace)

    history = harness.checkpoints.history(harness.state.run_id)

    # run-start + 两个步骤边界（run_test 一次、write_file 等待审批一次）
    assert len(history) >= 3
    assert [item.note for item in history][0] == "run-start"
    assert all(item.previous == (history[index - 1].checkpoint_id if index else "") for index, item in enumerate(history))


def test_c1_state_is_readable_after_stop(workspace: Path) -> None:
    harness, _ = approval_run(workspace)

    reloaded = harness.state_store.load(harness.state.run_id)

    assert reloaded.stop_reason == StopReason.WAITING_APPROVAL
    assert reloaded.status == "WAITING_APPROVAL"
    assert [step.tool_name for step in reloaded.steps] == ["run_test", "write_file"]


# --------------------------------------------------------------------------- #
# C2：写完但结果没落盘 → UNKNOWN_RESULT，禁止重放
# --------------------------------------------------------------------------- #


def test_c2_crash_after_write_lands_in_unknown_result(workspace: Path, monkeypatch) -> None:
    def crash_after_write(self, path: str, content: str) -> str:
        target = self.sandbox.resolve(path, mode="write")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        raise KeyboardInterrupt("模拟进程崩在'写完了但结果没记账'的窗口里")

    monkeypatch.setattr(WriteFileTool, "forward", crash_after_write)

    script = [
        call("write_file", call_id="call_w1", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_w2", path="src/session.py", content=FIXED_SESSION),
    ]
    first = make_harness(workspace, script=script)
    first.run("把过期边界改对")
    first.approve(first.state.approvals[-1].approval_id, by="reviewer")

    with pytest.raises(KeyboardInterrupt):
        first.resume()

    # 现场：文件确实被改了，但结果没落盘
    assert (workspace / "src" / "session.py").read_text(encoding="utf-8") == FIXED_SESSION
    journal = first.state_store.load(first.state.run_id)
    assert journal.pending_intent is not None

    # 新进程恢复：必须先判"结果未知"，而不是照着模型的话再写一遍
    second = make_harness(
        workspace,
        script=[call("write_file", call_id="call_w3", path="src/session.py", content=FIXED_SESSION)],
        run_id=first.state.run_id,
    )
    resumed = second.resume()

    assert resumed.stop_reason == StopReason.UNKNOWN_RESULT
    assert resumed.status == "STOPPED"
    assert second.handler_calls("write_file") == 0, "结果未知却被自动重放"
    assert second.state.pending_intent is not None
    assert any(
        record.event == "run.stop" and record.code == "UNKNOWN_RESULT"
        for record in second.audit.records(second.state.run_id)
    ), "审计里没有记下这次 UNKNOWN_RESULT 停机"


def test_c2_plan_resume_reads_the_journal_intent(workspace: Path) -> None:
    """只读存档（没有意图）会误判成 RESUME；带上日志才是正确的 UNKNOWN_RESULT。"""

    harness, _ = approval_run(workspace)
    journal = harness.state_store.load(harness.state.run_id)
    journal.pending_intent = journal.pending_intent or _intent()
    checkpoint = harness.checkpoints.latest(harness.state.run_id)

    assert plan_resume(checkpoint, current_digest=harness.fingerprint()).status == ResumeStatus.RESUME
    assert (
        plan_resume(checkpoint, current_digest=harness.fingerprint(), journal=journal).status
        == ResumeStatus.UNKNOWN_RESULT
    )


def _intent():
    from state_store import PendingIntent

    return PendingIntent(
        tool_name="write_file",
        tool_call_id="call_w1",
        digest="digest",
        target="src/session.py",
        payload={"path": "src/session.py"},
    )


# --------------------------------------------------------------------------- #
# C3：换进程恢复，不重复写入，计数不清零
# --------------------------------------------------------------------------- #


def test_c3_resume_in_new_process_does_not_replay_writes(workspace: Path) -> None:
    # 交付物先就位，本用例只关心"恢复后会不会重放"，不关心模型还缺什么
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")

    first, _ = approval_run(workspace)
    first.approve(first.state.approvals[-1].approval_id, by="reviewer")
    budget_before = dict(first.state.budget.as_dict())

    # 新进程：新 harness、新 model、内存里什么都没有，只有 workspace 与 data_dir 是共享的
    second = make_harness(
        workspace,
        script=[
            call("write_file", call_id="call_w2", path="src/session.py", content=FIXED_SESSION),
            call("write_file", call_id="call_w3", path="src/session.py", content=FIXED_SESSION),
            call("run_test", call_id="call_t2", target="tests/test_session.py"),
            final("已修复边界"),
        ],
        run_id=first.state.run_id,
    )
    resumed = second.resume()

    assert resumed.status == "COMPLETED"
    assert second.handler_calls("write_file") == 1, "换进程后把写入重放了一遍"
    assert (workspace / "src" / "session.py").read_text(encoding="utf-8") == FIXED_SESSION
    # 步骤表是累积的：先跑测试 → 等待审批；恢复后写入一次（OK）→ 重放被拦 → 跑测试
    assert [step["code"] for step in resumed.steps] == [
        "OK",
        "APPROVAL_REQUIRED",
        "OK",
        "APPROVAL_REPLAYED",
        "OK",
    ]
    # 预算计数不清零：新进程接着上一次的账继续记
    assert second.state.budget.tool_calls_used == budget_before["tool_calls_used"] + 2
    assert second.state.budget.writes_used == budget_before["writes_used"] + 1
    assert second.state.budget.steps_used > budget_before["steps_used"]


# --------------------------------------------------------------------------- #
# C4：恢复时工作区已变 → 旧证据、旧审批失效
# --------------------------------------------------------------------------- #


def test_c4_workspace_change_invalidates_evidence_and_approval(workspace: Path) -> None:
    first, _ = approval_run(workspace)
    approval = first.state.approvals[-1]
    first.approve(approval.approval_id, by="reviewer")

    # 人工在恢复前动了源码
    target = workspace / "src" / "session.py"
    target.write_text(target.read_text(encoding="utf-8") + "\n# 人工改动\n", encoding="utf-8")

    second = make_harness(
        workspace,
        script=[call("write_file", call_id="call_w2", path="src/session.py", content=FIXED_SESSION)],
        run_id=first.state.run_id,
    )
    resumed = second.resume()

    assert resumed.stop_reason == StopReason.WORKSPACE_CHANGED
    assert resumed.status == "STOPPED"
    assert second.handler_calls("write_file") == 0
    assert all(item.invalidated for item in second.state.evidence)
    assert all(item.invalidated_reason == "workspace-changed" for item in second.state.evidence)
    assert second.state.find_approval(approval.approval_id).status == ApprovalStatus.DENIED
    assert "人工改动" in target.read_text(encoding="utf-8"), "沿用旧审批把人工改动覆盖了"


def test_c4_invalidation_is_visible_in_audit(workspace: Path) -> None:
    first, _ = approval_run(workspace)
    (workspace / "src" / "session.py").write_text("broken\n", encoding="utf-8")

    second = make_harness(workspace, script=[], run_id=first.state.run_id)
    resumed = second.resume()

    records = second.audit.records(second.state.run_id)
    stops = [record for record in records if record.event == "run.stop" and record.actor == "resume-guard"]
    assert stops and stops[-1].code == "WORKSPACE_CHANGED"
    assert any(record.event == "checkpoint.loaded" and record.code == "RECONCILE" for record in records)
    assert resumed.stop_reason == StopReason.WORKSPACE_CHANGED
