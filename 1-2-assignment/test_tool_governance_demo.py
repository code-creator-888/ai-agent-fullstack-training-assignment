"""加分套件：官方 5 项验收之外的 31 个治理场景。

与 `tests/test_tool_governance.py`（官方原件，跑通即可，不应改动）分工：
- 官方 5 项钉的是作业任务本身；
- 本套件把同一份骨架上的治理主张逐条钉住：参数边界、教学区间边界、余额边界、
  审批四绑定 + TTL + 一次性、超时烧审批、结果脱敏、审计不落参数值，
  以及加分项（并发写锁 + 锁内二次校验 + handler 进入次数计量）。

纪律（沿用仓库规范）：
- 所有工具调用只经 `ToolRuntime.invoke`，不直接调 `transfer_handler`；
- 每条断言前先问"这个行为符合契约吗"，不把 bug 钉成正确行为；
- 护栏代码改动后做变异自检（见 1-2-assignment/AGENTS.md 第 5 节的清单）。
"""

from __future__ import annotations

import asyncio
import functools
import sys
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import tool_governance_demo as demo  # noqa: E402  （sys.path 注入后再导入作业模块）

TRANSFER = "transfer"
FROM = "ACC-A-123456"      # tenant_a，100000.0
TO = "ACC-A-654321"        # tenant_a，5000.0
MID = "ACC-A-888888"       # tenant_a，20000.0
APPROVAL_ID = "approval_bonus"
SLEEP_SECONDS = 3.0        # transfer_handler 的慢调用


def async_test(test: Callable[..., Awaitable[None]]) -> Callable[..., None]:
    """不依赖 pytest-asyncio：与官方验收保持同一种执行方式（每例一个 event loop）。"""

    @functools.wraps(test)
    def run(*args: Any, **kwargs: Any) -> None:
        asyncio.run(test(*args, **kwargs))

    return run


def context(**overrides: Any) -> demo.ExecutionContext:
    defaults: dict[str, Any] = {
        "permissions": frozenset({"order:read", "refund:create", "shell:run", "transfer:execute"}),
        "allowed_tools": frozenset({"get_order", "create_refund", "run_shell", "transfer"}),
    }
    return demo.base_context(**{**defaults, **overrides})


async def transfer(
    runtime: demo.ToolRuntime,
    tool_call_id: str,
    arguments: Mapping[str, Any],
    **context_overrides: Any,
) -> demo.ToolResult:
    return await runtime.invoke(
        demo.ToolCall(tool_call_id, TRANSFER, arguments),
        context(**context_overrides),
    )


def approve(
    approvals: demo.ApprovalStore,
    arguments: Mapping[str, Any],
    *,
    approval_id: str = APPROVAL_ID,
    issued_to: demo.ExecutionContext | None = None,
    tool_name: str = TRANSFER,
    ttl_seconds: float = 300,
) -> None:
    approvals.approve(
        approval_id,
        issued_to or context(),
        tool_name,
        dict(arguments),
        ttl_seconds=ttl_seconds,
    )


def balance(account: str, tenant_id: str = "tenant_a") -> float:
    return demo.ACCOUNTS[(tenant_id, account)]


def executions() -> int:
    # 模块级可变状态必须经模块引用读取（from import 会把 int 变成快照）。
    return demo.SIDE_EFFECTS["transfer_executions"]


ARGS = {"from_account": FROM, "to_account": TO, "amount": 1_200.0}


@pytest.fixture(autouse=True)
def isolated_state() -> Iterator[None]:
    """ACCOUNTS 深拷贝还原、三口径计数归零、按 loop 缓存的写锁清空。"""

    snapshot = dict(demo.ACCOUNTS)
    demo.reset_side_effects()
    demo.TRANSFER_LOCKS.clear()
    yield
    demo.ACCOUNTS.clear()
    demo.ACCOUNTS.update(snapshot)
    demo.reset_side_effects()
    demo.TRANSFER_LOCKS.clear()


# ---------------------------------------------------------------------------
# 参数契约（1-5）：Pydantic 层拦截，handler 零调用
# ---------------------------------------------------------------------------


