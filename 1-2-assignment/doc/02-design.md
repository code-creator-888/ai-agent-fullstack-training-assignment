# 作业二：为治理框架增加“转账”工具 — 设计与验证

> 基线：课程官方发布的 [作业二文档](https://geekbang.feishu.cn/docx/Vxprd4TiqoRJfsxzST8cPq37nVh) 附录一
> `tool_governance_demo-无答案.py`（练习版骨架，935 行）。
> 本作业**只在该骨架里填空**，不重写治理框架。

---

## 1. 需求与边界

### 1.1 作业要求的 6 个任务

| 任务 | 内容 | 落点 |
|------|------|------|
| 1 | `ACCOUNTS` 预设四个账户，Value 直接存 `float` | `tool_governance_demo.py` 账户域 |
| 2 | `TransferArgs` 三字段，`amount: float` 且 `gt=0`、`le=100_000` | 同上 |
| 3 | `transfer_precheck`：教学区间 `50000 < amount <= 80000` → `EXCEED_LIMIT`；余额不足 → `INSUFFICIENT_BALANCE` | 同上 |
| 4 | `transfer_handler`：`amount > 80000` 先 `await asyncio.sleep(3.0)`；扣款入账；返回 `txn_id/from/to/amount/status` | 同上 |
| 5 | `build_tools()` 末尾注册 `transfer` | 同上 |
| 6 | `_redact` 追加账号脱敏 `ACC-A-123456 → ACC-A-****3456` | 框架脱敏函数（作业指定） |

### 1.2 不能改动的三处（逐条落实）

1. **`PermissionEngine.decide` 一行未改**：九步优先级状态机保持骨架原样，业务判断只通过
   `precheck` 钩子接入（第 5 步），没有把预检逻辑塞进 RBAC 或审批分支。
2. **不使用绕过入口**：官方 5 项测试与加分 31 项测试全部走 `ToolRuntime.invoke()`；
   只有 `_redact` 这类纯函数做单元断言（不涉及工具调用）。
3. **`extra="forbid"` 保留**：`TransferArgs` 继承 `StrictArgs`（`extra="forbid", strict=True`），
   模型注入 `approved` / `user_id` 直接 `INVALID_ARGUMENT`（加分 #1）。

### 1.3 验收命令

```bash
# 官方口径（作业文档第六节）是「在项目根执行 python -m pytest tests/test_tool_governance.py」。
# 本仓库把作业放在 1-2-assignment/ 子目录，从仓库根执行时必须带子目录前缀，
# 否则报找不到文件（先 cd 1-2-assignment/ 再按官方写法也能跑通；conftest 用
# __file__ 定位模块，路径自适应，两种调用方式都能导入）：
uv run python -m pytest 1-2-assignment/tests/test_tool_governance.py -v -k "transfer"   # 5 passed
# 加分套件 + 官方套件（仓库口径，从仓库根执行）
uv run python -m pytest 1-2-assignment -q                                # 36 passed
```

---

## 2. 文件地图

| 文件 | 职责 |
|------|------|
| `tool_governance_demo.py` | 官方骨架 + 任务 1-6 填空 + 加分扩展（写锁 / 锁内二检 / 计数） |
| `tests/conftest.py` | 官方原件（仅把 `PROJECT_ROOT` 指向作业目录，因为本仓库把作业放在子目录） |
| `tests/test_tool_governance.py` | **官方 5 项验收测试，原样保留**，不改断言 |
| `test_tool_governance_demo.py` | 加分套件 31 项，钉住骨架上的治理主张与并发护栏 |
| `demo.py` | 十一轨迹演示 + 审计轨迹 + 三口径对账 |
| `doc/README.md` | 使用说明与结果对照表 |

---

## 3. 账户域实现（六项任务）

### 3.1 账户数据（任务 1）

```python
ACCOUNTS: dict[tuple[str, str], float] = {
    ("tenant_a", "ACC-A-123456"): 100_000.0,
    ("tenant_a", "ACC-A-654321"): 5_000.0,
    ("tenant_a", "ACC-A-888888"): 20_000.0,
    ("tenant_b", "ACC-B-111111"): 50_000.0,
}
```

- Key 为 `(tenant_id, account_id)`，**Value 直接是 float**（不做 `{"balance": ...}` 包装）；
- 必须是可变 dict：官方 fixture 按用例 `dict(store)` 快照、`clear()+update()` 还原；
- 租户归属只来自 `ExecutionContext.tenant_id`，模型参数无法声明。

### 3.2 参数模型（任务 2）

```python
class TransferArgs(StrictArgs):
    from_account: str = Field(pattern=r"^ACC-[A-Z]-[0-9]{6}$")
    to_account: str = Field(pattern=r"^ACC-[A-Z]-[0-9]{6}$")
    amount: float = Field(gt=0, le=100_000)
```

- 三个字段，无 `reason`、无身份字段；
- 超额（`> 100000`）属**参数契约** → `INVALID_ARGUMENT`；教学区间拦截才是业务码 `EXCEED_LIMIT`
  （官方测试 `over_schema` 用例断言的正是这个区分）。

### 3.3 业务预检（任务 3）

```python
if 50_000 < arguments.amount <= 80_000:
    raise PolicyDenied("EXCEED_LIMIT", ...)
from_balance = ACCOUNTS.get((context.tenant_id, arguments.from_account), 0.0)
if from_balance < arguments.amount:
    raise PolicyDenied("INSUFFICIENT_BALANCE", ...)
```

- **顺序即优先级**：先教学区间、后余额；
- `amount > 80000` 必须放行，否则任务 4 的超时分支永远不可达（`90000` 的官方超时用例）；
- 转出账户不存在时取默认 `0.0` 而不是 `None`：`None < amount` 会抛 `TypeError` 直接打崩
  `invoke`，取 0.0 则统一落 `INSUFFICIENT_BALANCE`，也不额外泄露账户是否存在（加分 #10）。

### 3.4 转账处理器（任务 4）

```python
SIDE_EFFECTS["transfer_executions"] += 1        # 进入次数：最顶端，超时/二检拒绝也计入
if arguments.amount > 80_000:
    await asyncio.sleep(3.0)                     # 超时演示：必须在扣款之前
async with _transfer_lock(from_key):             # 加分：按资源写锁
    if ACCOUNTS.get(from_key, 0.0) < amount:     # 加分：锁内二次校验
        raise PolicyDenied("INSUFFICIENT_BALANCE", ...)
    if to_key not in ACCOUNTS:
        raise PolicyDenied("ACCOUNT_NOT_FOUND", "转入账户不存在")
    await _ledger_commit()                        # 落账 I/O 的挂起点
    ACCOUNTS[from_key] -= amount
    ACCOUNTS[to_key] += amount
return {"txn_id": tool_call_id[-6:], "from": ..., "to": ..., "amount": amount, "status": "accepted"}
```

- `txn_id` **只取后 6 位，不加 `txn_` 前缀**（`call_tr_000003 → "000003"`）；
- 账号原样返回，由框架 `_redact` 统一脱敏；
- 转入账户不存在在**扣款前**拒绝，避免单边账。

### 3.5 工具注册（任务 5）

| 字段 | 值 | 理由 |
|------|-----|------|
| `effect` / `risk` | `WRITE` / `HIGH` | 资金变动，高风险 |
| `permission` | `transfer:execute` | 与 `Permission` Literal 对齐 |
| `requires_approval` | `True` | 高风险写必须人工审批 |
| `timeout_seconds` | `2.0` | **小于** `sleep(3.0)`，大额必然超时 |
| `max_retries` / `idempotent` | `0` / `False` | 非幂等写，结果未知不重试 |
| `canonical_target` | `from:to:amount` | 参与审批摘要，改任一参数即换摘要 |

### 3.6 账号脱敏（任务 6）

```python
ACCOUNT_ID_PATTERN = re.compile(r"(ACC-[A-Z]-)[0-9]{2}([0-9]{4})")
...
return ACCOUNT_ID_PATTERN.sub(r"\1****\2", value)
```

`ACC-A-123456 → ACC-A-****3456`：保留前缀与末 4 位（人工对账可定位账户），中间两位掩码。
邮箱与敏感键脱敏是骨架既有能力，未改动。

---

## 4. 门禁链（`PermissionEngine.decide`，一行未改）

| 步 | 门禁 | 拒绝码 | 阶段 |
|----|------|--------|------|
| 1 | deny 规则（`PermissionRule(effect="deny")`） | `DENY_RULE` | decision |
| 2 | plan 模式只读契约 | `PLAN_MODE_DENIED` | decision |
| 3 | 执行白名单 | `TOOL_NOT_ALLOWED` | decision |
| 4 | RBAC 业务权限 | `PERMISSION_DENIED` | decision |
| 5 | `precheck`（本作业业务预检） | `EXCEED_LIMIT` / `INSUFFICIENT_BALANCE` | decision |
| 6 | 一次性审批核销 | 匹配 → `APPROVED`；缺/不合 → `APPROVAL_REQUIRED`（`CONFIRM`，`DONT_ASK` 下 `DENY`） | decision |
| 7 | bypass 普通确认 | `BYPASS_ALLOWED` | decision |
| 8 | allow 规则 | `ALLOW_RULE` | decision |
| 9 | 危险 Shell 兜底 | `DANGEROUS_OPERATION` | decision |
| — | 全部通过 | `DEFAULT_ALLOWED` | decision |

参数校验（`prepare-1`）与工具查找在 `decide` 之前：`INVALID_ARGUMENT` / `TOOL_NOT_FOUND`
同为 decision 阶段拒绝，且都写审计。

执行阶段错误码：成功 `OK`；失败为 `TIMEOUT_UNKNOWN`（非幂等写超时）、`ACCOUNT_NOT_FOUND`、
`INSUFFICIENT_BALANCE`（锁内二检）、`TOOL_ERROR` 等，一律 `_failed()` 落执行阶段审计。

---

## 5. 审批语义

- **五层绑定**：`user_id`、`tenant_id`、`tool_name`、参数摘要（`tool_name + 参数` 的 SHA-256）、`expires_at`；
- **一次性**：`consume()` 匹配成功即置 `used=True`；重放只能拿到 `APPROVAL_REQUIRED`；
- **核销时机在预检之后**：第 5 步 `precheck` 先于第 6 步 `consume`，所以
  `EXCEED_LIMIT` / `INSUFFICIENT_BALANCE` **不烧审批**（加分 #24：充值后同一审批可直接执行）；
- **执行期失败会烧审批**：审批在 handler 之前核销，`TIMEOUT_UNKNOWN` 后原参数重放只能是
  `CONFIRM`（官方第 5 项 + 加分 #30），需人工对账确认未落账后重新签发；
- **摘要绑定**是"改金额即失效"的实现：篡改金额时摘要不匹配，且不消耗原审批（加分 #18）。

---

## 6. 超时语义

- `amount > 80000` → `sleep(3.0)`；`timeout_seconds = 2.0` 在 `_execute_with_recovery` 内掐断；
- 非幂等写超时码是 **`TIMEOUT_UNKNOWN`**（不是 `TIMEOUT`）：副作用可能已发生、也可能没有，
  必须按业务 ID 查询或转人工，**禁止盲重试**（`max_retries=0` 且框架本身对非幂等写压回 0 次重试）；
- sleep 位于扣款**之前**，因此超时路径两侧余额都不变（官方第 5 项断言 `100000.0 / 5000.0`）。

---

## 7. 脱敏与审计

- **两阶段审计**：`decision`（门禁结论，含拒绝与 CONFIRM）+ `execution`（成功/失败），
  每条含 `trace_id / tool_call_id / tool_name / user_id / tenant_id / code / argument_keys`，
  执行阶段另带 `latency_ms`；
- **审计不落参数值**：只记 `argument_keys`（加分 #26 断言 `repr(record)` 里没有账号原文）；
- **结果边界脱敏**：`_redact` 在 `ToolResult` 成形前执行，账号、邮箱、`token/secret/...` 键全部掩码；
  账户内部存储保留原文（模拟账务需要）。

---

## 8. 加分项：并发双花防护

### 8.1 为什么需要

预检跑在 `PermissionEngine.decide`（锁外），写锁与二次校验在 handler 内（锁内）。
一旦 handler 内出现挂起点（`_ledger_commit`），两笔调用可能都通过预检、再各自扣款：

```
A: precheck(5000>=3000 ✓) ─┐
B: precheck(5000>=3000 ✓) ─┤ 两笔都过预检
A: lock → recheck ✓ → 落账(await) ─┐
B: lock 等待 ...                  │ A 扣款 → 2000
B: recheck(2000<3000 ✗) → INSUFFICIENT_BALANCE
```

### 8.2 `_ledger_commit()` 这个挂起点不是装饰

当前账务是纯内存，`复检 → 扣款` 之间若没有任何 `await`，在单事件循环里天然原子，
此时写锁**既无必要、也无法被测试证伪**（删锁后测试仍全绿——本次变异实测过这一版）。
因此把"落账"建模为一次 `await`（真实渠道这里就是 DB/HTTP 写），既保留真实并发语义，
也让锁和二检都可被变异测试钉住。

### 8.3 锁的工程细节

- 锁键 `(tenant_id, from_account)`，按转出账户串行；
- 锁缓存用 `weakref.WeakKeyDictionary`，外层键是事件循环对象本身：loop 被回收时整张
  锁表随之消失，不会随用例数累积（普通 dict 以 loop 为键会强引用 loop，旧锁永不释放）；
- 代价：**等锁时间计入 `timeout_seconds` 预算**（`asyncio.timeout` 包住整个 handler），
  锁排队久时真实可用预算被压缩——接真实 I/O 时需在锁外重算 deadline。

### 8.4 三口径计数

| 口径 | 含义 | 本次 demo 实测 |
|------|------|----------------|
| `SIDE_EFFECTS["transfer_executions"]` | handler 进入次数（超时/二检拒绝也计入，门禁拒绝不计） | `2` |
| `completed_transfers`（demo 派生） | `transfer` 执行阶段 `OK` 的条数 = 真正落账次数 | `1` |
| `audit_records` | 审计条数 | `13` |

自增必须在 handler 最顶端：下移到 `sleep` 之后，超时取消时协程终止、计数为 0（变异实测
`executions==0` 使 #29/#30 变红）；下移到二检之后，被二检拒绝的调用会被漏计。

---

## 9. 测试体系

### 9.1 官方 5 项（`tests/test_tool_governance.py`，原件不改）

| # | 覆盖 |
|---|------|
| 1 | 参数注入 / 账号格式 / 金额 0 / 超 schema → `INVALID_ARGUMENT`，余额不动 |
| 2 | 教学区间 `EXCEED_LIMIT` + 余额不足 `INSUFFICIENT_BALANCE`，均在 handler 前拦截 |
| 3 | 无 RBAC / 不在白名单 / plan 模式 → 拒绝，带审批也越不过 |
| 4 | 缺审批 CONFIRM → 篡改金额 CONFIRM → 成功（字段/脱敏/余额/4 条审计）→ 重放 CONFIRM |
| 5 | 90000 → `TIMEOUT_UNKNOWN`，耗时 < 3s，余额不变，末条审计为执行阶段超时 |

### 9.2 加分 31 项（`test_tool_governance_demo.py`）

| 组 | 序号 | 内容 |
|----|------|------|
| 参数契约 | 01-05 | 注入字段、账号格式、0 金额、超 schema、未知工具 |
| 业务预检 | 06-11 | 教学区间、左/右边界、余额不足、转出不存在、转入不存在 |
| 权限 | 12-16 | RBAC 拒绝不烧审批、白名单、plan、dontAsk、bypass 越不过白名单 |
| 审批 | 17-24 | 缺审批 CONFIRM、篡改不消耗、用户/租户/工具/TTL 绑定、一次性、预检失败保留审批 |
| 成功/脱敏/审计 | 25-28 | 返回契约与 2 条审计、审计只留键名、读工具掩码、`_redact` 边界 |
| 超时 | 29-30 | TIMEOUT_UNKNOWN + 余额不变 + 计数 1、超时烧审批 |
| 并发 | 31 | 注入挂起点 + `gather` 两笔 3000：一笔成功一笔二检拒绝，余额 2000，executions=2 |

### 9.3 变异自检实测（护栏删了必须红）

| 变异 | 预期红 | 实测 |
|------|--------|------|
| 删写锁（每次新建 Lock） | #31 | ✅ `['OK','OK']` |
| 删锁内二次校验 | #31 | ✅ `['OK','OK']` |
| 删账号脱敏 | 官方 #4、#25、#28 | ✅ 3 项红 |
| 区间下界 50000 → 60000 | #06 | ✅ 红 |
| `timeout_seconds` 2.0 → 5.0 | 官方 #5、#29、#30 | ✅ 3 项红 |
| `txn_id` 加 `txn_` 前缀 | 官方 #4 | ✅ 红 |
| `gather` 改顺序 await | #31 | ✅ `executions==1` 红 |
| 计数下移到 `sleep` 之后 | #29、#30 | ✅ `executions==0` 红 |

---

## 10. demo 轨迹（`demo.py`）

| 轨迹 | 场景 | 结果 |
|------|------|------|
| call_01 | `get_order` | OK，`***@***` / `***` |
| call_02 | 转账缺审批 | CONFIRM / `APPROVAL_REQUIRED` |
| call_03 | 注入 `approved`/`user_id` | DENY / `INVALID_ARGUMENT` |
| call_04 | 60000（已审批） | DENY / `EXCEED_LIMIT` |
| call_05 | 余额不足 30000 | DENY / `INSUFFICIENT_BALANCE` |
| call_06 | 审批签 1200 却用 9000 | CONFIRM / `APPROVAL_REQUIRED` |
| call_tr_000007 | 1200 正常受理 | OK，`txn_id=000007`，账号 `ACC-A-****3456` |
| call_tr_000008 | 重放同一审批 | CONFIRM / `APPROVAL_REQUIRED` |
| call_09 | 90000 大额 | DENY / `TIMEOUT_UNKNOWN`（约 2s） |
| — | 超时前后对账 | `unchanged: true` |
| call_11 | plan 模式 | DENY / `PLAN_MODE_DENIED` |

尾声：`transfer_executions=2`、`completed_transfers=1`、`audit_records=13`。

---

## 11. 已知限制

1. **全内存态**：账务、审批、审计均为进程内结构，多 worker / 重启不共享，生产需换数据库。
2. **教学区间不是业务限额**：`50000 < amount <= 80000` 的 `EXCEED_LIMIT` 是课堂练习规则，
   真实限额由 `TransferArgs.le=100_000` 表达；生产不应照搬该区间。
3. **等锁时间占用超时预算**：`asyncio.timeout` 包住整个 handler（含等锁），锁排队久时
   可用预算被压缩。
4. **锁缓存按 loop 隔离但已不累积**：`TRANSFER_LOCKS` 外层是 `WeakKeyDictionary`（键为 loop），
   loop 回收时锁表自动消失；此前的 `dict[(loop, tenant, account), Lock]` 版本会让旧 loop
   连同锁永不释放，已修正。
5. **超时烧审批**：`TIMEOUT_UNKNOWN` 后审批已核销，人工对账确认未执行后需重新签发。
6. **`status != "active"` 等分支不存在**：本骨架账户无状态字段，冻结/止付逻辑需在接真实
   账户体系时补充，属于"未实现"而非"未测试"。
7. **from 账户不存在映射为 `INSUFFICIENT_BALANCE`**：作业只规定转入账户不存在报
   `ACCOUNT_NOT_FOUND`；转出侧沿用预检语义，换取"不崩 + 不泄露存在性"。
8. **锁的粒度只覆盖转出账户**：同一账户被同时作为转入方时，入账不加锁；当前内存操作在
   `_ledger_commit` 之后是原子的，接真实 I/O 后需要按账户集合加锁（或行锁）。

---

## 12. 与官方骨架的差异清单

- **仅填空**：任务 1-6 对应的 6 处（`TransferArgs`、`ACCOUNTS`、`transfer_precheck`、
  `transfer_handler`、`build_tools` 末尾、`_redact`）。
- **加分扩展**（新增，不改变既有行为）：`TRANSFER_LOCKS` / `_transfer_lock` / `_ledger_commit`、
  `SIDE_EFFECTS["transfer_executions"]`、`reset_side_effects()` 改为全量归零、模块 docstring。
- **框架零改动**：`PermissionEngine.decide`、`ToolRuntime`、`ApprovalStore`、`AuditSink`、
  `ToolResult`、`AuditRecord` 全部保持骨架原样。
