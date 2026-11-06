# 作业三设计：基于 smolagents 的 Guarded Coding Harness

目标：**不重写 smolagents**，在 `ToolCallingAgent` 外面加一层护栏，让"模型负责决策、程序负责
门禁 / 执行边界 / 状态 / 审计 / 恢复 / 验收"。模型可以提任何工具调用，但**能不能执行、执行几次、
执行完算不算完成**，全部由代码判定。

> 运行方式与验收对照见 [README.md](README.md)；作业专属命令、踩坑与变异自检见
> [`../AGENTS.md`](../AGENTS.md)。

---

## 1. 模块地图与依赖方向

| 文件 | 职责 | 关键对象 |
|------|------|----------|
| `audit.py` | append-only 审计账本，哈希链可证伪，可按 run / tool_call 还原决策链 | `AuditLog`、`AuditRecord`、`AuditEvent`、`AuditTampered` |
| `state_store.py` | 业务状态的单一事实源：Run / 计划 / 步骤 / 证据 / 预算 / 审批 / 停止原因 | `RunState`、`StateStore`、`Budget`、`Evidence`、`ApprovalRequest`、`PendingIntent` |
| `sandbox.py` | 执行边界：路径真实落点、敏感目录、写前缀、命令白名单、超时杀进程组、env 白名单、输出截断 | `Sandbox`、`SandboxConfig`、`SandboxViolation`、`CommandResult` |
| `gate.py` | **所有 Tool Call 的唯一入口**：参数 / 权限 / 重复动作 / 沙箱 / 审批，拒绝不进入 handler | `ToolGate`、`ToolSpec`、`GateDecision`、`Rule`、`Actor` |
| `checkpoint.py` | 安全步骤边界的原子存档与恢复三态判定 | `CheckpointStore`、`Checkpoint`、`plan_resume`、`restore_run`、`ResumeStatus` |
| `harness.py` | 装配：唯一的运行入口、唯一的工具执行路径、完成契约 | `GuardedHarness`、`GuardedToolCallingAgent`、`CompletionContract`、`build_harness` |
| `demo.py` | 四段演示，产出"完整运行 / 审计 / Checkpoint 恢复"三份记录 | — |
| `fixtures/workspace/` | 被修复的目标仓库（`is_expired` 用 `>` 判严格大于，是一条会失败的测试） | — |
| `tests/` | 6 个规定测试文件 + Fake Model（63 项） | `fake_model.py`、`conftest.py` |
| `mutation_check.py` | 变异自检：删护栏后对应测试必须变红 | — |

依赖方向是单向的：`sandbox` → `state_store` → `audit` → `gate` → `checkpoint` → `harness`。
`gate` 不知道 `harness` 的存在，`sandbox` 不知道审批的存在，业务规则不下沉到 handler。

---

## 2. 一次工具调用的完整路径

```
ScriptedModel / 真实模型
   │  ChatMessage(tool_calls=[...])
   ▼
GuardedToolCallingAgent.process_tool_calls      只做 tool_call_id 映射（不改执行语义）
   ▼
GuardedToolCallingAgent.execute_tool_call       唯一 choke point
   │   harness.execute(ToolCall(id, name, args))
   ▼
ToolGate.authorize                              只看"该不该"
   ├─ deny / confirm ──► 结构化 JSON + 原 tool_call_id 回给模型；handler 0 次
   └─ allow
        ▼
   SandboxedTool.forward                      只看"能不能"（真实副作用只在这里发生）
        ▼
   RunState（步骤 / 证据 / 预算 / 已完成写入） + Checkpoint + Audit
   ▼
完成契约（final_answer_checks）── 不达标 ──► raise AgentError，模型继续下一轮
```

为什么只覆写 `execute_tool_call`：smolagents 的 `process_tool_calls` 里有"工具不存在"、
"参数解析失败"等分支，但它拿不到 `harness`，也不该由子类重写。**唯一的执行入口**由
`execute_tool_call` 保证；`process_tool_calls` 只补一件框架会丢的信息：
`execute_tool_call` 只收到 name + arguments，**原 tool_call_id 会丢**，而验收要求错误与审计
都带回它（A1）。做法是按"工具名 + 参数摘要"暂存 id，执行时取回。