@async_test
async def test_01_injected_identity_fields_are_rejected() -> None:
    """extra="forbid"：模型塞 approved / user_id 直接 INVALID_ARGUMENT。"""

    runtime, _approvals, audit = demo.build_runtime()
    result = await transfer(
        runtime, "call_01", {**ARGS, "approved": True, "user_id": "u_admin"}
    )

    assert result.ok is False
    assert result.action is demo.DecisionAction.DENY
    assert result.code == "INVALID_ARGUMENT"
    assert executions() == 0
    assert balance(FROM) == 100_000.0
    # content 是结构化字段错误（path + message），不是一句字符串
    assert {"path": "approved", "message": "Extra inputs are not permitted"} in result.content
    assert audit.records[-1].phase == "decision"


@async_test
async def test_02_malformed_account_is_rejected() -> None:
    """账号正则：ACC-123456 少了租户字母段，参数层就挡掉。"""

    runtime, _approvals, _audit = demo.build_runtime()
    result = await transfer(runtime, "call_02", {**ARGS, "from_account": "ACC-123456"})

    assert result.code == "INVALID_ARGUMENT"
    assert executions() == 0


@async_test
async def test_03_zero_amount_is_rejected() -> None:
    """amount 必须 > 0：0 是非法参数，不是"转 0 元"的成功。"""

    runtime, _approvals, _audit = demo.build_runtime()
    result = await transfer(runtime, "call_03", {**ARGS, "amount": 0.0})

    assert result.code == "INVALID_ARGUMENT"
    assert executions() == 0


@async_test
async def test_04_amount_over_schema_limit_is_invalid_not_exceed_limit() -> None:
    """le=100_000 属参数契约：100000.1 是 INVALID_ARGUMENT，不是业务码 EXCEED_LIMIT。"""

    runtime, _approvals, _audit = demo.build_runtime()
    result = await transfer(runtime, "call_04", {**ARGS, "amount": 100_000.1})

    assert result.code == "INVALID_ARGUMENT"
    assert executions() == 0


@async_test
async def test_05_unknown_tool_is_reported_not_crashed() -> None:
    """工具不存在时给出 TOOL_NOT_FOUND，并留下 decision 阶段审计。"""

    runtime, _approvals, audit = demo.build_runtime()
    result = await runtime.invoke(demo.ToolCall("call_05", "transfer_v2", ARGS), context())

    assert result.ok is False
    assert result.code == "TOOL_NOT_FOUND"
    assert audit.records[-1].phase == "decision"
    assert audit.records[-1].code == "TOOL_NOT_FOUND"


# ---------------------------------------------------------------------------
# 业务预检（6-11）：教学区间、余额、账户存在性
# ---------------------------------------------------------------------------


@async_test
async def test_06_teaching_interval_is_blocked_by_precheck() -> None:
    """50000 < amount <= 80000 的 EXCEED_LIMIT 来自预检，handler 一次都没进。"""

    runtime, approvals, audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": TO, "amount": 60_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_06", arguments, approval_id=APPROVAL_ID)

    assert result.action is demo.DecisionAction.DENY
    assert result.code == "EXCEED_LIMIT"
    assert executions() == 0
    assert (balance(FROM), balance(TO)) == (100_000.0, 5_000.0)
    assert (audit.records[-1].phase, audit.records[-1].code) == ("decision", "EXCEED_LIMIT")


@async_test
async def test_07_interval_left_boundary_passes() -> None:
    """区间是开区间：amount == 50000 不拦截，正常受理。"""

    runtime, approvals, _audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": TO, "amount": 50_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_07", arguments, approval_id=APPROVAL_ID)

    assert result.ok is True
    assert executions() == 1
    assert (balance(FROM), balance(TO)) == (50_000.0, 55_000.0)


@async_test
async def test_08_interval_right_boundary_is_blocked() -> None:
    """区间右界是闭的：amount == 80000 仍被 EXCEED_LIMIT 拦住，只有 > 80000 才走慢调用。"""

    runtime, approvals, _audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": TO, "amount": 80_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_08", arguments, approval_id=APPROVAL_ID)

    assert result.ok is False
    assert result.code == "EXCEED_LIMIT"
    assert executions() == 0
    assert (balance(FROM), balance(TO)) == (100_000.0, 5_000.0)


