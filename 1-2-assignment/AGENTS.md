# 作业 1-2：转账工具治理 专属规范

> 本文件只适用于 `1-2-assignment/`。**仓库级通用规则见根目录 `AGENTS.md`，先读那份。**
> 开工前两份都要读：根目录讲"怎么做事"，本文件讲"这个作业的具体事实与坑"。

---

## 0. 本作业命令与数字

```bash
# 官方验收口径（作业文档第六节，5 项）
uv run python -m pytest 1-2-assignment/tests/test_tool_governance.py -v -k "transfer"

# 官方 5 项 + 加分 31 项（共 36 项，约 6s）
uv run python -m pytest 1-2-assignment -q

# 十一轨迹演示（含审计轨迹与三口径对账；大额超时那条约 2s）
uv run python 1-2-assignment/demo.py
```

> 在**仓库根目录**执行即可。`tests/conftest.py` 会把作业目录加入 `sys.path`，
> `demo.py` / 加分套件自己注入 `sys.path`，不需要先进子目录，也不要用裸 `pytest`。
> **官方文档写的 `python -m pytest tests/test_tool_governance.py` 假定 `tests/` 在项目根；
> 本仓库作业在子目录，从仓库根执行要带 `1-2-assignment/` 前缀，否则报找不到文件
> （先 `cd 1-2-assignment/` 再按官方写法也能跑通，conftest 路径自适应）。**
> 测试数量一变，同步更新此处 + `doc/02-design.md` §9 + `doc/README.md`。

**本作业未安装** ruff / mypy。

---

## 1. 本作业的文件地图

| 文件 | 职责 |
|------|------|
| `tool_governance_demo.py` | **官方骨架（935 行）+ 任务 1-6 填空 + 加分扩展**；治理框架一行未改 |
| `tests/conftest.py` | 官方原件，仅把 `PROJECT_ROOT` 指向作业目录（作业放在子目录） |
| `tests/test_tool_governance.py` | **官方 5 项验收测试，原样保留**，不要改断言 |
| `test_tool_governance_demo.py` | 加分套件 31 项，全部经 `ToolRuntime.invoke` |
| `demo.py` | 十一轨迹 + 审计轨迹 + 三口径对账 |
| `doc/02-design.md`、`doc/README.md` | 设计与使用文档，**随代码同步** |

**骨架契约（官方文档规定，改动即验收失败）**：账户预设 `ACC-A-123456=100000.0` /
`ACC-A-654321=5000.0` / `ACC-A-888888=20000.0` / `ACC-B-111111=50000.0`；
`TransferArgs` 三字段、`amount: float, gt=0, le=100_000`；教学区间 `50000 < amount <= 80000`
→ `EXCEED_LIMIT`；`amount > 80000` → `sleep(3.0)`；`txn_id` 取 `tool_call_id` 后 6 位（无前缀）；
`status="accepted"`；脱敏 `ACC-A-****3456`；`PermissionEngine.decide` 一行不改。

---

## 2. 本作业踩过的坑（详细记录，不要重复踩）

### 2.1 官方骨架原件就在作业文档附录里，不要凭记忆重建

上一版是"按评审纪要重建骨架"，账户、阈值、返回结构、状态机全是另一套设计，官方 5 项
测试一条都过不了，整轮返工。**正解**：作业文档附录一/二的附件可直接下载（`lark-cli docs
+media-download --token <附件 token>`），骨架 + 5 项测试 + conftest 都是原件。
**任何"官方口径"的改动，先落到原件上 diff，再谈设计。**

### 2.2 教学区间的边界方向极易记反

`50000 < amount <= 80000` 是**左开右闭**：`50000` 放行、`80000` 被 `EXCEED_LIMIT` 拦，
只有 `> 80000` 才走慢调用。而 schema 的 `le=100_000` 让 `100000.1` 变成 `INVALID_ARGUMENT`
（参数契约），**不是** `EXCEED_LIMIT`——这两个错误码分属参数层与业务层，断言前先想清楚。

### 2.3 官方 5 项把审计条数与顺序钉死了

`tests/test_tool_governance.py` 断言 `[(phase, code)] == [("decision","APPROVAL_REQUIRED"),
("decision","APPROVAL_REQUIRED"), ("decision","APPROVED"), ("execution","OK")]`。
**任何"顺手多写一条审计"的改动都会让官方用例变红**，加分扩展只能在 handler 内加计数，
不能改审计链路。

### 2.4 `from import` 不可变全局是快照，不是引用

`demo.py` 必须 `import tool_governance_demo as m` 后读 `m.SIDE_EFFECTS[...]`。
若写 `from ... import SIDE_EFFECTS` 再读 key，虽然 dict 本身是共享引用（这次不会错），
但一旦后续把计数换成模块级 int（如 `TRANSFER_EXECUTIONS`）就会立刻踩坑——历史上正是如此
（`int` 导入即快照，demo 显示 0 而实际 2）。**统一经模块引用读。**