---

## 3. Gate：判定顺序与错误码

deny-first，前面的一律优先于后面的（顺序本身是契约，改动会影响错误码与审计的因果顺序）：

| # | 规则 | 错误码 | 说明 |
|---|------|--------|------|
| 1 | `RUN_STOPPED` | `RUN_STOPPED` | 运行已终止（STOPPED / COMPLETED），任何调用都不再执行 |
| 2 | `UNKNOWN_TOOL` | `UNKNOWN_TOOL` | 未注册工具 |
| 3 | `BUDGET_EXHAUSTED` | `BUDGET_EXHAUSTED` | 轮数 / 调用数 / 写入数超预算 |
| 4 | `SCHEMA` | `INVALID_ARGUMENT` | Pydantic 校验失败（`extra="forbid"` 防注入） |
| 5 | `PERMISSION` | `PERMISSION_DENIED` | 角色没有对应风险等级的权限 |
| 6 | `DUPLICATE_ACTION` | `DUPLICATE_ACTION` | 同工具同参数第三份调用（前两次已放行，执行前拦截） |
| 7 | `SANDBOX` | `PATH_ESCAPE` / `ABSOLUTE_PATH` / `EMPTY_PATH` / `SENSITIVE_PATH` / `WRITE_OUTSIDE_ALLOWED` / `COMMAND_NOT_ALLOWED` / `TEST_TARGET_INVALID` | 越界路径与白名单外命令**不送人工审批** |
| 8 | `APPROVAL` | `APPROVAL_REQUIRED` / `APPROVAL_REPLAYED` / `APPROVAL_DENIED` | 高风险写一次性审批；已核销再出现即重放 |
| 8.5 | — | `ALREADY_APPLIED` | 恢复运行时已完成写入不重复执行（放行但不执行，仅在没有审批记录时可达） |
| 9 | `NONE` | `OK` | 放行 |

三处顺序陷阱（都是实测踩出来的）：

- **Sandbox 必须在审批之前**：越界路径不该拿去打扰人工审批。反例：`artifacts/../../.env`
  曾被送去审批（`APPROVAL_REQUIRED`），而 S1 期望的是 `PATH_ESCAPE`。
- **审批必须在"已完成写入"之前**：否则"审批用完再提同一调用"会得到看起来成功的
  `ALREADY_APPLIED`，G4 要求的"第二次拒绝"就消失了。
- **重复动作计数只统计真正执行过的调用**：`Gate.note_executed()` 在 handler 返回后才自增，
  被拒绝的调用不能挤占额度。

被拒绝的调用一律返回结构化 JSON（`ok/code/message/tool_call_id/detail`），回到模型
上下文里作为 observation，循环继续——**拒绝不是异常，是给模型的反馈**。

---

## 4. Sandbox：三条容易做成假护栏的边界

| 边界 | 做法 | 对应验收 |
|------|------|----------|
| 路径 | 先 `Path.resolve()` 拿**真实落点**，再判是否在工作区内；`..` 与软链接在这一步暴露 | S1、S2 |
| 敏感目录 | 真实落点的任一路径段命中 `.git` / `.env` / `.ssh` / `.aws` / `node_modules`，或文件名是 `.env` / `*.pem` | S2 |
| 写前缀 | 只允许 `src/`、`tests/`、`artifacts/` | S1 |
| 命令 | 不是"过滤危险字符"，而是**白名单**：`allowed_executables = {python, python3, pytest}`，`bash`/`sh`/`rm` 本身不在清单 | S3 |
| 测试目标 | 由可信代码拼装 `[sys.executable, "-m", "pytest", <tests/ 下的 .py>, "-q"]`，模型只能给路径 | S3 |
| 超时 | `Popen(start_new_session=True)` 建独立进程组；超时 `os.killpg` 整组杀，并确认组已空 | S4 |
| 环境变量 | 白名单 `PATH/HOME/LANG/LC_ALL/TERM`，不把宿主密钥透给子进程 | S4 |
| 输出 | 截断到 `max_output_bytes`（默认 8000）并标注原始字节数 | — |

