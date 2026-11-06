# 作业 1-3：Guarded Coding Harness 专属规范

> 本文件只适用于 `1-3-assignment/`。**仓库级通用规则见根目录 `AGENTS.md`，先读那份。**
> 开工前两份都要读：根目录讲"怎么做事"，本文件讲"这个作业的具体事实与坑"。

---

## 0. 本作业命令与数字

```bash
# 全部测试（6 个规定文件，63 项，约 5s，不依赖真实模型）
uv run python -m pytest 1-3-assignment -q

# 单文件
uv run python -m pytest 1-3-assignment/tests/test_gate.py -q

# 四段演示：门禁 / 完整运行 / 崩溃恢复 / 现场变更（约 3s）
uv run python 1-3-assignment/demo.py
uv run python 1-3-assignment/demo.py --out /tmp/guarded-harness   # 保留现场

# 变异自检：删护栏后对应测试必须变红（约 48s）
uv run python 1-3-assignment/mutation_check.py
```

各文件项数（改测试必须同步这张表 + `doc/README.md` 19 项对照表 + `doc/03-design.md` §9）：

| 文件 | 项数 |
|------|------|
| `tests/test_gate.py` | 15 |
| `tests/test_sandbox.py` | 15 |
| `tests/test_state_checkpoint.py` | 8 |
| `tests/test_audit.py` | 9 |
| `tests/test_harness_loop.py` | 8 |
| `tests/test_completion.py` | 8 |
| **合计** | **63** |

> 在**仓库根目录**执行即可。`tests/conftest.py` 把作业目录插入 `sys.path`；
> 根目录的 `1-3-assignment/conftest.py` 用 `collect_ignore_glob = ["fixtures/*"]` 把被测素材
> 排除在收集之外。不要用裸 `pytest`（会 `Failed to spawn: pytest`）。

**本仓库未安装** ruff / mypy。

---

## 1. 文件地图

| 文件 | 职责 |
|------|------|
| `audit.py` | `AuditLog`（append-only + `prev_hash`/`hash` 链）、`AuditEvent`、`decision_chain()`、`run_summary()`、`verify()` |
| `state_store.py` | `RunState`（run/plan/steps/evidence/budget/approvals/pending_intent/completed_writes/workspace_digest/stop_reason）、`StateStore`、`resume_brief()` |
| `sandbox.py` | `Sandbox.resolve()`（realpath + 敏感名 + 写前缀）、`check_command()`（白名单）、`build_test_command()`、`run()`（进程组 + 超时）、`kill_group()` / `group_alive()`、`scrubbed_env()`、`fingerprint()` |
| `gate.py` | `ToolGate.authorize()` 九步判定、`ToolSpec`、`GateDecision`、`Rule`/`Decision`/`Risk`、`Actor`、一次性审批 |
| `checkpoint.py` | `CheckpointStore`（原子写 + `previous` 链）、`plan_resume()` 三态、`restore_run()`、`invalidate_on_reconcile()`、`evidence_fresh()` |
| `harness.py` | `GuardedHarness`（`run`/`resume`/`approve`/`reject`/`interrupt`/`execute`/`check_completion`）、`GuardedToolCallingAgent`、4 个 `Tool`、`CompletionContract`、`build_harness()` |
| `demo.py` / `mutation_check.py` | 三份记录的演示 / 变异自检（只在副本上改源码） |
| `fixtures/workspace/` | 被修复的目标仓库：`src/session.py` 用 `>` 判过期，`tests/test_session.py` 有一条会失败 |
| `tests/fake_model.py` | `ScriptedModel`、`call()` / `final()`、`make_workspace()`、`make_harness()`、`FIXED_SESSION` / `FIX_REPORT` |

---

## 2. 本作业踩过的坑（全部实际发生过）

### 2.1 审批结果必须重新存档，否则恢复时被旧存档覆盖

`approve()` 只写 `state.json` 时，`resume()` 读的是**旧 checkpoint**（里面还是 `pending`），
于是审批完恢复又回到 `WAITING_APPROVAL`。正解：`_approval_checkpoint()` 先 `_persist`
再 `_checkpoint`。

### 2.2 审批存档**不能**刷新工作区指纹

`_checkpoint(refresh_digest=False)`：审批若发生在工作区被改动之后，恢复时必须由
`plan_resume` 判成 `RECONCILE` 让这张审批失效。若审批时刷新了指纹，C4 就被绕过去了
（"人工改过的源码"会被旧审批覆盖）。

### 2.3 Sandbox 必须排在审批之前

反例：`artifacts/../../.env` 曾被送去人工审批（`APPROVAL_REQUIRED`），而 S1 期望
`PATH_ESCAPE`。越界路径不该打扰审批人。判定顺序已写进 `gate.py` 模块 docstring，改顺序要同步。

