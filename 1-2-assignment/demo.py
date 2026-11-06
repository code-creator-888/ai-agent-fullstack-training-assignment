"""作业二演示：转账工具从参数校验到审计脱敏的十一段治理轨迹。

全部调用只经 `ToolRuntime.invoke()`（与官方验收同一条入口），不直接调 handler。
在仓库根目录执行：

    uv run python 1-2-assignment/demo.py

> 轨迹 9（大额 90000）会真实等待约 2s：handler 里 sleep(3.0)，框架 timeout=2.0 掐断。
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

# 必须 import 模块而不是 from import：SIDE_EFFECTS / ACCOUNTS 是模块级可变状态，
# from import 会在计数自增后仍打印旧快照（历史 bug，见 1-2-assignment/AGENTS.md）。
import tool_governance_demo as m

TRANSFER = "transfer"
FROM = "ACC-A-123456"   # tenant_a，100000.0
TO = "ACC-A-654321"     # tenant_a，5000.0
MID = "ACC-A-888888"    # tenant_a，20000.0


def context(**overrides: Any) -> m.ExecutionContext:
    """带 transfer 权限与白名单的调用上下文。"""

    defaults: dict[str, Any] = {
        "permissions": frozenset({"order:read", "refund:create", "shell:run", "transfer:execute"}),
        "allowed_tools": frozenset({"get_order", "create_refund", "run_shell", "transfer"}),
    }
    return m.base_context(**{**defaults, **overrides})


async def call(runtime: m.ToolRuntime, tool_call_id: str, arguments: dict[str, Any], **overrides: Any) -> m.ToolResult:
    return await runtime.invoke(m.ToolCall(tool_call_id, TRANSFER, arguments), context(**overrides))


def show(result: m.ToolResult) -> None:
    print(
        json.dumps(
            {
                "tool_call_id": result.tool_call_id,
                "tool_name": result.tool_name,
                "ok": result.ok,
                "action": result.action,
                "code": result.code,
                "content": result.content,
            },
            ensure_ascii=False,
            default=str,
        )
    )


async def main() -> None:
    m.reset_side_effects()
    runtime, approvals, audit = m.build_runtime()
    base = context()
    small = {"from_account": FROM, "to_account": TO, "amount": 1_200.0}
    slow = {"from_account": FROM, "to_account": TO, "amount": 90_000.0}

    # 1. 读工具：邮箱与敏感键在结果边界脱敏
    show(await runtime.invoke(m.ToolCall("call_01", "get_order", {"order_id": "ord_1001"}), base))

    # 2. 高风险写缺审批：CONFIRM，handler 零调用
    show(await call(runtime, "call_02", small))

    # 3. 模型注入身份字段：extra="forbid" 当场拒绝
    show(await call(runtime, "call_03", {**small, "approved": True, "user_id": "u_admin"}))

    # 4. 教学区间 50000 < amount <= 80000：预检 EXCEED_LIMIT（审批已签发也越不过）
    over_limit = {"from_account": FROM, "to_account": TO, "amount": 60_000.0}
    approvals.approve("approval_limit", base, TRANSFER, over_limit)
    show(await call(runtime, "call_04", over_limit, approval_id="approval_limit"))

    # 5. 余额不足：预检 INSUFFICIENT_BALANCE，先于审批核销
    short = {"from_account": MID, "to_account": TO, "amount": 30_000.0}
    approvals.approve("approval_short", base, TRANSFER, short)
    show(await call(runtime, "call_05", short, approval_id="approval_short"))

    # 6. 审批摘要绑金额：签发 1200 却拿 9000 来用 → CONFIRM
    approvals.approve("approval_01", base, TRANSFER, small)
    show(await call(runtime, "call_06", {**small, "amount": 9_000.0}, approval_id="approval_01"))

    # 7. 参数与审批完全一致：受理成功，txn_id 取后 6 位，账号脱敏保留末 4 位
    show(await call(runtime, "call_tr_000007", small, approval_id="approval_01"))

    # 8. 同一审批重放：一次性已核销 → 再次 CONFIRM
    show(await call(runtime, "call_tr_000008", small, approval_id="approval_01"))

    # 9. 大额 > 80000：sleep(3.0) 被 timeout=2.0 掐断 → TIMEOUT_UNKNOWN（结果未知，非幂等不重试）
    approvals.approve("approval_02", base, TRANSFER, slow)
    before = {FROM: m.ACCOUNTS[("tenant_a", FROM)], TO: m.ACCOUNTS[("tenant_a", TO)]}
    show(await call(runtime, "call_09", slow, approval_id="approval_02"))

    # 10. 超时后对账：这笔前后余额完全一致，确认没有落账
    after = {FROM: m.ACCOUNTS[("tenant_a", FROM)], TO: m.ACCOUNTS[("tenant_a", TO)]}
    print(
        json.dumps(
            {"timeout_reconcile": {"before": before, "after": after, "unchanged": before == after}},
            ensure_ascii=False,
        )
    )

    # 11. plan 模式是执行层只读契约：写工具一律 PLAN_MODE_DENIED
    show(await call(runtime, "call_11", small, mode=m.PermissionMode.PLAN))

    # 审计轨迹：decision（含拒绝/待确认）与 execution（成功/失败）两阶段
    print("---- audit ----")
    for record in audit.records:
        print(json.dumps(asdict(record), ensure_ascii=False, default=str))

    # 尾声三口径对账：进入 handler 的次数 / 真正落账的次数 / 审计记录条数
    completed = sum(
        1
        for record in audit.records
        if record.tool_name == TRANSFER and record.phase == "execution" and record.code == "OK"
    )
    print(
        json.dumps(
            {
                "side_effects": m.SIDE_EFFECTS,
                "completed_transfers": completed,
                "audit_records": len(audit.records),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