`group_alive()` 不能用 `killpg(pgid, 0)` 判定：**僵尸进程也响应信号 0**，会把"杀干净了"
误报成"还在跑"（S4 曾因此失败）。实现改为读 `ps -A -o pgid=,stat=`，过滤 `Z` 状态；
`ps` 不可用时才退回朴素探测。

---

## 5. 状态与恢复：存档是安全点，state.json 是写前日志

`RunState` 保存的是**业务事实**，不是对话过程（对话对象不可序列化，也不该用来恢复）：

| 字段 | 作用 |
|------|------|
| `run_id` / `task` / `task_kind` / `plan` | 一次运行的身份与计划 |
| `steps: list[StepRecord]` | 每一步的 tool / tool_call_id / decision / code / ok / 耗时 |
| `evidence: list[Evidence]` | 一次验证的结论 + **验证的是哪份源码**（`source_digest`）+ `invalidated` |
| `budget: Budget` | 轮数 / 调用数 / 写入数，**恢复时不清零**（C3） |
| `approvals: list[ApprovalRequest]` | 一次性审批：pending → approved → consumed / denied |
| `pending_intent: PendingIntent` | **执行前**落盘的写入意图，结果落盘后清除（C2 的唯一依据） |
| `completed_writes: dict[digest, target]` | 已完成写入，恢复时不重复写 |
| `workspace_digest` | 上次存档时的工作区指纹（C4） |
| `stop_reason` / `stop_detail` / `final_answer` / `artifacts` | 结束时的现场 |

两条写入路径，语义不同：

- `StateStore.save()` → `state.json`：**写前日志**。写入意图在执行**之前**落盘，执行完再清除。
- `CheckpointStore.save()` → `checkpoints/*.json`：**安全恢复点**。每个 action step 之后、
  每次审批结果变化之后各存一份，带 `previous` 形成链。

所以恢复判定必须**两处合看**：

```python
plan = plan_resume(checkpoint, current_digest=fingerprint(), journal=state_store.load(run_id))
```

只读存档会得出"什么都没写"的错误结论，于是把一次"结果未知"的写入重放一遍——这正是 C2 要防的事。

| 判定 | 条件 | 停止原因 | 落地动作 |
|------|------|----------|----------|
| `UNKNOWN_RESULT` | 存档或日志里有 `pending_intent` | `UNKNOWN_RESULT` | 禁止自动重放，停机等人工核对 |
| `RECONCILE` | 无意图，但 `checkpoint.workspace_digest != 当前指纹` | `WORKSPACE_CHANGED` | 证据 `invalidated`、待定/已批审批 `DENIED`，停机 |
| `RESUME` | 现场一致 | — | 还原预算计数，继续 |

`restore_run()` 会把 `status` 置回 `RUNNING`、`stop_reason` 清空——否则恢复后任何调用都会被
第 1 条规则（`RUN_STOPPED`）拦下。

恢复时 `reset=True` 重开对话（memory 不可序列化），因此由 `RunState.resume_brief()` 把
"任务 / 停止原因 / 计划 / 已完成的写入 / 已批准与已用完的审批 / 最近证据 / 预算"渲染成文本
交给模型。不给它这份摘要，模型只会把做过的动作重放一遍。

---

## 6. 审批：一次性、绑定参数、可恢复

- 绑定：`(tool_name, argument_digest)`，`open_approval()` 对同一组只开一张单。
- 生命周期：`pending`（Gate 判 `CONFIRM` 并停机）→ `approved`（人工）→ `consumed`（执行时核销）。
- 重放：同一调用在审批被 `consumed` 后再次出现 → `APPROVAL_REPLAYED`（G4）。
- 恢复：`approve()/reject()` 之后必须**重新存档**，否则恢复时会被旧存档覆盖成"未审批"。
  这里刻意**不刷新工作区指纹**：审批若发生在工作区被改动之后，恢复时必须由 `plan_resume`
  判成 `RECONCILE` 让这张审批失效，而不是拿新指纹把它"洗白"。