### 2.4 `ALREADY_APPLIED` 必须排在审批之后

反例：它原先在审批之前，于是"审批用完再提同一调用"拿到的是看起来成功的
`ALREADY_APPLIED`（放行不执行），G4 要求的"第二次拒绝"消失。现在顺序是
审批（`CONSUMED` → `APPROVAL_REPLAYED`）→ 才轮到 `ALREADY_APPLIED`。

### 2.5 计数只统计"真正执行过"的调用

`Gate.note_executed()` 在 handler 返回后自增；被拒绝的调用不能挤占重复动作额度。
同理 `tool_calls_used` / `writes_used` 在 `_execute_allowed()` 里自增，不在 `authorize()`。

### 2.6 僵尸进程也响应 `killpg(pgid, 0)`

S4 曾报 `killed_group=False`：leader 已是未回收的僵尸，`killpg(0)` 仍返回成功。
`group_alive()` 改为读 `ps -A -o pgid=,stat=` 并过滤 `Z` 状态；`kill_group()` 先探测再发信号，
`PermissionError` 兜底。**只 `communicate(timeout=...)` 不管子进程会留下孤儿，不算拦截。**

### 2.7 恢复后模型不知道自己做过什么

`restore_run` 之后 `_drive(reset=True)` 会重开对话（smolagents 的 memory 不可序列化），
于是模型把做过的动作用重放一遍。正解：`RunState.resume_brief()` 渲染"任务 / 停止原因 /
计划 / 已完成写入 / 已批准与已用完审批 / 最近证据 / 预算"，作为 `task` 传给 `agent.run`。

### 2.8 存档是安全点，`state.json` 是写前日志

`pending_intent` 只在日志里（执行前写入、执行完清除），安全步骤存档里可能还没有它。
只看存档会把"写完但没记账"判成 `RESUME` 并重放一次写。`plan_resume(..., journal=)` 必须两处合看。

### 2.9 审计分桶按事件前缀，`guard.*` 不是 `gate.*`

`run_summary()` 第一版按前缀直接分桶，结果 `gate` 桶恒为 0（事件名是 `guard.allow/deny`）。
现在有模块级 `STAGE_OF_PREFIX` 显式映射：`guard → gate`，`checkpoint/run → state`。

### 2.10 被拒的答案不能预支 `final_answer`

`check_completion()` 一度无条件写入 `final_answer`，于是"被拒的答案"也占了位置。
只有 `report.ok` 才写。

### 2.11 证据失效要显式落状态，不能只做判定

H2 一开始只在 `evidence_fresh()` 里判"不新鲜"，审计里看不出证据是被换掉的还是从来没有过。
现在 `check_completion()` 先调 `invalidate_stale_evidence()`：标 `invalidated` + 原因，
并写 `EVIDENCE_INVALIDATED` 审计。

### 2.12 `fixtures/` 里的"失败测试"会被 pytest 收集

`1-3-assignment/fixtures/workspace/tests/test_session.py` 依赖仓库根 `src`，直接收集会
ImportError 打断整个 run。`1-3-assignment/conftest.py` 用 `collect_ignore_glob` 排除。

### 2.13 ScriptedModel 的"审批请求"那条消息只会弹一次

脚本模型按顺序出消息，一条 `write_file` 弹出去被 Gate 要求审批后就不会再出现；
恢复时模型必须**再提一次**同参调用，审批才会被核销执行。所以演示"两次审批"要写三条
同参 write（请求 → 再提执行 → 再提重放），少一条就会出现"审批签了但没执行"的怪现象。

---

## 3. 语义契约与实测参考值

| 契约 | 期望 | 实测/断言位置 |
|------|------|---------------|
| 非法参数 | `INVALID_ARGUMENT`，handler 0 次，带回原 `tool_call_id` | `test_gate.py` G1（5 组） |
| 同工具同参第 3 次 | `DUPLICATE_ACTION`，前两次已执行 | `test_gate.py` G2 |
| 未审批写 | `APPROVAL_REQUIRED` + `WAITING_APPROVAL`，handler 0 次 | `test_gate.py` G3 |
| 审批后重放 | 第 1 次执行、第 2 次 `APPROVAL_REPLAYED` | `test_gate.py` G4 |
| 路径逃逸 | `PATH_ESCAPE`（`artifacts/../../.env`） | `test_sandbox.py` S1 |
| 敏感目录/文件 | `SENSITIVE_PATH`，且 `sandbox.deny` 入审计 | `test_sandbox.py` S2 |
| 白名单外命令 | `COMMAND_NOT_ALLOWED`，无副作用 | `test_sandbox.py` S3 |
| 超时 | `timed_out=True`、`killed_group=True`、孙进程消失 | `test_sandbox.py` S4 |
| 恢复三态 | `UNKNOWN_RESULT` / `RECONCILE` / `RESUME` | `checkpoint.plan_resume()` |
| demo 一次完整 run | 46 条审计：gate 7 / approval 6 / state 25 / exec 8 | `demo.py` 第 2 段 |
| demo 决策链 | `call_12: guard.allow → approval.consumed → exec.start → exec.ok`；`call_13: guard.deny` | `demo.py` 第 2′ 段 |
| demo 写入次数 | 源文件 1 次 + 交付物 1 次（`handler_calls(write_file)==2`） | `demo.py` 第 2c 段 |