### 2.5 护栏必须"可被证伪"，否则等于没加

加分项第一版把写锁加在"复检→扣款"段，但这段在单事件循环里没有任何 `await`，天然原子：
**删掉写锁，31 项测试全绿**（变异实测）。修法不是补一条 `max_active` 断言，而是把落账
建模成真实 I/O 的挂起点 `_ledger_commit()`（`await asyncio.sleep(0)`），锁与二次校验才
各自可被删掉后立即变红（见 §5 变异表）。**新增任何护栏前先问：删掉它，哪条测试会红？**

### 2.6 写锁要按事件循环隔离

官方测试每例 `asyncio.run(...)` 新建 loop；`asyncio.Lock` 首次使用会绑定 loop，
把旧 loop 的 Lock 拿到新 loop 用会抛 "bound to a different event loop"。
所以锁表外层**必须按 loop 分桶**，不能只有 `(tenant_id, account_id)` 键。
分桶容器用 `weakref.WeakKeyDictionary`（键是 loop 对象）：普通 dict 以 loop 为键会强引用
loop，36 个用例各新建一个 loop，旧 loop 连同锁永不释放；Weak 版在 loop 回收时整桶消失。

### 2.7 转出账户不存在时不能拿 `None` 去比较

`ACCOUNTS.get(key)` 缺省返回 `None`，`None < amount` 抛 `TypeError`，而这个异常发生在
`PermissionEngine.decide` 的 `try/except PolicyDenied` 之外，会**直接打崩 `invoke`**。
预检里用 `ACCOUNTS.get(key, 0.0)`：统一落 `INSUFFICIENT_BALANCE`，且不泄露账户是否存在。
（官方口径只规定"转入账户不存在"报 `ACCOUNT_NOT_FOUND`，见 §6 遗留说明。）

### 2.8 handler 计数位置：顶端

`SIDE_EFFECTS["transfer_executions"] += 1` 必须在函数体第一行：
- 放到 `sleep` 之后 → 超时取消时协程终止，超时路径计数为 0（变异实测 `executions==0`）；
- 放到锁内二检之后 → 被二检拒绝的调用明明进入了 handler 却被漏计（`executions==1`）。

### 2.9 并发用例：`gather` 必要但不充分

必须同时具备三件：`asyncio.gather` 驱动、**扣款前**的挂起点（外包 shipped handler 加
`sleep(0.05)`，不复制业务逻辑）、以及能区分拦截阶段的断言（`executions==2` 证明第二笔
进了 handler 被锁内二检拦，而不是被锁外预检拦）。把 `gather` 改回顺序 `await`，
`executions` 会变成 1 而用例变红——这是"真的在测并发"的自检方式。

---

## 3. 本作业的语义契约与实测参考值

| 契约 | 期望 | 实测/断言位置 |
|------|------|---------------|
| 教学区间 60000 | 预检 `EXCEED_LIMIT`，handler 0 调用 | 加分 #06 |
| 区间左界 50000 | 放行并成功（左开） | 加分 #07 |
| 区间右界 80000 | `EXCEED_LIMIT`（右闭） | 加分 #08 |
| 超 schema 100000.1 | `INVALID_ARGUMENT` | 官方 #1、加分 #04 |
| 余额不足 30000（账户 20000） | `INSUFFICIENT_BALANCE`，不烧审批 | 官方 #2、加分 #24 |
| 转出账户不存在 | `INSUFFICIENT_BALANCE`，不崩 | 加分 #10 |
| 转入账户不存在 | `ACCOUNT_NOT_FOUND`，executions=1，余额不变 | 加分 #11 |
| 缺审批 | `CONFIRM` + `APPROVAL_REQUIRED` | 官方 #4、加分 #17 |
| 审批四绑定 + TTL | 用户/租户/工具/过期均 `CONFIRM` | 加分 #19–#22 |
| 审批一次性 | 重放 `CONFIRM`，余额不再变 | 官方 #4、加分 #23 |
| 超时 90000 | `TIMEOUT_UNKNOWN`，耗时 < 3s，余额不变，`executions=1` | 官方 #5、加分 #29 |
| 超时烧审批 | 原参数重放 `CONFIRM` | 加分 #30 |
| txn_id | `call_tr_000003` → `"000003"` | 官方 #4 |
| 账号脱敏 | `ACC-A-123456` → `ACC-A-****3456` | 官方 #4、加分 #28 |
| 并发双花（#31） | 一笔 OK 一笔 `INSUFFICIENT_BALANCE`，余额 2000，`executions=2` | 加分 #31 |
| demo 尾声 | `transfer_executions=2 / completed_transfers=1 / audit_records=13` | `demo.py` 输出 |

