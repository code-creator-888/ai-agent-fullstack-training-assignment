"""Gate 验收 G1–G4：所有 Tool Call 的唯一入口，拒绝不进入 handler。

判据一律是"handler 进入次数"，而不是 Gate 自己说拒绝：
Gate 说拒绝但 handler 已经跑过，等于没有门禁。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fake_model import FIXED_SESSION, call, final, make_harness, make_workspace
from gate import Actor, ApprovalRequired, ToolCall, argument_digest
from state_store import ApprovalStatus, Budget, StopReason


def run_call(harness, name: str, *, call_id: str = "call_x", **arguments) -> dict:
    """经 `harness.execute`（= 唯一入口）调用一次，把等待审批也折成结构化结果。"""

    try:
        return json.loads(harness.execute(ToolCall(call_id, name, arguments)))
    except ApprovalRequired as error:
        return {"ok": False, "code": "APPROVAL_REQUIRED", "approval_id": error.approval_id}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


# --------------------------------------------------------------------------- #
# G1：参数非法时 handler 0 次
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("name", "arguments", "reason"),
    [
        ("read_file", {}, "缺必填字段"),
        ("read_file", {"path": 123}, "类型不对"),
        ("read_file", {"path": "README.md", "extra": "x"}, "多传字段（extra=forbid）"),
        ("write_file", {"path": "src/a.py"}, "写文件缺 content"),
        ("run_test", {"target": "tests/test_session.py", "timeout": 3}, "模型不能自带执行参数"),
    ],
)
def test_g1_invalid_arguments_never_reach_handler(workspace: Path, name, arguments, reason) -> None:
    harness = make_harness(workspace)

    payload = run_call(harness, name, **arguments)

    assert payload["ok"] is False, reason
    assert payload["code"] == "INVALID_ARGUMENT"
    assert payload["rule"] == "SCHEMA"
    assert harness.handler_calls(name) == 0, f"{reason}：参数非法却进了 handler"
    assert harness.state.steps[-1].code == "INVALID_ARGUMENT"


def test_g1_structured_error_keeps_original_tool_call_id(workspace: Path) -> None:
    harness = make_harness(workspace)

    payload = run_call(harness, "read_file", call_id="call_bad_001", path=["不是字符串"])

    assert payload["tool_call_id"] == "call_bad_001"
    assert payload["toolCallId"] == "call_bad_001"


def test_g1_rejection_is_visible_to_the_model(workspace: Path) -> None:
    """拒绝不是"程序里记一笔"，模型必须收到带原 id 的结构化错误，才能换个做法。"""

    harness = make_harness(
        workspace,
        script=[call("read_file", call_id="call_bad_002", path=".env"), final("好的")],
    )

    harness.run("读一下 README")

    observations = harness.agent.model.observations()
    assert any("call_bad_002" in text for text in observations)
    assert any("SENSITIVE_PATH" in text for text in observations)


# --------------------------------------------------------------------------- #
# G2：同工具同参数的第三次调用在执行前被拦下
# --------------------------------------------------------------------------- #


def test_g2_third_identical_call_is_blocked(workspace: Path) -> None:
    harness = make_harness(workspace)

    first = run_call(harness, "read_file", call_id="call_r1", path="README.md")
    second = run_call(harness, "read_file", call_id="call_r2", path="README.md")
    third = run_call(harness, "read_file", call_id="call_r3", path="README.md")

    assert (first["ok"], second["ok"]) == (True, True)
    assert third["ok"] is False
    assert third["code"] == "DUPLICATE_ACTION"
    assert third["rule"] == "DUPLICATE_ACTION"
    # 前两次真的执行了，第三次没有：这正是"在执行前拦截"
    assert harness.handler_calls("read_file") == 2
    assert [step.code for step in harness.state.steps] == ["OK", "OK", "DUPLICATE_ACTION"]


def test_g2_denied_calls_do_not_count_as_executed(workspace: Path) -> None:
    """参数被拒的那几次不能算进"已放行"，否则合法调用会被提前判定成重复。"""

    harness = make_harness(workspace)
    for _ in range(3):
        run_call(harness, "read_file", path=123)  # 三次非法，全部 SCHEMA 拒绝

    payload = run_call(harness, "read_file", path="README.md")

    assert payload["ok"] is True
    assert harness.handler_calls("read_file") == 1


# --------------------------------------------------------------------------- #
# G3：未审批的高风险写操作 → WAITING_APPROVAL，且 handler 0 次
# --------------------------------------------------------------------------- #


def test_g3_unapproved_write_stops_run_before_handler(workspace: Path) -> None:
    harness = make_harness(workspace, script=[call("write_file", path="src/session.py", content=FIXED_SESSION)])

    result = harness.run("把边界改对")

    assert result.status == "WAITING_APPROVAL"
    assert result.stop_reason == StopReason.WAITING_APPROVAL
    assert harness.handler_calls("write_file") == 0, "还没审批就写进去了"
    assert (workspace / "src" / "session.py").read_text(encoding="utf-8") != FIXED_SESSION

    approval = harness.state.approvals[-1]
    assert approval.status == ApprovalStatus.PENDING
    assert approval.target == "src/session.py"
    assert approval.argument_digest == argument_digest(
        "write_file", {"path": "src/session.py", "content": FIXED_SESSION}
    )
    assert result.steps[-1]["code"] == "APPROVAL_REQUIRED"


# --------------------------------------------------------------------------- #
# G4：审批后重复执行，第二次被拒绝
# --------------------------------------------------------------------------- #


def test_g4_approved_action_runs_once_then_replay_is_denied(workspace: Path) -> None:
    (workspace / "artifacts").mkdir()
    (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")

    model_script = [
        call("write_file", call_id="call_w1", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_w2", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_w3", path="src/session.py", content=FIXED_SESSION),
        call("run_test", call_id="call_t1", target="tests/test_session.py"),
        final("已修复"),
    ]
    harness = make_harness(workspace, script=model_script)

    first = harness.run("把边界改对")
    harness.approve(harness.state.approvals[-1].approval_id, by="reviewer")
    resumed = harness.resume()

    codes = [step["code"] for step in resumed.steps]
    assert codes == ["APPROVAL_REQUIRED", "OK", "APPROVAL_REPLAYED", "OK"], codes
    assert harness.handler_calls("write_file") == 1, "同一个审批被执行了两次"
    assert resumed.status == "COMPLETED"
    assert resumed.stop_reason == StopReason.COMPLETED
    assert first.steps[-1]["code"] == "APPROVAL_REQUIRED"


def test_g4_denied_approval_blocks_the_action(workspace: Path) -> None:
    """拒绝也必须是终局：恢复后模型再提同一个调用，拿到的是 APPROVAL_DENIED，而不是重试机会。"""

    script = [
        call("write_file", call_id="call_w1", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_w2", path="src/session.py", content=FIXED_SESSION),
    ]
    harness = make_harness(workspace, script=script)
    harness.run("把边界改对")

    approval = harness.state.approvals[-1]
    harness.reject(approval.approval_id, by="reviewer", reason="不该改这个文件")
    resumed = harness.resume()

    assert harness.state.find_approval(approval.approval_id).status == ApprovalStatus.DENIED
    assert resumed.steps[-1]["code"] == "APPROVAL_DENIED"
    assert harness.handler_calls("write_file") == 0
    assert resumed.status == "STOPPED"


# --------------------------------------------------------------------------- #
# 其余门禁：未知工具 / 权限 / 预算 / 已停机
# --------------------------------------------------------------------------- #


def test_unknown_tool_and_permission_are_denied(workspace: Path) -> None:
    read_only = make_harness(workspace, actor=Actor(user_id="intern", permissions=frozenset({"repo:read"})))
    unknown = run_call(read_only, "delete_repo", path="src")
    denied = run_call(read_only, "write_file", path="src/session.py", content="x")

    assert unknown["code"] == "UNKNOWN_TOOL"
    assert denied["code"] == "PERMISSION_DENIED"
    assert denied["rule"] == "PERMISSION"
    assert read_only.handler_calls("write_file") == 0


def test_budget_exhaustion_blocks_before_handler(workspace: Path) -> None:
    harness = make_harness(workspace, budget=Budget(max_tool_calls=1, max_steps=5))

    first = run_call(harness, "read_file", path="README.md")
    second = run_call(harness, "read_file", path="src/session.py")

    assert first["ok"] is True
    assert second["ok"] is False
    assert second["code"] == "BUDGET_EXHAUSTED"
    assert harness.handler_calls("read_file") == 1


def test_stopped_run_accepts_no_more_calls(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.stop(StopReason.INTERRUPTED, "用户取消")

    payload = run_call(harness, "read_file", path="README.md")

    assert payload["code"] == "RUN_STOPPED"
    assert harness.handler_calls("read_file") == 0