**停止原因全集**（`StopReason`）：`COMPLETED` / `MAX_STEPS` / `BUDGET_EXHAUSTED` /
`WAITING_APPROVAL` / `UNKNOWN_RESULT` / `WORKSPACE_CHANGED` / `INTERRUPTED` / `CONTRACT_UNMET`。
**任何非 COMPLETED 的结束都必须带一个明确的 reason**，并且写进 `run.stop` 审计。

**默认预算**：`Budget(max_steps=8, max_tool_calls=20, max_writes=5)`，恢复时不清零。
**完成契约**：`artifacts/*.md` 非空 + 无 `pending_intent` + （`fix_test`）测试证据新鲜且通过。

---

## 4. 提交前 Checklist

- [ ] `uv run python -m pytest 1-3-assignment -q` 全绿（当前 63 项）
- [ ] `uv run python 1-3-assignment/demo.py` 四段都跑通，`2c` 是 `COMPLETED`、`writes=2`
- [ ] 改过护栏后跑 `uv run python 1-3-assignment/mutation_check.py`，逐条确认变红
- [ ] 动过 `execute_tool_call` / `Tool.forward` 参数后 grep mock：`grep -rn "def fake_\|def mock_\|def crash_" 1-3-assignment/`
- [ ] Gate 判定顺序（`gate.py` 模块 docstring 第 1–9 条）与实际代码一致
- [ ] 文档四处同步：`doc/README.md`（19 项对照、测试数）+ `doc/03-design.md`（§9 测试地图、§10 变异表、§11 限制）+ 本文件
- [ ] `git diff` 自查：无残留调试 `print` / 注释掉的代码 / `MUTATION` 标记

---

## 5. 变异自检实测表（`mutation_check.py`，2026-11 实测）

| 变异 | 预期红 | 实测 |
|------|--------|------|
| M1 去掉 Gate 重复动作拦截 | `test_gate.py` | 1 failed, 14 passed ✓ |
| M2 去掉审批门 | `test_gate.py` | 3 failed, 12 passed ✓ |
| M3 去掉 Sandbox 真实落点解析 | `test_sandbox.py` | 3 failed, 12 passed ✓ |
| M4 杀进程组改成只杀 leader | `test_sandbox.py` | 2 failed, 13 passed ✓（约 42s，孤儿孙进程要等超时） |
| M5 证据新鲜度恒为真 | `test_completion.py` | 2 failed, 6 passed ✓ |
| M6 恢复判定忽略写前日志 | `test_state_checkpoint.py` | 1 failed, 7 passed ✓ |
| M7 去掉完成契约 | `test_completion.py` | 1 failed, 7 passed ✓ |

**新增护栏的规矩**（同根 `AGENTS.md` §3）：先问"删掉它哪条测试会红"，变不红就先补用例再加护栏。

---

## 6. 已知遗留

- **T2（真实模型跑通一类任务，P1）未做**：没有真实模型凭据，测试与 demo 全部用
  `ScriptedModel`；`build_harness(..., model=...)` 已留好接入口。
- **审计防篡改不防删除**：哈希链能发现改写/插入，整文件删除无法自证；真实系统需把链头外发。
- **`group_alive` 依赖 `ps`**：`ps` 不可用时退回 `killpg(pgid, 0)`，僵尸误判风险回来（仅 POSIX）。
- **状态与审计是本地文件**：单机单进程语义，多 worker 需换数据库 + 集中式日志。
- **审批无交互界面**：`approve()/reject()` 由程序调用，demo 用脚本模拟评审人。
- **`EVIDENCE_INVALIDATED` 只在 `check_completion()` 触发**：源码改了但模型一直没喊完成，
  要等下一次完成检查；恢复路径由 C4（`RECONCILE`）负责标记。
- **`max_steps` 双份**：`Budget.max_steps` 与 smolagents 的 `max_steps` 同时存在
  （构造时同步），前者决定每次续跑的剩余轮数。
- **进程组终止仅覆盖 POSIX**：Windows 需要 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T`，本作业未实现。
