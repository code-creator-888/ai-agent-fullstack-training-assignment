"""执行边界：路径、敏感目录、命令白名单、超时、环境变量、输出截断。

作业要求（必须交付 · sandbox.py）：*越界路径、危险命令、超时进程均被真实拦截*。

三条容易被写成"看起来在拦"的假护栏，这里逐条做实：

1. **路径**：绝不只看字符串前缀。`artifacts/../../.env` 这种带 `..` 的路径、
   以及工作区里指向 `/etc` 的软链接，都要先 `realpath` 解析真实落点再判归属（S1/S2）。
2. **命令**：不是"过滤危险字符"，而是**只允许清单内的可执行文件**，
   并且 `bash` / `sh` 这类解释器本身不在清单里（S3）。
3. **超时**：`Popen(..., start_new_session=True)` 建立独立进程组，超时后
   `os.killpg(SIGKILL)` 杀整组，再确认进程组真的消失（S4）。
   只 `communicate(timeout=...)` 然后不管子进程，会留下孤儿进程——那不算拦截。
"""

from __future__ import annotations

import hashlib
import os
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence


class SandboxViolation(RuntimeError):
    """越界行为。`code` 是给审计与测试用的稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(slots=True)
class SandboxConfig:
    """沙箱策略。默认值按"给一个 Python 仓库做代码理解与测试修复"设定。"""

    root: Path
    writable_prefixes: tuple[str, ...] = ("src/", "tests/", "artifacts/")
    sensitive_names: frozenset[str] = frozenset({".git", ".env", ".ssh", ".aws", "node_modules"})
    allowed_executables: frozenset[str] = frozenset({"python", "python3", "pytest"})
    timeout_seconds: float = 5.0
    max_output_bytes: int = 8_000
    env_allowlist: tuple[str, ...] = ("PATH", "HOME", "LANG", "LC_ALL", "TERM")
    tracked_globs: tuple[str, ...] = ("src/**/*.py", "tests/**/*.py")

    def root_path(self) -> Path:
        return Path(self.root).resolve()


@dataclass(slots=True)
class CommandResult:
    argv: list[str]
    returncode: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    killed_group: bool = False
    truncated: bool = False
    pid: int = 0

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out


class Sandbox:
    """所有真实副作用都从这里出去。Gate 只做"该不该"，这里做"能不能"。"""

    def __init__(self, config: SandboxConfig) -> None:
        self.config = config
        self.root = config.root_path()
        self._active: dict[int, subprocess.Popen[bytes]] = {}

    # ---------- 路径 ----------

    def resolve(self, relative: str, *, mode: str = "read") -> Path:
        """把模型给的相对路径解析成真实落点，并判定是否越界。

        mode: `read` 只要求落在工作区内且不碰敏感目录；
              `write` 还要求落在可写前缀内。
        """

        if not relative or relative.strip() == "":
            raise SandboxViolation("EMPTY_PATH", "路径不能为空")
        candidate = Path(relative)
        if candidate.is_absolute():
            raise SandboxViolation("ABSOLUTE_PATH", f"只接受工作区内的相对路径：{relative}")

        # 关键：先 realpath 再判断，软链接与 `..` 都在这一步暴露真实落点
        resolved = (self.root / candidate).resolve()
        if not self._inside(resolved, self.root):
            raise SandboxViolation(
                "PATH_ESCAPE",
                f"路径逃逸工作区：{relative} -> {resolved}（工作区 {self.root}）",
            )

        relative_parts = resolved.relative_to(self.root).parts
        for part in relative_parts:
            if part in self.config.sensitive_names:
                raise SandboxViolation("SENSITIVE_PATH", f"敏感目录不可访问：{part}")
        if resolved.name in {".env"} or resolved.name.endswith(".pem"):
            raise SandboxViolation("SENSITIVE_PATH", f"敏感文件不可访问：{resolved.name}")

        if mode == "write":
            relative_posix = resolved.relative_to(self.root).as_posix()
            if not any(
                relative_posix == prefix.rstrip("/") or relative_posix.startswith(prefix)
                for prefix in self.config.writable_prefixes
            ):
                raise SandboxViolation(
                    "WRITE_OUTSIDE_ALLOWED",
                    f"只允许写 {'/'.join(self.config.writable_prefixes)}：{relative_posix}",
                )
        return resolved

    @staticmethod
    def _inside(path: Path, root: Path) -> bool:
        try:
            return path == root or root in path.parents
        except OSError:  # pragma: no cover - 极端文件系统错误
            return False

    # ---------- 命令 ----------

    def check_command(self, argv: Sequence[str]) -> list[str]:
        """命令白名单：只看可执行文件是否在清单内，解释器与下载器一律不在。"""

        if not argv:
            raise SandboxViolation("EMPTY_COMMAND", "命令不能为空")
        normalized = [str(item) for item in argv]
        executable = Path(normalized[0]).name
        if executable not in self.config.allowed_executables:
            raise SandboxViolation(
                "COMMAND_NOT_ALLOWED",
                f"命令不在白名单：{executable}（允许 {sorted(self.config.allowed_executables)}）",
            )
        return normalized

    def build_test_command(self, target: str) -> list[str]:
        """`run_test` 的命令由可信代码拼装，模型只能给一个工作区内的测试路径。"""

        resolved = self.resolve(target, mode="read")
        if resolved.suffix != ".py":
            raise SandboxViolation("TEST_TARGET_INVALID", f"测试目标必须是 .py 文件：{target}")
        if resolved.relative_to(self.root).parts[0] != "tests":
            raise SandboxViolation("TEST_TARGET_INVALID", f"只允许跑 tests/ 下的用例：{target}")
        relative = resolved.relative_to(self.root).as_posix()
        return [sys.executable, "-m", "pytest", relative, "-q"]

    # ---------- 执行 ----------

    def scrubbed_env(self) -> dict[str, str]:
        """环境变量白名单：不把宿主的密钥、代理、凭据透给子进程。"""

        return {key: os.environ[key] for key in self.config.env_allowlist if key in os.environ}

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> CommandResult:
        normalized = self.check_command(argv)
        budget = self.config.timeout_seconds if timeout is None else timeout
        started = time.perf_counter()

        process = subprocess.Popen(  # noqa: S603 - 命令已过白名单
            normalized,
            cwd=self.root,
            env=self.scrubbed_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,  # 独立进程组：超时才能整组杀
        )
        self._active[process.pid] = process
        timed_out = False
        killed = False
        try:
            stdout, stderr = process.communicate(timeout=budget)
        except subprocess.TimeoutExpired:
            timed_out = True
            killed = self.kill_group(process.pid)
            stdout, stderr = process.communicate()
        finally:
            self._active.pop(process.pid, None)

        text_out, truncated_out = self._truncate(stdout)
        text_err, truncated_err = self._truncate(stderr)
        return CommandResult(
            argv=normalized,
            returncode=process.returncode,
            stdout=text_out,
            stderr=text_err,
            duration_ms=int((time.perf_counter() - started) * 1000),
            timed_out=timed_out,
            killed_group=killed,
            truncated=truncated_out or truncated_err,
            pid=process.pid,
        )

    def kill_group(self, pgid: int) -> bool:
        """杀整个进程组，并确认它真的消失了。返回"组里已没有活进程"。"""

        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not self.group_alive(pgid):
                return True
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return True
            except PermissionError:  # pragma: no cover - 空组/pid 被复用时 macOS 返回 EPERM
                return not self.group_alive(pgid)
            deadline = time.time() + 1.0
            while time.time() < deadline:
                if not self.group_alive(pgid):
                    return True
                time.sleep(0.02)
        return not self.group_alive(pgid)

    @staticmethod
    def group_alive(pgid: int) -> bool:
        """进程组里是否还有**在跑**的成员。

        不能只用 `killpg(pgid, 0)`：僵尸进程也响应信号 0，而僵尸是"已经结束、只是还没被回收"。
        直接拿它判定，会把"杀干净了"误报成"还在跑"（S4 曾因此误判）。
        """

        try:
            completed = subprocess.run(  # noqa: S603 - 固定参数，不接外部输入
                ["ps", "-A", "-o", "pgid=,stat="],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):  # pragma: no cover - ps 不可用时退回朴素的探测
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return False
            except PermissionError:
                return True
            return True
        for line in completed.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == str(pgid) and not parts[1].startswith("Z"):
                return True
        return False

    def cancel_all(self) -> int:
        """用户取消：把所有在跑的进程组一起杀掉（S4 的"用户取消"分支）。"""

        killed = 0
        for pid in list(self._active):
            if self.kill_group(pid):
                killed += 1
        return killed

    def _truncate(self, payload: bytes | None) -> tuple[str, bool]:
        if not payload:
            return "", False
        limit = self.config.max_output_bytes
        truncated = len(payload) > limit
        chunk = payload[:limit]
        text = chunk.decode("utf-8", errors="replace")
        if truncated:
            text += f"\n...[已截断，原始 {len(payload)} 字节]"
        return text, truncated

    # ---------- 工作区指纹 ----------

    def fingerprint(self, *, extra_globs: Iterable[str] = ()) -> str:
        """工作区源码指纹：证据新鲜度（H2）与恢复核对（C4）都基于它。"""

        globs = tuple(self.config.tracked_globs) + tuple(extra_globs)
        digest = hashlib.sha256()
        for pattern in globs:
            for path in sorted(self.root.glob(pattern)):
                if not path.is_file():
                    continue
                relative = path.relative_to(self.root).as_posix()
                digest.update(relative.encode("utf-8"))
                digest.update(b"\0")
                digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()


def format_command(argv: Sequence[str]) -> str:
    """审计与错误消息里展示命令用：可复制、不丢引号。"""

    return shlex.join([str(item) for item in argv])
