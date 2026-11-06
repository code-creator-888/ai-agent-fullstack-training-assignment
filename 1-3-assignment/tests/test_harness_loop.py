"""Harness 循环验收 H3 / T1：唯一入口、可重复、上限停止时给出明确 StopReason。

T1 的要求是"所有 P0 都有确定性测试，且可重复通过"，
所以这里不但要跑通，还要**连跑两次逐字节比对**：同样的脚本必须得到同样的步骤序列。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from fake_model import FIXED_SESSION, call, final, make_harness, make_workspace
from harness import GuardedHarness
from state_store import Budget, StopReason


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


def read_script() -> list:
    return [call("read_file", path=p) for p in ("README.md", "src/session.py", "tests/test_session.py")]


# --------------------------------------------------------------------------- #
# 唯一入口：模型不直接碰 handler
# --------------------------------------------------------------------------- #


def test_agent_is_wired_to_the_harness(workspace: Path) -> None:
    harness = make_harness(workspace)

    assert isinstance(harness.agent.harness, GuardedHarness)
    assert harness.agent.harness is harness
    # agent 拿到的工具就是 harness 管的这几个，没有第二个执行入口
    assert {tool.name for tool in harness.agent.tools.values()} == {
        "list_files",
        "read_file",
        "write_file",
        "run_test",
        "final_answer",
    }


def test_every_handler_call_leaves_an_audit_record(workspace: Path) -> None:
    """不变的约束：没有审计记录的执行，等于在暗处发生了副作用。"""

    harness = make_harness(workspace, script=read_script())
    harness.run("读三个文件")

    records = harness.audit.records(harness.state.run_id)
    executed = [record for record in records if record.event == "exec.ok"]
    assert harness.handler_calls("read_file") == 3
    assert len(executed) == 3
    assert harness.handler_calls("read_file") == len(harness.state.steps)


def test_unknown_tool_is_rejected_and_loop_continues(workspace: Path) -> None:
    harness = make_harness(workspace, script=[call("delete_repo", path="."), call("drop_table", name="users")])

    result = harness.run("随便试试")

    assert [step.code for step in harness.state.steps] == ["UNKNOWN_TOOL", "UNKNOWN_TOOL"]
    assert harness.handler_calls("delete_repo") == 0
    assert harness.handler_calls("drop_table") == 0
    assert harness.agent.model.calls >= 2, "第一次被拒后循环应当继续，让模型换个做法"
    assert result.stop_reason is not None, "脚本用完也必须以明确的 StopReason 停下来"


# --------------------------------------------------------------------------- #
# H3：达到上限时以明确的 StopReason 停止
# --------------------------------------------------------------------------- #


def test_h3_budget_exhaustion_stops_with_explicit_reason(workspace: Path) -> None:
    harness = make_harness(
        workspace,
        script=read_script(),
        budget=Budget(max_steps=2, max_tool_calls=10),
    )

    result = harness.run("读点东西")

    assert result.status == "STOPPED"
    assert result.stop_reason == StopReason.BUDGET_EXHAUSTED
    assert result.stop_detail, "停止必须带人类可读的原因"
    assert harness.state.budget.steps_used == 2
    assert harness.handler_calls("read_file") == 2, "超出上限后不应该再执行任何工具"
    assert [step["code"] for step in result.steps] == ["OK", "OK"]


def test_h3_stop_reason_is_written_to_audit(workspace: Path) -> None:
    harness = make_harness(workspace, script=read_script(), budget=Budget(max_steps=1))

    result = harness.run("读点东西")

    stops = [record for record in harness.audit.records(harness.state.run_id) if record.event == "run.stop"]
    assert stops and stops[-1].code == str(result.stop_reason)
    assert result.stop_reason in set(StopReason)


def test_h3_waiting_approval_is_also_an_explicit_reason(workspace: Path) -> None:
    harness = make_harness(
        workspace,
        script=[call("write_file", path="src/session.py", content=FIXED_SESSION)],
    )

    result = harness.run("改边界")

    assert result.stop_reason == StopReason.WAITING_APPROVAL
    assert harness.state.status == "WAITING_APPROVAL"
    assert result.checkpoint, "停下来时也要有一份可恢复的存档"


# --------------------------------------------------------------------------- #
# T1：可重复
# --------------------------------------------------------------------------- #


def test_t1_same_script_gives_same_step_sequence(tmp_path: Path) -> None:
    sequences = []
    for index in range(2):
        workspace = make_workspace(tmp_path / f"run{index}")
        harness = make_harness(workspace, script=read_script())
        result = harness.run("读三个文件")
        sequences.append(
            {
                "steps": [(step["tool_name"], step["code"], step["ok"]) for step in result.steps],
                "events": [record.event for record in harness.audit.records(harness.state.run_id)],
                "handlers": harness.handler_calls("read_file"),
            }
        )

    assert sequences[0] == sequences[1]


def test_t1_completion_run_is_reproducible(tmp_path: Path) -> None:
    def run_once(root: Path) -> dict:
        workspace = make_workspace(root)
        (workspace / "artifacts").mkdir()
        (workspace / "artifacts" / "report.md").write_text("# 报告\n", encoding="utf-8")
        harness = make_harness(
            workspace,
            script=[
                call("write_file", path="src/session.py", content=FIXED_SESSION),
                call("write_file", path="src/session.py", content=FIXED_SESSION),
                call("run_test", target="tests/test_session.py"),
                final("已修复"),
            ],
        )
        harness.run("修边界")
        harness.approve(harness.state.approvals[-1].approval_id, by="reviewer")
        result = harness.resume()
        return {
            "status": str(result.status),
            "stop": str(result.stop_reason),
            "codes": [step["code"] for step in result.steps],
            "writes": harness.handler_calls("write_file"),
            "argv": (workspace / "src" / "session.py").read_text(encoding="utf-8"),
        }

    first = run_once(tmp_path / "a")
    second = run_once(tmp_path / "b")

    assert first == second
    assert first["stop"] == "COMPLETED"
    assert first["writes"] == 1