---

## 7. 审计：可证伪、可还原

一行一条 JSON，文件以 `O_APPEND` 打开，进程崩溃也不会截断历史；每行带 `prev_hash` 与
`hash`，`verify()` 一旦发现断链即抛 `AuditTampered`。

字段（对应验收表 A1）：`seq` / `ts` / `run_id` / `event` / `actor` / `rule` / `decision` /
`code` / `tool_name` / `tool_call_id`（落盘同时写 `toolCallId` 别名）/ `digest` / `detail`。

| 事件 | 阶段分桶 | 何时写 |
|------|----------|--------|
| `guard.allow` / `guard.deny` | gate | 每次 Gate 判定 |
| `sandbox.deny` | sandbox | 沙箱拒绝（比 guard.deny 更早、更具体） |
| `approval.requested` / `granted` / `denied` / `consumed` | approval | 审批单的生命周期 |
| `exec.start` / `exec.ok` / `exec.error` | exec | handler 执行前后 |
| `checkpoint.saved` / `checkpoint.loaded` | state | 存档与恢复判定 |
| `state.changed` / `run.stop` | state | 状态变更（含 `RUN_STARTED`、`EVIDENCE_INVALIDATED`、`COMPLETION_REJECTED`）与停机 |

`decision_chain(run_id, tool_call_id)` 按 `seq` 返回这条调用的完整因果链，例如：

```
call_12: guard.allow → approval.consumed → exec.start → exec.ok
call_13: guard.deny                       （APPROVAL_REPLAYED）
call_11: guard.deny → approval.requested  （APPROVAL_REQUIRED）
```

`run_summary()` 按阶段分桶统计，并给出 `denied` / `executed` 的 tool_call 列表
（同一调用可能既 `sandbox.deny` 又 `guard.deny`，汇总时按 `dict.fromkeys` 去重）。

---

## 8. 完成契约：模型说"做完了"不算数

`CompletionContract` 三条，任何一条不满足就拒绝：

1. `artifacts/*.md` 里至少有一个**非空**文件（"创建了但内容为空"不算交付）；
2. 没有未落定的写入意图（`pending_intent is None`）；
3. `fix_test` 类任务要求存在**新鲜**的测试证据：`not invalidated` 且
   `source_digest == 当前工作区指纹`，且 `passed`。

被拒绝时：审计记 `COMPLETION_REJECTED`（带原因列表），**不写 `final_answer`**，
`AgentError` 让模型继续下一轮。只有通过契约的答案才会被记成 `final_answer`（H1）。

**H2 的落地**：`check_completion()` 开头先调 `invalidate_stale_evidence()`——源码一改，
此前证据立即标 `invalidated=True`（原因 `workspace-changed`）并写 `EVIDENCE_INVALIDATED`
审计。只是"判定不新鲜"而不写进状态的话，审计里就看不出证据是被换掉的还是从来没有过。

---

## 9. 测试地图（6 文件 63 项，不依赖真实模型）

| 文件 | 项数 | 覆盖验收 |
|------|------|----------|
| `tests/test_gate.py` | 15 | G1 参数非法（5 组）handler 0 次、错误带回原 tool_call_id、拒绝回传模型；G2 第三次拦截且被拒调用不计数；G3 未审批写停机且 handler 0；G4 审批后重放拒绝、被拒后恢复仍拒绝；未知工具、权限、预算、已停机 |
| `tests/test_sandbox.py` | 15 | S1 `..` 逃逸 / 绝对路径 / 写前缀，且工作区外 `.env` 未被改；S2 软链接、`.git` 敏感目录、`sandbox.deny` 审计；S3 `bash`/`rm`/`sh`/空命令、`touch` 无副作用、测试目标必须在 `tests/`；S4 超时杀整组（含孙进程 pid 复查）、`cancel_all`、env 清洗 |
| `tests/test_state_checkpoint.py` | 8 | C1 每步存档字段完整 + 存档链 + 停机后状态可读；C2 崩在"写完没记账"窗口 → `UNKNOWN_RESULT` 且 handler 0、`plan_resume` 必须看日志；C3 换进程恢复不重放、预算累加；C4 工作区变更 → 证据失效 + 审批 `DENIED` + 审计可见 |
| `tests/test_audit.py` | 9 | A1 每条记录都有 rule/decision/actor/toolCallId、磁盘字段名、决策链完整、规则名正确；A2 五阶段分桶、拒绝关联到 tool_call；append-only、哈希链篡改检测、重开保序 |
| `tests/test_harness_loop.py` | 8 | 唯一入口（agent 只认 harness 的工具集）、每次执行都有审计、未知工具后循环继续；H3 预算耗尽 / 停机原因入审计 / `WAITING_APPROVAL`；T1 两次运行逐项一致（含完整流程） |
| `tests/test_completion.py` | 8 | H1 无交付物被拒且不写 `final_answer`、空文件不算、正常通过、有未落定意图时阻断；H2 改源码后旧证据失效、重跑恢复新鲜、三段式（失败→改源码→重跑）、审批不刷新证据 |

