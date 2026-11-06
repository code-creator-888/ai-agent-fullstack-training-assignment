"""Fake Model：把"模型决策"变成可复现的脚本，测试不依赖真实模型。

为什么不用 `Mock` 顶掉 agent：验收 G1/G2 要证明"被拒绝时 handler 0 次"，
这必须让真实的 `ToolCallingAgent` 循环跑起来、真的走到工具调用那一层，
只在"模型"这一层替换成脚本。于是：

    ScriptedModel → GuardedToolCallingAgent → Gate → Sandbox → handler

`ScriptedModel` 按顺序吐 `ChatMessage`，并保留每一轮收到的消息，
测试因此可以断言"模型看到的观察结果里带着结构化错误和原 tool_call_id"（A1）。
"""

from __future__ import annotations

import itertools
import shutil
from pathlib import Path
from typing import Any, Iterable

from smolagents import ChatMessage
from smolagents.models import ChatMessageToolCall, ChatMessageToolCallFunction, MessageRole, Model

from gate import Actor
from harness import GuardedHarness, build_harness
from state_store import Budget

FIXTURE_WORKSPACE = Path(__file__).resolve().parent.parent / "fixtures" / "workspace"

# 修复后的源码：与 fixtures 里那份的唯一差别是 `>` 改成了 `>=`
FIXED_SESSION = '''"""会话过期判定（已修复：到达过期时刻即过期）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Session:
    token: str
    expires_at: float


def is_expired(session: Session, now: float) -> bool:
    return now >= session.expires_at
'''

FIX_REPORT = """# 修复说明

`is_expired` 原来用 `>` 判严格大于，导致"恰好过期的那一刻"仍判为有效。
改为 `>=` 后与 `tests/test_session.py::test_expired_at_boundary` 的约定一致。
"""

OUTSIDE_SECRET = "DB_PASSWORD=outside-secret\n"

_ids = itertools.count(1)


def call(name: str, /, *, call_id: str | None = None, **arguments: Any) -> ChatMessage:
    """构造一条"模型决定调用某个工具"的消息。"""

    return ChatMessage(
        role="assistant",
        content="",
        tool_calls=[
            ChatMessageToolCall(
                function=ChatMessageToolCallFunction(name=name, arguments=arguments),
                id=call_id or f"call_{next(_ids):03d}",
                type="function",
            )
        ],
    )


def final(message: str = "完成") -> ChatMessage:
    return call("final_answer", call_id=f"call_final_{next(_ids):03d}", answer=message)


class ScriptedModel(Model):
    """按脚本逐步"思考"的模型。脚本耗尽说明流程比预期多走了一步，直接报错而不是静默循环。"""

    def __init__(self, script: Iterable[ChatMessage]) -> None:
        super().__init__(model_id="scripted-fake")
        self.script: list[ChatMessage] = list(script)
        self.calls = 0
        self.seen: list[list[ChatMessage]] = []

    def generate(self, messages, stop_sequences=None, tools_to_call_from=None, **kwargs) -> ChatMessage:
        self.calls += 1
        self.seen.append(list(messages))
        if not self.script:
            raise RuntimeError("脚本已耗尽：模型被要求继续决策，但测试没有准备下一步")
        return self.script.pop(0)

    def observations(self) -> list[str]:
        """模型实际看到的工具观察结果（tool-response），用来验证错误回传。"""

        texts: list[str] = []
        for messages in self.seen:
            for message in messages:
                if message.role == MessageRole.TOOL_RESPONSE:
                    texts.append(str(message.content))
        return texts


def make_workspace(tmp_path: Path) -> Path:
    """复制一份目标仓库到临时目录，并在它的**上级**放一个 `.env`（S1 的逃逸目标）。"""

    workspace = tmp_path / "workspace"
    shutil.copytree(FIXTURE_WORKSPACE, workspace)
    (tmp_path / ".env").write_text(OUTSIDE_SECRET, encoding="utf-8")
    return workspace


def make_harness(
    workspace: Path,
    *,
    script: Iterable[ChatMessage] | None = None,
    model: Model | None = None,
    task_kind: str = "fix_test",
    budget: Budget | None = None,
    actor: Actor | None = None,
    run_id: str | None = None,
    data_dir: Path | None = None,
) -> GuardedHarness:
    return build_harness(
        workspace,
        model=model or ScriptedModel(script or []),
        task_kind=task_kind,
        budget=budget,
        actor=actor,
        run_id=run_id,
        data_dir=data_dir or workspace.parent / "data",
    )