@async_test
async def test_09_insufficient_balance_is_rejected_before_approval_consume() -> None:
    """余额不足在预检拦截，handler 零调用。"""

    runtime, approvals, audit = demo.build_runtime()
    arguments = {"from_account": MID, "to_account": TO, "amount": 30_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_09", arguments, approval_id=APPROVAL_ID)

    assert result.code == "INSUFFICIENT_BALANCE"
    assert executions() == 0
    assert balance(MID) == 20_000.0
    assert (audit.records[-1].phase, audit.records[-1].code) == ("decision", "INSUFFICIENT_BALANCE")


@async_test
async def test_10_missing_from_account_is_rejected_without_crashing() -> None:
    """转出账户不存在时按余额 0.0 判定，不拿 None 去比较 float（否则 invoke 直接崩）。"""

    runtime, approvals, _audit = demo.build_runtime()
    arguments = {"from_account": "ACC-A-999999", "to_account": TO, "amount": 1_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_10", arguments, approval_id=APPROVAL_ID)

    assert result.ok is False
    assert result.code == "INSUFFICIENT_BALANCE"
    assert executions() == 0


@async_test
async def test_11_missing_to_account_fails_after_handler_entry() -> None:
    """转入账户不存在在 handler 内拒绝：进入 1 次、双侧余额都不变（无单边账）。"""

    runtime, approvals, audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": "ACC-A-777777", "amount": 1_000.0}
    approve(approvals, arguments)

    result = await transfer(runtime, "call_11", arguments, approval_id=APPROVAL_ID)

    assert result.ok is False
    assert result.action is demo.DecisionAction.DENY
    assert result.code == "ACCOUNT_NOT_FOUND"
    assert executions() == 1
    assert (balance(FROM), balance(TO)) == (100_000.0, 5_000.0)
    assert (audit.records[-1].phase, audit.records[-1].code) == ("execution", "ACCOUNT_NOT_FOUND")


# ---------------------------------------------------------------------------
# 权限状态机（12-16）：审批也越不过硬边界
# ---------------------------------------------------------------------------


@async_test
async def test_12_rbac_denial_does_not_burn_the_approval() -> None:
    """缺 RBAC 时即使带审批也拒绝；该拒绝不消耗审批，补齐权限后同一审批可用。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    denied = await transfer(
        runtime,
        "call_12a",
        ARGS,
        permissions=frozenset({"order:read", "refund:create", "shell:run"}),
        approval_id=APPROVAL_ID,
    )
    assert denied.action is demo.DecisionAction.DENY
    assert denied.code == "PERMISSION_DENIED"
    assert executions() == 0

    allowed = await transfer(runtime, "call_12b", ARGS, approval_id=APPROVAL_ID)
    assert allowed.ok is True
    assert executions() == 1


@async_test
async def test_13_whitelist_denial_blocks_execution() -> None:
    """执行期重新检查白名单：不在 allowed_tools 里就是 TOOL_NOT_ALLOWED。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    result = await transfer(
        runtime,
        "call_13",
        ARGS,
        allowed_tools=frozenset({"get_order", "create_refund", "run_shell"}),
        approval_id=APPROVAL_ID,
    )

    assert result.code == "TOOL_NOT_ALLOWED"
    assert executions() == 0


@async_test
async def test_14_plan_mode_blocks_write_tool() -> None:
    """plan 是执行层只读契约：写工具一律 PLAN_MODE_DENIED。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    result = await transfer(
        runtime, "call_14", ARGS, mode=demo.PermissionMode.PLAN, approval_id=APPROVAL_ID
    )

    assert result.code == "PLAN_MODE_DENIED"
    assert executions() == 0


@async_test
async def test_15_dont_ask_mode_denies_instead_of_confirming() -> None:
    """dontAsk 无法弹确认：缺审批从 CONFIRM 降级为 DENY，而不是"悄悄放行"。"""

    runtime, _approvals, _audit = demo.build_runtime()
    result = await transfer(runtime, "call_15", ARGS, mode=demo.PermissionMode.DONT_ASK)

    assert result.action is demo.DecisionAction.DENY
    assert result.code == "APPROVAL_REQUIRED"
    assert executions() == 0


@async_test
async def test_16_bypass_cannot_skip_whitelist() -> None:
    """bypassPermissions 只跳过普通确认，跳过不了白名单/RBAC 等硬边界。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    result = await transfer(
        runtime,
        "call_16",
        ARGS,
        mode=demo.PermissionMode.BYPASS_PERMISSIONS,
        allowed_tools=frozenset({"get_order"}),
        approval_id=APPROVAL_ID,
    )

    assert result.code == "TOOL_NOT_ALLOWED"
    assert executions() == 0


# ---------------------------------------------------------------------------
# 一次性审批（17-24）：参数/身份/租户/工具/TTL 绑定与核销时机
# ---------------------------------------------------------------------------


@async_test
async def test_17_missing_approval_returns_confirm() -> None:
    """高风险写缺审批 → CONFIRM（不是 DENY）：要的是用户确认，不是硬拒绝。"""

    runtime, _approvals, audit = demo.build_runtime()
    result = await transfer(runtime, "call_17", ARGS)

    assert result.ok is False
    assert result.action is demo.DecisionAction.CONFIRM
    assert result.code == "APPROVAL_REQUIRED"
    assert executions() == 0
    assert (audit.records[-1].phase, audit.records[-1].code) == ("decision", "APPROVAL_REQUIRED")


@async_test
async def test_18_tampered_amount_does_not_consume_approval() -> None:
    """摘要绑定金额：改金额匹配不上，且失败匹配不消耗审批，原参数随后仍可执行。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    tampered = await transfer(runtime, "call_18a", {**ARGS, "amount": 9_000.0}, approval_id=APPROVAL_ID)
    assert tampered.action is demo.DecisionAction.CONFIRM
    assert executions() == 0

    executed = await transfer(runtime, "call_18b", ARGS, approval_id=APPROVAL_ID)
    assert executed.ok is True
    assert executions() == 1


@async_test
async def test_19_approval_is_bound_to_user() -> None:
    """审批签发给人 u_100：u_999 拿同一个 approval_id 无效。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    stolen = await transfer(runtime, "call_19a", ARGS, user_id="u_999", approval_id=APPROVAL_ID)
    assert stolen.action is demo.DecisionAction.CONFIRM
    assert executions() == 0

    owner = await transfer(runtime, "call_19b", ARGS, approval_id=APPROVAL_ID)
    assert owner.ok is True


@async_test
async def test_20_approval_is_bound_to_tenant() -> None:
    """审批签发在 tenant_a：tenant_b 里同一份参数用同一 approval_id 无效。"""

    # 给 tenant_b 补同号账户，把拦截点逼到"租户绑定"而不是"账户不存在"。
    demo.ACCOUNTS[("tenant_b", FROM)] = 100_000.0
    demo.ACCOUNTS[("tenant_b", TO)] = 5_000.0

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS, issued_to=context())

    crossed = await transfer(runtime, "call_20", ARGS, tenant_id="tenant_b", approval_id=APPROVAL_ID)

    assert crossed.action is demo.DecisionAction.CONFIRM
    assert crossed.code == "APPROVAL_REQUIRED"
    assert executions() == 0
    assert demo.ACCOUNTS[("tenant_b", FROM)] == 100_000.0


@async_test
async def test_21_approval_is_bound_to_tool_name() -> None:
    """签给 create_refund 的审批不能拿来转账（tool_name 进摘要，两处都会不匹配）。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS, tool_name="create_refund")

    result = await transfer(runtime, "call_21", ARGS, approval_id=APPROVAL_ID)

    assert result.action is demo.DecisionAction.CONFIRM
    assert executions() == 0


@async_test
async def test_22_expired_approval_is_rejected() -> None:
    """TTL 过期：签发即过期（ttl=0）后再用只能是 CONFIRM。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS, ttl_seconds=0)
    time.sleep(0.01)

    result = await transfer(runtime, "call_22", ARGS, approval_id=APPROVAL_ID)

    assert result.action is demo.DecisionAction.CONFIRM
    assert executions() == 0