Fake Model 只替换"模型"这一层，真实的 `ToolCallingAgent` 循环、Gate、Sandbox、handler 全部照跑：

```python
ScriptedModel → GuardedToolCallingAgent → Gate → Sandbox → handler
```

`ScriptedModel` 还保留每一轮收到的消息，测试因此能断言"模型看到的观察结果里带着结构化错误
和原 tool_call_id"。脚本耗尽会抛 `RuntimeError`，避免流程多走一步却静默通过。

---

## 10. 变异自检（删护栏必须红）

`uv run python 1-3-assignment/mutation_check.py`（在副本上改，不动仓库源码）：

| 变异 | 预期红 | 实测 |
|------|--------|------|
| M1 去掉 Gate 重复动作拦截 | `test_gate.py` | 1 failed, 14 passed ✓ |
| M2 去掉审批门 | `test_gate.py` | 3 failed, 12 passed ✓ |
| M3 去掉 Sandbox 真实落点解析（不 `realpath`） | `test_sandbox.py` | 3 failed, 12 passed ✓ |
| M4 杀进程组改成只杀 leader | `test_sandbox.py` | 2 failed, 13 passed ✓ |
| M5 证据新鲜度恒为真 | `test_completion.py` | 2 failed, 6 passed ✓ |
| M6 恢复判定忽略写前日志 | `test_state_checkpoint.py` | 1 failed, 7 passed ✓ |
| M7 去掉完成契约 | `test_completion.py` | 1 failed, 7 passed ✓ |

M4 那一条会真留一个 30s 的孤儿孙进程，所以它本身要跑 ~42s——这正是"只杀 leader 不算拦截"的证据。

---

## 11. 已知限制

- **没有跑真实模型（T2/P1）**：`demo.py` 与全部测试都用 `ScriptedModel`，不需要 API Key。
  接真实模型只需把 `build_harness(..., model=...)` 换成 smolagents 的 `InferenceClientModel`
  等实现，其余装配不变；真跑一次会因模型自由度出现脚本外的调用，验收项本身不依赖它。
- **审计是"防篡改"不是"防删除"**：哈希链能发现改写与插入，但把整个文件删掉无法自证；
  真实系统需要把链头定期外发（WORM / 远端签名）。
- **`group_alive` 依赖 `ps`**：非 POSIX 环境会退回 `killpg(pgid, 0)`，僵尸误判风险回来。
- **状态与审计都在本地文件**：单机单进程语义，多 worker 需要换数据库与集中式日志。
- **`EVIDENCE_INVALIDATED` 只在完成检查时触发**：源码被改但模型一直没喊完成时，
  证据要等到下一次 `check_completion()` 才被标记（恢复路径由 C4 负责标记）。
- **审批没有交互界面**：`approve()/reject()` 是程序调用，`demo.py` 里由脚本模拟评审人。
- **`max_steps` 双份**：`Budget.max_steps` 与 smolagents 的 `max_steps` 同时存在，
  前者决定 `_drive` 每次续跑的剩余轮数，后者是框架自身的硬上限（构造时同步为预算值）。
