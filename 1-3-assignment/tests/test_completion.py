"""完成契约验收 H1–H2：交付物、证据新鲜度、"我说完了"不算数。

H1：没有交付物时 final answer 必须被拒，而且被拒的答案不能被记成 `final_answer`；
H2：测试通过后又改了源码，旧证据立刻过期，必须对当前版本重跑。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fake_model import FIXED_SESSION, call, final, make_harness, make_workspace
from gate import ToolCall
from state_store import Budget, PendingIntent, StopReason
from test_state_checkpoint import approval_run


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


# --------------------------------------------------------------------------- #
# H1：没有交付物 → final answer 被拒
# --------------------------------------------------------------------------- #


def test_h1_final_answer_without_deliverable_is_rejected(workspace: Path) -> None:
    harness = make_harness(
        workspace,
        script=[final("我已经全部改好了")],
        budget=Budget(max_steps=1),
    )

    result = harness.run("修好边界")

    assert harness.contract_rejections == 1
    assert result.final_answer == "", "被拒的答案不能预支 final_answer 的身份"
    assert result.stop_reason == StopReason.BUDGET_EXHAUSTED
    rejected = [record for record in harness.audit.records(harness.state.run_id) if record.code == "COMPLETION_REJECTED"]
    assert rejected and any("缺少交付物" in reason for reason in rejected[0].detail["reasons"])


def test_h1_empty_deliverable_does_not_count(workspace: Path) -> None:
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("", encoding="utf-8")
    harness = make_harness(workspace, task_kind="code_understanding")

    report = harness.check_completion("做完了")

    assert report.ok is False
    assert any("缺少交付物" in reason for reason in report.reasons)


def test_h1_happy_path_passes_the_contract(workspace: Path) -> None:
    harness = make_harness(workspace, task_kind="code_understanding")
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "login-flow.md").write_text("# 登录流程\n", encoding="utf-8")

    report = harness.check_completion("登录流程是 xxx")

    assert report.ok is True
    assert report.deliverables == ["artifacts/login-flow.md"]
    assert harness.state.final_answer == "登录流程是 xxx"


def test_h1_pending_intent_blocks_completion(workspace: Path) -> None:
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")
    harness = make_harness(workspace, task_kind="code_understanding")
    harness.state.pending_intent = PendingIntent(
        tool_name="write_file",
        tool_call_id="call_w1",
        digest="digest",
        target="src/session.py",
    )

    report = harness.check_completion("做完了")

    assert report.ok is False
    assert any("未落定" in reason for reason in report.reasons)


# --------------------------------------------------------------------------- #
# H2：测试通过后改源码 → 旧证据失效
# --------------------------------------------------------------------------- #


def test_h2_evidence_goes_stale_when_source_changes(workspace: Path) -> None:
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")
    harness = make_harness(workspace)

    target = workspace / "src" / "session.py"
    target.write_text(FIXED_SESSION, encoding="utf-8")
    harness.execute(ToolCall("call_t1", "run_test", {"target": "tests/test_session.py"}))
    assert harness.state.latest_evidence("test").passed is True

    # 测试通过之后又动了一版源码：证据对应的是旧版本，不能再拿来交差
    target.write_text(FIXED_SESSION + "\n# 顺手再调一行\n", encoding="utf-8")

    report = harness.check_completion("改好了")

    assert report.ok is False
    assert any("旧版本源码" in reason for reason in report.reasons)
    assert harness.state.latest_evidence("test").invalidated is True
    assert harness.state.latest_evidence("test").invalidated_reason


def test_h2_rerunning_the_test_restores_a_fresh_evidence(workspace: Path) -> None:
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")
    harness = make_harness(workspace)
    (workspace / "src" / "session.py").write_text(FIXED_SESSION, encoding="utf-8")

    harness.execute(ToolCall("call_t1", "run_test", {"target": "tests/test_session.py"}))
    report = harness.check_completion("改好了")

    assert report.ok is True
    assert harness.state.latest_evidence("test").passed is True


def test_h2_contract_rejects_until_evidence_is_fresh(workspace: Path) -> None:
    """跑通 → 改源码 → 再跑通：契约只在"当前源码"上有证据时才放行。"""

    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")
    harness = make_harness(workspace, task_kind="fix_test")

    harness.execute(ToolCall("call_t1", "run_test", {"target": "tests/test_session.py"}))
    assert harness.check_completion("先试一下").ok is False  # 用例还是失败状态

    (workspace / "src" / "session.py").write_text(FIXED_SESSION, encoding="utf-8")
    assert harness.check_completion("改完了").ok is False  # 旧证据 + 源码已变

    harness.execute(ToolCall("call_t2", "run_test", {"target": "tests/test_session.py"}))
    assert harness.check_completion("改完了，测试通过").ok is True


def test_h2_approval_does_not_refresh_evidence(workspace: Path) -> None:
    """审批只改变"能不能执行"，不改变"证据是否对应当前源码"。"""

    harness, _ = approval_run(workspace)
    harness.approve(harness.state.approvals[-1].approval_id, by="reviewer")
    (workspace / "src" / "session.py").write_text(FIXED_SESSION, encoding="utf-8")

    report = harness.check_completion("改好了")

    assert report.ok is False
    assert any("旧版本源码" in reason for reason in report.reasons)