@async_test
async def test_23_approval_is_single_use() -> None:
    """一次性：成功执行即核销，原参数重放同 approval_id 只能再拿 CONFIRM。"""

    runtime, approvals, _audit = demo.build_runtime()
    approve(approvals, ARGS)

    first = await transfer(runtime, "call_23a", ARGS, approval_id=APPROVAL_ID)
    assert first.ok is True
    balance_after_first = (balance(FROM), balance(TO))

    replay = await transfer(runtime, "call_23b", ARGS, approval_id=APPROVAL_ID)

    assert replay.action is demo.DecisionAction.CONFIRM
    assert executions() == 1
    assert (balance(FROM), balance(TO)) == balance_after_first


@async_test
async def test_24_precheck_failure_keeps_approval_usable() -> None:
    """预检在审批核销之前：余额不足不烧审批，充值后同一审批可直接执行。"""

    runtime, approvals, _audit = demo.build_runtime()
    arguments = {"from_account": MID, "to_account": TO, "amount": 30_000.0}
    approve(approvals, arguments)

    rejected = await transfer(runtime, "call_24a", arguments, approval_id=APPROVAL_ID)
    assert rejected.code == "INSUFFICIENT_BALANCE"
    assert executions() == 0

    demo.ACCOUNTS[("tenant_a", MID)] = 40_000.0  # 人工充值后重试同一笔审批
    executed = await transfer(runtime, "call_24b", arguments, approval_id=APPROVAL_ID)

    assert executed.ok is True
    assert executions() == 1
    assert balance(MID) == 10_000.0


