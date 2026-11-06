# 作业二：为治理框架增加“转账”工具

在课程官方骨架（作业文档附录一 `tool_governance_demo-无答案.py`）上完成 6 个填空任务，
把 **参数校验 → 业务预检 → 权限判断 → 人工审批 → 超时处理 → 结果脱敏 → 审计追踪**
这条链路跑通；治理框架本身（`PermissionEngine.decide` 九步状态机、`ToolRuntime`、
`ApprovalStore`、`AuditSink`）保持原样，一行未改。

> 设计与实测数据见 [02-design.md](02-design.md)。

## 快速开始

```bash
# 官方验收口径（5 项）
uv run python -m pytest 1-2-assignment/tests/test_tool_governance.py -v -k "transfer"

# 官方 5 项 + 加分 31 项
uv run python -m pytest 1-2-assignment -q

# 十一轨迹演示（末尾有审计轨迹与三口径对账；大额超时那条约 2s）
uv run python 1-2-assignment/demo.py
```

> 命令在**仓库根目录**执行即可。`tests/conftest.py` 用 `__file__` 定位作业目录并加入
> `sys.path`，不需要先 `cd` 到 `1-2-assignment/`。
>
> 注意路径差异：作业文档第六节写的是「项目根执行 `python -m pytest tests/test_tool_governance.py`」，
> 那是官方附件的目录布局（`tests/` 与模块同级）；本仓库把作业放在子目录，从仓库根执行时
> 要写 `1-2-assignment/tests/...`，否则会报找不到文件（先 `cd 1-2-assignment/` 后按官方写法也能跑通）。

## 骨架契约（作业规定）

| 项 | 规格 |
|----|------|
| 账户预设 | `ACC-A-123456=100000.0`、`ACC-A-654321=5000.0`、`ACC-A-888888=20000.0`（tenant_a）；`ACC-B-111111=50000.0`（tenant_b） |
| `TransferArgs` | 三字段：`from_account` / `to_account`（`^ACC-[A-Z]-[0-9]{6}$`）、`amount: float, gt=0, le=100_000` |
| 教学区间 | `50000 < amount <= 80000` → 预检 `EXCEED_LIMIT` |
| 余额 | 转出账户余额 < amount → `INSUFFICIENT_BALANCE` |
| 慢调用 | `amount > 80000` → `await asyncio.sleep(3.0)`，`timeout_seconds=2.0` 必然超时 |
| 超时码 | 非幂等写 → `TIMEOUT_UNKNOWN`，不自动重试 |
| 返回值 | `txn_id`（`tool_call_id` 后 6 位）、`from`、`to`、`amount`、`status="accepted"` |
| 脱敏 | `ACC-A-123456 → ACC-A-****3456`；邮箱 `***@***`；敏感键 `***` |

## 链路结果对照（demo）

| 轨迹 | 场景 | 结果 |
|------|------|------|
| call_01 | 查询订单 | OK，邮箱/令牌脱敏 |
| call_02 | 转账缺审批 | CONFIRM / `APPROVAL_REQUIRED` |
| call_03 | 模型注入 `approved`、`user_id` | DENY / `INVALID_ARGUMENT` |
| call_04 | 60000（已审批） | DENY / `EXCEED_LIMIT` |
| call_05 | 余额不足 30000 | DENY / `INSUFFICIENT_BALANCE` |
| call_06 | 审批 1200 却用 9000 | CONFIRM / `APPROVAL_REQUIRED` |
| call_tr_000007 | 1200 正常受理 | OK，`txn_id=000007` |
| call_tr_000008 | 重放同一审批 | CONFIRM / `APPROVAL_REQUIRED` |
| call_09 | 90000 大额 | DENY / `TIMEOUT_UNKNOWN` |
| — | 超时前后对账 | `unchanged: true` |
| call_11 | plan 模式写操作 | DENY / `PLAN_MODE_DENIED` |

尾声：`transfer_executions=2`（handler 进入 2 次：超时 + 成功）、`completed_transfers=1`
（真正落账 1 笔）、`audit_records=13`。

## 加分项（不影响官方口径）

- **并发双花防护**：`transfer_handler` 内按 `(tenant, from_account)` 加写锁，并在锁内二次
  校验余额——预检在 `decide` 里、锁外执行，handler 一旦有挂起点，锁外预检就成了
  check-then-act 竞态；测试用注入挂起点 + `gather` 两笔 3000 证明只准一笔成功。
- **落账挂起点 `_ledger_commit()`**：真实渠道这里是 await 的账本写入。没有它，
  "复检 → 扣款"在单事件循环里天然原子，写锁既无必要、也无法被变异测试证伪（已实测）。
- **三口径计量**：`executions`（进入次数）与 `completed`（落账次数）分离，超时计入前者、
  不计入后者；审计只记参数键名，不落参数值。
- **锁按事件循环隔离且不泄漏**：`TRANSFER_LOCKS` 外层是 `weakref.WeakKeyDictionary`，
  键为 loop 对象，loop 回收时锁桶自动消失（普通 dict 会强引用旧 loop）。

## 文件结构

```
1-2-assignment/
├── tool_governance_demo.py        # 官方骨架 + 任务 1-6 填空 + 加分扩展
├── tests/
│   ├── conftest.py                # 官方原件（PROJECT_ROOT 指向作业目录）
│   └── test_tool_governance.py    # 官方 5 项验收测试，原样保留
├── test_tool_governance_demo.py   # 加分套件 31 项
├── demo.py                        # 十一轨迹演示
├── AGENTS.md                      # 本作业的命令/坑/变异实测
└── doc/
    ├── 02-design.md               # 设计与验证
    └── README.md                  # 本文件
```