**三口径计数语义**：`transfer_executions` = handler 进入次数（含超时/二检拒绝）；
`completed_transfers` = `transfer` 执行阶段 `OK` 的审计条数（真正落账）。审计记录数 =
decision 阶段条数 + execution 阶段条数。

---

## 4. 工具治理策略（作业规定值）

| 工具 | effect / risk | 审批 | timeout | retries | 幂等 | canonical_target |
|------|--------------|------|---------|---------|------|------------------|
| `get_order` | READ / MEDIUM | 否 | 1.0s | 2 | 是 | `order_id` |
| `create_refund` | WRITE / HIGH | 是 | 2.0s | 0 | 否 | `order_id:amount` |
| `run_shell` | SHELL / MEDIUM | 否 | 1.0s | 0 | 否 | `command` |
| `transfer` | WRITE / HIGH | 是 | **2.0s** | 0 | 否 | `from:to:amount` |

**三个数字闭环**：`sleep(3.0)`（任务 4）> `timeout_seconds=2.0`（任务 5）→ 大额必然
`TIMEOUT_UNKNOWN`。改一个要连着看另外两个。

---

## 5. 提交前 Checklist

- [ ] `uv run python -m pytest 1-2-assignment -q` 全绿（当前 36 项：官方 5 + 加分 31）
- [ ] `uv run python 1-2-assignment/demo.py` 轨迹与尾声数字与 `doc/README.md` / `doc/02-design.md` §10 一致
- [ ] `PermissionEngine.decide` 与官方骨架逐字一致（`diff` 骨架原件，或看 `git diff` 无该段）
- [ ] 官方 5 项测试文件未被修改（`git diff 1-2-assignment/tests/test_tool_governance.py` 为空）
- [ ] 新增/修改护栏后做**变异自检**，逐条确认变红（见下表）
- [ ] 动过 handler 签名后 grep mock：`grep -rn "def fake_\|def mock_\|def suspended_" 1-2-assignment/`
- [ ] 文档三处同步：`doc/02-design.md`（测试数、已知限制）+ `doc/README.md`（轨迹表、命令）+ 本文件
- [ ] `git diff` 自查：无残留调试 `print` / 注释掉的代码 / `MUTATION` 标记

### 变异自检实测表（删护栏必须红）

| 变异 | 预期红 | 实测结果 |
|------|--------|----------|
| 删写锁（每次新建 Lock） | #31 | `['OK','OK']` → 红 |
| 删锁内二次校验 | #31 | `['OK','OK']` → 红 |
| 删账号脱敏 | 官方 #4、#25、#28 | 3 项红 |
| 区间下界 50000 → 60000 | #06 | 红 |
| `timeout_seconds` 2.0 → 5.0 | 官方 #5、#29、#30 | 3 项红 |
| `txn_id` 加 `txn_` 前缀 | 官方 #4 | 红 |
| `gather` 改顺序 await | #31 | `executions==1` → 红 |
| 计数下移到 `sleep` 之后 | #29、#30 | `executions==0` → 红 |

---

## 6. 本作业已知遗留

- **全内存态**：账务、审批、审计、锁均为进程内结构，多 worker / 重启不共享，生产需换数据库。
- **教学区间不是业务限额**：`50000 < amount <= 80000` 的 `EXCEED_LIMIT` 是课堂练习规则，
  真实限额由 `le=100_000` 表达；不要照搬到生产。
- **等锁时间占用超时预算**：`asyncio.timeout` 包住整个 handler（含等锁），锁排队久时
  可用预算被压缩；接真实 I/O 需在锁外重算 deadline。
- **锁缓存按 loop 隔离、不累积**：`TRANSFER_LOCKS` 外层是 `weakref.WeakKeyDictionary`，
  loop 回收时锁桶自动消失；此前 `dict[(loop, tenant, account), Lock]` 版本会泄漏旧 loop。
- **超时烧审批**：`TIMEOUT_UNKNOWN` 后审批已核销，人工对账确认未执行后须重新签发。
- **无账户状态机**：骨架 `ACCOUNTS` 只存余额，冻结/止付分支不存在（属未实现，不是未覆盖）。
- **from 账户不存在映射为 `INSUFFICIENT_BALANCE`**：作业只规定转入侧报 `ACCOUNT_NOT_FOUND`，
  转出侧沿用预检语义换取"不崩 + 不泄露存在性"。
- **锁只覆盖转出账户**：同一账户作为转入方时入账不加锁；当前内存段在挂起点后原子，
  接真实 I/O 后需按账户集合加锁。
- **未启用分支**：`DONT_ASK` 的确认门、危险 Shell 规则、`run_shell` 的 deny 规则在本作业
  场景中未构造用例（骨架自带能力，不属于本作业验收范围）。
