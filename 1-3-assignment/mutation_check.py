"""变异自检：逐条删掉护栏，确认测试会变红。

护栏的价值在于"删掉它会有测试红"——否则它只是看起来在拦。

做法：把本作业目录复制到临时目录，在**副本**上改源码，再跑对应测试文件，
仓库里的源码一行不动。在仓库根目录执行：

    uv run python 1-3-assignment/mutation_check.py

`M4` 会留下一个 30s 的孤儿孙进程，所以那一条本身要跑 ~42s（这正是它要证明的事）。
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

JOB = Path(__file__).resolve().parent
REPO = JOB.parent
WORK = Path("/tmp/mut-run")

MUTATIONS = [
    ("M1 去 Gate 重复动作拦截", "gate.py",
     "if repeats >= self.duplicate_limit:", "if repeats >= self.duplicate_limit and False:",
     "tests/test_gate.py"),
    ("M2 去审批门", "gate.py",
     "if spec.requires_approval:", "if spec.requires_approval and False:",
     "tests/test_gate.py"),
    ("M3 去 Sandbox 真实落点解析", "sandbox.py",
     "resolved = (self.root / candidate).resolve()", "resolved = self.root / candidate",
     "tests/test_sandbox.py"),
    ("M4 杀进程组改成只杀 leader", "sandbox.py",
     "os.killpg(pgid, sig)", "os.kill(pgid, sig)",
     "tests/test_sandbox.py"),
    ("M5 证据新鲜度恒为真", "checkpoint.py",
     "return (not evidence.invalidated) and evidence.source_digest == current_digest", "return True",
     "tests/test_completion.py"),
    ("M6 恢复判定忽略写前日志", "checkpoint.py",
     "pending = stored.pending_intent or (None if journal is None else journal.pending_intent)",
     "pending = stored.pending_intent",
     "tests/test_state_checkpoint.py"),
    ("M7 去完成契约", "harness.py",
     "if not report.ok:", "if False:",
     "tests/test_completion.py"),
]


def fresh_copy() -> None:
    if WORK.exists():
        shutil.rmtree(WORK)
    shutil.copytree(JOB, WORK, ignore=shutil.ignore_patterns("__pycache__", ".harness"))


def main() -> int:
    results = []
    for name, filename, old, new, test in MUTATIONS:
        fresh_copy()
        path = WORK / filename
        text = path.read_text(encoding="utf-8")
        if old not in text:
            print(f"!! 变异点找不到：{name} → {filename}: {old!r}")
            return 2
        path.write_text(text.replace(old, new, 1), encoding="utf-8")

        completed = subprocess.run(
            ["uv", "run", "python", "-m", "pytest", str(WORK / test), "-q"],
            cwd=REPO,
            capture_output=True,
            text=True,
            timeout=600,
        )
        lines = [line for line in completed.stdout.strip().splitlines() if line.strip()]
        tail = lines[-1] if lines else completed.stderr.strip()[-200:]
        failed = completed.returncode != 0
        verdict = "变红 ✓" if failed else "仍然全绿 ✗"
        results.append((name, test, verdict, tail))
        print(f"{name:<32} {test:<32} {verdict}  {tail}")

    fresh_copy()
    print("\n---- 汇总 ----")
    for name, test, verdict, tail in results:
        print(f"{verdict}  {name}  ({test})  {tail}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
