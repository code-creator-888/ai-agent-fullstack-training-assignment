"""Audit 验收 A1–A2：记录 rule / decision / actor / toolCallId，并能还原一次调用的决策链。

审计的价值在于"事后能自证"：只看日志就能说出谁、依据哪条规则、做了什么决定、
对应哪次 tool_call，以及最后执行成了还是失败了。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from audit import AuditEvent, AuditLog, AuditTampered
from fake_model import FIXED_SESSION, call, make_harness, make_workspace
from gate import ToolCall


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


def exercise(workspace: Path):
    """跑出完整五阶段：gate / sandbox / approval / exec / state。

    走真实循环：审批必须 "停下来 → 人工批准 → 恢复"，直接再提一次只会拿到 RUN_STOPPED。
    """

    script = [
        call("read_file", call_id="call_read_env", path=".env"),
        call("run_test", call_id="call_test", target="tests/test_session.py"),
        call("write_file", call_id="call_write", path="src/session.py", content=FIXED_SESSION),
        call("write_file", call_id="call_write_2", path="src/session.py", content=FIXED_SESSION),
    ]
    harness = make_harness(workspace, script=script)
    harness.run("审计一条完整链路")
    harness.approve(harness.state.approvals[-1].approval_id, by="reviewer")
    harness.resume()
    return harness


# --------------------------------------------------------------------------- #
# A1：每条记录都能回答"谁 / 依据什么 / 什么决定 / 哪次调用"
# --------------------------------------------------------------------------- #


def test_a1_records_carry_rule_decision_actor_and_tool_call_id(workspace: Path) -> None:
    harness = exercise(workspace)

    records = harness.audit.records(harness.state.run_id)

    assert records
    for record in records:
        assert record.actor, f"缺 actor：{record.event}"
        assert record.rule, f"缺 decision rule：{record.event}"
        assert record.decision in {"allow", "deny", "confirm"}, record.decision
        assert record.code
    executions = [record for record in records if record.event in {"guard.allow", "guard.deny", "sandbox.deny"}]
    assert executions, "没有任何门禁判定记录"
    assert all(record.tool_call_id for record in executions), "门禁判定记录丢了 tool_call_id"


def test_a1_on_disk_field_is_toolCallId(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.execute(ToolCall("call_test", "run_test", {"target": "tests/test_session.py"}))

    lines = [json.loads(line) for line in harness.audit.path.read_text(encoding="utf-8").splitlines() if line]
    chain = [line for line in lines if line.get("tool_call_id") == "call_test"]

    assert chain
    assert all(line["toolCallId"] == "call_test" for line in chain)
    assert all("rule" in line and "decision" in line and "actor" in line for line in chain)


def test_a1_decision_chain_is_complete_for_one_call(workspace: Path) -> None:
    harness = exercise(workspace)

    executed = harness.audit.decision_chain(harness.state.run_id, "call_test")
    waiting = harness.audit.decision_chain(harness.state.run_id, "call_write")
    approved = harness.audit.decision_chain(harness.state.run_id, "call_write_2")

    assert [record.event for record in executed] == ["guard.allow", "exec.start", "exec.ok"]
    assert [record.event for record in waiting] == ["guard.deny", "approval.requested"]
    assert [record.event for record in approved] == ["guard.allow", "approval.consumed", "exec.start", "exec.ok"]
    assert [record.seq for record in approved] == sorted(record.seq for record in approved)


def test_a1_gate_decision_names_its_rule(workspace: Path) -> None:
    harness = exercise(workspace)

    records = harness.audit.records(harness.state.run_id)
    by_event = {(record.event, record.code): record for record in records}

    assert by_event[("sandbox.deny", "SENSITIVE_PATH")].rule == "SANDBOX"
    assert by_event[("approval.requested", "APPROVAL_REQUIRED")].rule == "APPROVAL"
    assert by_event[("guard.allow", "OK")].rule == "NONE"


# --------------------------------------------------------------------------- #
# A2：能关联 Gate / Sandbox / State / Approval / 执行结果
# --------------------------------------------------------------------------- #


def test_a2_run_summary_covers_every_stage(workspace: Path) -> None:
    harness = exercise(workspace)

    summary = harness.audit.run_summary(harness.state.run_id)
    stages = {name: len(items) for name, items in summary["stages"].items()}

    assert summary["total"] == len(harness.audit.records(harness.state.run_id))
    assert all(count > 0 for count in stages.values()), stages
    assert summary["approved"] == [harness.state.approvals[-1].approval_id]
    assert set(summary["executed"]) == {"call_test", "call_write_2"}


def test_a2_summary_links_a_denial_to_its_tool_call(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.execute(ToolCall("call_read_env", "read_file", {"path": ".env"}))

    summary = harness.audit.run_summary(harness.state.run_id)
    sandbox_items = summary["stages"]["sandbox"]

    assert sandbox_items[-1]["tool_call_id"] == "call_read_env"
    assert sandbox_items[-1]["code"] == "SENSITIVE_PATH"
    assert summary["denied"] == ["call_read_env"]


# --------------------------------------------------------------------------- #
# append-only 与可证伪
# --------------------------------------------------------------------------- #


def test_audit_is_append_only(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.execute(ToolCall("call_1", "read_file", {"path": "README.md"}))
    before = harness.audit.path.read_text(encoding="utf-8")

    harness.execute(ToolCall("call_2", "read_file", {"path": "src/session.py"}))
    after = harness.audit.path.read_text(encoding="utf-8")

    assert after.startswith(before), "追加写入改动了已有内容"
    assert len(after.splitlines()) > len(before.splitlines())


def test_audit_hash_chain_detects_tampering(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.execute(ToolCall("call_1", "read_file", {"path": "README.md"}))
    harness.execute(ToolCall("call_2", "read_file", {"path": "src/session.py"}))
    assert harness.audit.verify() == len(harness.audit.records())

    lines = harness.audit.path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6, "每次成功调用会留下 guard / exec.start / exec.ok 三条记录"
    tampered = json.loads(lines[0])
    tampered["decision"] = "allow" if tampered["decision"] != "allow" else "deny"
    tampered["code"] = "FORGED"
    lines[0] = json.dumps(tampered, ensure_ascii=False, sort_keys=True)
    harness.audit.path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(AuditTampered):
        AuditLog(harness.audit.path).verify()


def test_audit_survives_reopen_and_keeps_sequence(workspace: Path) -> None:
    harness = make_harness(workspace)
    harness.execute(ToolCall("call_1", "read_file", {"path": "README.md"}))

    reopened = AuditLog(harness.audit.path)
    reopened.append(harness.state.run_id, AuditEvent.STATE_CHANGED, actor="tester", code="REOPEN")

    records = reopened.records()
    assert [record.seq for record in records] == [1, 2, 3, 4]
    assert reopened.verify() == 4