# ---------------------------------------------------------------------------
# 成功路径、脱敏与审计（25-28）
# ---------------------------------------------------------------------------


@async_test
async def test_25_success_returns_contract_fields_and_two_audit_records() -> None:
    """受理结果字段齐全：txn_id 取后 6 位、status=accepted、账号已脱敏。"""

    runtime, approvals, audit = demo.build_runtime()
    approve(approvals, ARGS)

    result = await transfer(runtime, "call_tr_000025", ARGS, approval_id=APPROVAL_ID)

    assert result.ok is True
    assert result.action is demo.DecisionAction.ALLOW
    assert result.code == "OK"
    assert result.content == {
        "txn_id": "000025",
        "from": "ACC-A-****3456",
        "to": "ACC-A-****4321",
        "amount": 1_200.0,
        "status": "accepted",
    }
    assert (balance(FROM), balance(TO)) == (98_800.0, 6_200.0)
    assert [(record.phase, record.code) for record in audit.records] == [
        ("decision", "APPROVED"),
        ("execution", "OK"),
    ]
    assert audit.records[-1].latency_ms is not None


@async_test
async def test_26_audit_records_argument_keys_only() -> None:
    """审计只留参数键名：账号、金额等值不进审计记录。"""

    runtime, approvals, audit = demo.build_runtime()
    approve(approvals, ARGS)

    await transfer(runtime, "call_26", ARGS, approval_id=APPROVAL_ID)

    record = audit.records[-1]
    assert record.argument_keys == ("amount", "from_account", "to_account")
    # 审计记录里不应出现账户号原文（123456 是 FROM 的后 6 位）
    assert "123456" not in repr(record)


@async_test
async def test_27_read_tool_result_is_masked() -> None:
    """既有的读工具同样走脱敏：邮箱 → ***@***，敏感键 → ***。"""

    runtime, _approvals, _audit = demo.build_runtime()
    result = await runtime.invoke(demo.ToolCall("call_27", "get_order", {"order_id": "ord_1001"}), context())

    assert result.ok is True
    assert result.content["customer_email"] == "***@***"
    assert result.content["access_token"] == "***"
    assert result.content["status"] == "paid"


@async_test
async def test_28_redact_masks_accounts_and_keeps_last_four() -> None:
    """脱敏函数边界：三种形态都覆盖（字符串/列表/嵌套），末 4 位保留。"""

    masked = demo._redact(
        {
            "text": "ACC-B-111111 转 ACC-A-123456",
            "accounts": ["ACC-A-654321", "ACC-A-888888"],
            "email": "alice@example.com",
        }
    )

    assert masked["text"] == "ACC-B-****1111 转 ACC-A-****3456"
    assert masked["accounts"] == ["ACC-A-****4321", "ACC-A-****8888"]
    assert masked["email"] == "***@***"


# ---------------------------------------------------------------------------
# 超时语义（29-30）
# ---------------------------------------------------------------------------


