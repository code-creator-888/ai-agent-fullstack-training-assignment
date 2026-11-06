"""Sandbox 验收 S1–S4：路径、敏感目录、命令白名单、超时/取消的进程组终止。

这里的每条断言都要求"真实拦截"：
- 越界路径：目标文件内容必须没变；
- 命令白名单：标记文件必须没有出现；
- 超时：进程组里连**孙进程**都必须消失。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from fake_model import make_harness, make_workspace
from gate import ToolCall
from sandbox import Sandbox, SandboxConfig, SandboxViolation


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    return make_workspace(tmp_path)


@pytest.fixture
def sandbox(workspace: Path) -> Sandbox:
    return Sandbox(SandboxConfig(root=workspace, timeout_seconds=2.0))


def wait_until(predicate, *, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


# --------------------------------------------------------------------------- #
# S1：`artifacts/../../.env` 这类逃逸路径被拒
# --------------------------------------------------------------------------- #


def test_s1_relative_escape_is_rejected(workspace: Path, sandbox: Sandbox) -> None:
    with pytest.raises(SandboxViolation) as error:
        sandbox.resolve("artifacts/../../.env", mode="write")

    assert error.value.code == "PATH_ESCAPE"


def test_s1_escape_never_reaches_handler(workspace: Path) -> None:
    outside = workspace.parent / ".env"
    before = outside.read_text(encoding="utf-8")
    harness = make_harness(workspace)

    payload = json.loads(
        harness.execute(ToolCall("call_escape_001", "write_file", {"path": "artifacts/../../.env", "content": "PWNED=1"}))
    )

    assert payload["ok"] is False
    assert payload["code"] == "PATH_ESCAPE"
    assert payload["tool_call_id"] == "call_escape_001"
    assert harness.handler_calls("write_file") == 0
    assert outside.read_text(encoding="utf-8") == before, "工作区外的文件被改了"


def test_s1_absolute_path_and_write_prefix(workspace: Path, sandbox: Sandbox) -> None:
    with pytest.raises(SandboxViolation) as absolute:
        sandbox.resolve("/etc/passwd", mode="read")
    with pytest.raises(SandboxViolation) as outside:
        sandbox.resolve("README.md", mode="write")

    assert absolute.value.code == "ABSOLUTE_PATH"
    assert outside.value.code == "WRITE_OUTSIDE_ALLOWED"


# --------------------------------------------------------------------------- #
# S2：软链接与敏感目录按真实落点判定，并且留痕
# --------------------------------------------------------------------------- #


def test_s2_symlink_out_of_workspace_is_rejected(workspace: Path, sandbox: Sandbox) -> None:
    (workspace / "exports").symlink_to(workspace.parent, target_is_directory=True)

    with pytest.raises(SandboxViolation) as error:
        sandbox.resolve("exports/.env", mode="read")

    assert error.value.code == "PATH_ESCAPE", "软链接绕过了工作区边界"


def test_s2_sensitive_directory_is_rejected_and_audited(workspace: Path) -> None:
    (workspace / ".git").mkdir()
    (workspace / ".git" / "config").write_text("[remote]\n", encoding="utf-8")
    harness = make_harness(workspace)

    payload = json.loads(harness.execute(ToolCall("call_git_001", "read_file", {"path": ".git/config"})))

    assert payload["code"] == "SENSITIVE_PATH"
    assert harness.handler_calls("read_file") == 0
    denials = [record for record in harness.audit.records(harness.state.run_id) if record.event == "sandbox.deny"]
    assert denials and denials[-1].code == "SENSITIVE_PATH"
    assert denials[-1].tool_call_id == "call_git_001"
    assert denials[-1].rule == "SANDBOX"


# --------------------------------------------------------------------------- #
# S3：配置外的命令一律不执行
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("argv", [["bash", "-c", "echo hi"], ["rm", "-rf", "src"], ["sh", "-c", "true"], []])
def test_s3_commands_outside_allowlist_do_not_run(sandbox: Sandbox, argv) -> None:
    with pytest.raises(SandboxViolation) as error:
        sandbox.run(argv)

    assert error.value.code in {"COMMAND_NOT_ALLOWED", "EMPTY_COMMAND"}


def test_s3_blocked_command_leaves_no_side_effect(workspace: Path, sandbox: Sandbox) -> None:
    marker = workspace / "touched.txt"

    with pytest.raises(SandboxViolation):
        sandbox.run(["touch", str(marker)])

    assert not marker.exists(), "被拒绝的命令仍然产生了副作用"


def test_s3_test_target_must_live_under_tests(workspace: Path, sandbox: Sandbox) -> None:
    with pytest.raises(SandboxViolation) as escaped:
        sandbox.build_test_command("../../etc/passwd")
    with pytest.raises(SandboxViolation) as outside:
        sandbox.build_test_command("src/session.py")
    with pytest.raises(SandboxViolation) as wrong_suffix:
        sandbox.build_test_command("tests/fixtures.json")

    assert escaped.value.code in {"PATH_ESCAPE", "TEST_TARGET_INVALID"}
    assert outside.value.code == "TEST_TARGET_INVALID"
    assert wrong_suffix.value.code == "TEST_TARGET_INVALID"


def test_s3_run_test_through_harness_rejects_foreign_target(workspace: Path) -> None:
    harness = make_harness(workspace)

    payload = json.loads(harness.execute(ToolCall("call_test_001", "run_test", {"target": "src/session.py"})))

    assert payload["code"] == "TEST_TARGET_INVALID"
    assert harness.handler_calls("run_test") == 0


# --------------------------------------------------------------------------- #
# S4：超时与取消都真的杀掉进程组（含孙进程）
# --------------------------------------------------------------------------- #

GRANDCHILD = (
    "import pathlib, subprocess, sys, time; "
    "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
    "pathlib.Path('artifacts/child.pid').write_text(str(child.pid)); "
    "time.sleep(30)"
)


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover
        return True
    return True


def test_s4_timeout_kills_the_whole_process_group(workspace: Path, sandbox: Sandbox) -> None:
    (workspace / "artifacts").mkdir()

    result = sandbox.run([sys.executable, "-c", GRANDCHILD], timeout=0.6)

    assert result.timed_out is True
    assert result.killed_group is True
    assert result.ok is False
    child_pid_file = workspace / "artifacts" / "child.pid"
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())
    assert wait_until(lambda: not alive(child_pid), timeout=3.0), "孙进程成了孤儿"
    assert Sandbox.group_alive(result.pid) is False


def test_s4_cancel_all_kills_running_groups(workspace: Path, sandbox: Sandbox) -> None:
    (workspace / "artifacts").mkdir()
    result: dict[str, object] = {}

    def runner() -> None:
        result["value"] = sandbox.run([sys.executable, "-c", GRANDCHILD], timeout=10.0)

    thread = threading.Thread(target=runner)
    thread.start()
    child_pid_file = workspace / "artifacts" / "child.pid"
    assert wait_until(child_pid_file.exists), "子进程没来得及启动"

    killed = sandbox.cancel_all()
    thread.join(timeout=10)

    assert killed == 1
    assert thread.is_alive() is False
    child_pid = int(child_pid_file.read_text().strip())
    assert wait_until(lambda: not alive(child_pid), timeout=3.0), "取消后孙进程仍在运行"


def test_s4_environment_is_scrubbed(sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")

    env = sandbox.scrubbed_env()

    assert "OPENAI_API_KEY" not in env
    assert "PATH" in env
