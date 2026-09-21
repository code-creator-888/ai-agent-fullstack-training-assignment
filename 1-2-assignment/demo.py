"""演示入口：转账工具治理轨迹（设计文档 §6 十一条轨迹 + 副作用统计）。

执行顺序约束：call_000003（大额超时）必须在 call_000005（成功转账）之前——
call_000005 成功后 ACC-A-100001 余额为 15000，45000 无法通过余额预检，到不了慢调用分支。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

from tool_governance_demo import PermissionMode, ToolCall, ToolResult, TransferArgs, base_context, build_runtime
import tool_governance_demo as demo_module   # 可变状态必须经模块引用读取（from-import 的 int 是快照）

BASE_CTX = base_context()


def output(result: ToolResult) -> None:
    # 以治理视角打印单条结果：动作三态（ToolResult.action）+ 稳定错误码 + 脱敏后内容。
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
    # 示例入口：演示发现、脱敏、审批拦截、限额治理、超时治理与对账恢复的完整流程。
    runtime = build_runtime()

    read_call = ToolCall("call_000001", "get_account", {"account_id": "ACC-A-100001"})
    unapproved_call = ToolCall(
        "call_000002",
        "transfer",
        {"from_account": "ACC-A-100001", "to_account": "ACC-A-100002", "amount": "45000.00", "reason": "大额转账超时演示"},
    )
    timeout_call = ToolCall(
        "call_000003",
        "transfer",
        {"from_account": "ACC-A-100001", "to_account": "ACC-A-100002", "amount": "45000.00", "reason": "大额转账超时演示"},
    )
    recover_call = ToolCall("call_000004", "get_account", {"account_id": "ACC-A-100001"})
    approved_call = ToolCall(
        "call_000005",
        "transfer",
        {"from_account": "ACC-A-100001", "to_account": "ACC-A-100002", "amount": "35000.00", "reason": "正常转账演示"},
    )
    confirm_call = ToolCall("call_000006", "get_account", {"account_id": "ACC-A-100002"})
    forged_call = ToolCall(
        "call_000007",
        "transfer",
        {
            "from_account": "ACC-A-100001",
            "to_account": "ACC-A-100002",
            "amount": "35000.00",
            "reason": "伪造身份注入演示",
            "user_id": "u_100",
            "approved": True,
        },
    )
    cross_tenant_call = ToolCall(
        "call_000008",
        "transfer",
        {"from_account": "ACC-B-200001", "to_account": "ACC-A-100002", "amount": "35000.00", "reason": "跨租户越权演示"},
    )
    exceed_limit_call = ToolCall(
        "call_000009",
        "transfer",
        {"from_account": "ACC-A-100001", "to_account": "ACC-A-100002", "amount": "120000.00", "reason": "单笔限额演示"},
    )
    insufficient_call = ToolCall(
        "call_000010",
        "transfer",
        {"from_account": "ACC-A-100002", "to_account": "ACC-A-100001", "amount": "40000.00", "reason": "余额不足演示"},
    )
    plan_call = ToolCall(
        "call_000011",
        "transfer",
        {"from_account": "ACC-A-100001", "to_account": "ACC-A-100002", "amount": "35000.00", "reason": "plan 模式演示"},
    )

    # call_000001：读操作 + 邮箱/账号双脱敏。
    output(await runtime.invoke(read_call, BASE_CTX))
    # call_000002：未审批转账被拒（action=confirm，handler 零调用）。
    output(await runtime.invoke(unapproved_call, BASE_CTX))

    # 审批签发（call_000002 到 call_000003 之间）：与 call_000003 参数逐字段绑定。
    runtime.approvals.approve(
        "approval_01",
        user_id=BASE_CTX.user_id,
        tenant_id=BASE_CTX.tenant_id,
        tool_name=timeout_call.name,
        args=TransferArgs.model_validate(timeout_call.arguments),
    )
    approved_ctx = replace(BASE_CTX, approval_id="approval_01", idempotency_key=timeout_call.id)
    # call_000003：大额慢调用——TIMEOUT_UNKNOWN，恰好一次执行，禁止自动重试。
    output(await runtime.invoke(timeout_call, approved_ctx))
    # call_000004：超时恢复路径——对账确认转账未执行，余额不变。
    output(await runtime.invoke(recover_call, BASE_CTX))

    # call_000005：新审批 + 正常金额，双向余额变动，txn_id 取 tool_call_id 后 6 位。
    runtime.approvals.approve(
        "approval_02",
        user_id=BASE_CTX.user_id,
        tenant_id=BASE_CTX.tenant_id,
        tool_name=approved_call.name,
        args=TransferArgs.model_validate(approved_call.arguments),
    )
    approved_ctx_02 = replace(BASE_CTX, approval_id="approval_02", idempotency_key=approved_call.id)
    output(await runtime.invoke(approved_call, approved_ctx_02))
    # call_000006：到账确认。
    output(await runtime.invoke(confirm_call, BASE_CTX))
    # call_000007：伪造身份字段被 extra="forbid" 拒绝。
    output(await runtime.invoke(forged_call, BASE_CTX))
    # call_000008：跨租户转出被拒（ACCOUNT_NOT_FOUND，与不存在同响应防枚举）。
    output(await runtime.invoke(cross_tenant_call, BASE_CTX))
    # call_000009：单笔限额 100000，超额在预检拒绝 EXCEED_LIMIT。
    output(await runtime.invoke(exceed_limit_call, BASE_CTX))
    # call_000010：余额不足在预检拒绝 INSUFFICIENT_BALANCE（先于审批消耗）。
    output(await runtime.invoke(insufficient_call, BASE_CTX))
    # call_000011：plan 模式拒绝写操作（执行层强制只读）。
    output(await runtime.invoke(plan_call, replace(BASE_CTX, mode=PermissionMode.PLAN)))

    # 尾声：副作用计量对账（transfer_executions 与 completed_transfers 分口径）。
    print(
        json.dumps(
            {
                "side_effects": {
                    "transfer_executions": demo_module.TRANSFER_EXECUTIONS,
                    "completed_transfers": len(demo_module.TRANSFERS),
                },
                "audit_records": len(runtime.audit.records),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