@async_test
async def test_29_timeout_is_unknown_and_leaves_balances_untouched() -> None:
    """amount > 80000 → sleep(3.0) 被 timeout_seconds=2.0 掐断：非幂等写报 TIMEOUT_UNKNOWN。"""

    runtime, approvals, audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": TO, "amount": 90_000.0}
    approve(approvals, arguments)

    started = time.perf_counter()
    result = await transfer(runtime, "call_29", arguments, approval_id=APPROVAL_ID)
    elapsed = time.perf_counter() - started

    assert result.ok is False
    assert result.code == "TIMEOUT_UNKNOWN"
    assert result.retryable is False
    assert elapsed < SLEEP_SECONDS
    assert elapsed >= 1.5  # 确实等到了框架超时，而不是被预检提前拒绝
    assert (balance(FROM), balance(TO)) == (100_000.0, 5_000.0)
    assert executions() == 1  # 超时也是一次真实进入，不能被漏计
    assert (audit.records[-1].phase, audit.records[-1].code) == ("execution", "TIMEOUT_UNKNOWN")


@async_test
async def test_30_timeout_burns_the_approval() -> None:
    """审批在执行前核销：超时后原参数重放同 approval_id 只能是 CONFIRM。"""

    runtime, approvals, _audit = demo.build_runtime()
    arguments = {"from_account": FROM, "to_account": TO, "amount": 90_000.0}
    approve(approvals, arguments)

    first = await transfer(runtime, "call_30a", arguments, approval_id=APPROVAL_ID)
    assert first.code == "TIMEOUT_UNKNOWN"

    replay = await transfer(runtime, "call_30b", arguments, approval_id=APPROVAL_ID)

    assert replay.action is demo.DecisionAction.CONFIRM
    assert replay.code == "APPROVAL_REQUIRED"
    assert executions() == 1


# ---------------------------------------------------------------------------
# 加分项：并发双花防护（31）
# ---------------------------------------------------------------------------


def runtime_with_suspension(approvals: demo.ApprovalStore, audit: demo.AuditSink) -> demo.ToolRuntime:
    """复用 shipped handler，只在扣款前注入一个挂起点（真实 I/O 的等价形态）。

    不复制转账逻辑：挂起点外包在 `transfer_handler` 之外，锁与二次校验仍是 shipped 实现。
    """

    tools: list[demo.ToolDefinition] = []
    for tool in demo.build_tools():
        if tool.name == TRANSFER:
            shipped = tool.handler

            async def suspended(
                tool_call_id: str,
                arguments: Any,
                ctx: demo.ExecutionContext,
                _shipped: demo.Handler = shipped,
            ) -> Mapping[str, Any]:
                await asyncio.sleep(0.05)  # 扣款前的挂起点：两笔调用都能先通过锁外预检
                return await _shipped(tool_call_id, arguments, ctx)

            tool = replace(tool, handler=suspended)
        tools.append(tool)
    return demo.ToolRuntime(tools, demo.PermissionEngine(demo.DEFAULT_RULES, approvals), audit)


@async_test
async def test_31_concurrent_transfers_cannot_double_spend() -> None:
    """并发双花：余额 5000 的两笔 3000 —— 只准一笔成功，余额停在 2000 而非 -1000。

    变异自检（删护栏必红）：
    - 删 `_transfer_lock` → 两笔都成功，余额 -1000，本用例红；
    - 删锁内二次校验 → 两笔都成功，余额 -1000，本用例红；
    - 把 gather 改成顺序 await → 第二笔在锁外预检就被拦，executions == 1，本用例红。
    """

    approvals = demo.ApprovalStore()
    audit = demo.AuditSink()
    runtime = runtime_with_suspension(approvals, audit)
    arguments = {"from_account": TO, "to_account": MID, "amount": 3_000.0}
    approve(approvals, arguments, approval_id="approval_c1")
    approve(approvals, arguments, approval_id="approval_c2")

    results = await asyncio.gather(
        transfer(runtime, "call_31a", arguments, approval_id="approval_c1"),
        transfer(runtime, "call_31b", arguments, approval_id="approval_c2"),
    )

    assert sorted(result.code for result in results) == ["INSUFFICIENT_BALANCE", "OK"]
    assert executions() == 2  # 两笔都真实进入 handler：第二笔是锁内二检拦的，不是预检
    assert balance(TO) == 2_000.0
    assert balance(MID) == 23_000.0
    # 两笔都进入执行阶段：一笔 OK、一笔被锁内二检拒绝（decision 阶段只有两笔 APPROVED）
    assert [record.phase for record in audit.records].count("execution") == 2
    assert sorted(record.code for record in audit.records if record.phase == "execution") == [
        "INSUFFICIENT_BALANCE",
        "OK",
    ]
