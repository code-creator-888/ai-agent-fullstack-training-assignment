# 作业三：基于 smolagents 的 Guarded Coding Harness

不重写 smolagents，而是在 `ToolCallingAgent` 外面加一层护栏：**模型负责决策，程序负责门禁、
执行边界、状态、审计、恢复与最终验收**。模型可以提任何工具调用，但能不能执行、执行几次、
执行完算不算完成，全部由代码判定。

> 设计细节（判定顺序、恢复三态、审计字段、变异自检）见 [03-design.md](03-design.md)；
> 作业专属命令与踩坑见 [`../AGENTS.md`](../AGENTS.md)。

## 快速开始

```bash
# 全部测试（6 个规定文件，63 项，不依赖真实模型，约 5s）
uv run python -m pytest 1-3-assignment -q

# 单文件
uv run python -m pytest 1-3-assignment/tests/test_gate.py -q

# 四段演示：门禁 / 完整运行 / 崩溃恢复 / 现场变更（约 3s）
uv run python 1-3-assignment/demo.py
uv run python 1-3-assignment/demo.py --out /tmp/guarded-harness   # 保留现场，便于翻看审计与存档

# 变异自检：删护栏后对应测试必须变红（约 48s，M4 会真留一个 30s 的孤儿孙进程）
uv run python 1-3-assignment/mutation_check.py
```

> 命令在**仓库根目录**执行即可。`tests/conftest.py` 把作业目录加入 `sys.path`，
> `1-3-assignment/conftest.py` 把 `fixtures/` 排除在收集之外（它是被测素材，不是用例）。
> 不要用裸 `pytest`（venv 里没有 pytest 控制台脚本，会报 `Failed to spawn: pytest`）。
> 测试数量一变，同步更新本文件、`03-design.md` §9 与 `../AGENTS.md`。

## 交付物

| # | 交付物 | 文件 | 一句话说明 |
|---|--------|------|-----------|
| 1 | `gate.py` | `gate.py` | 所有 Tool Call 的唯一入口；拒绝不进入 handler，返回结构化错误 + 原 tool_call_id |
| 2 | `sandbox.py` | `sandbox.py` | 路径真实落点、敏感目录、写前缀、命令白名单、超时杀进程组、env 白名单、输出截断 |
| 3 | `state_store.py` | `state_store.py` | Run / 计划 / 步骤 / 证据 / 预算 / 审批 / 停止原因，停机后可读 |
| 4 | `checkpoint.py` | `checkpoint.py` | 安全步骤边界原子存档 + 恢复三态（RESUME / RECONCILE / UNKNOWN_RESULT） |
| 5 | `audit.py` | `audit.py` | append-only + 哈希链，可按 run_id / tool_call_id 还原决策链 |
| 6 | `harness.py` | `harness.py` | 装配：唯一运行入口、唯一执行路径、完成契约 |
| 7 | `tests/` | `tests/`（6 文件 + Fake Model） | 63 项，`pytest -q` 全绿，不依赖真实模型 |
| 8 | 运行 / 审计 / 恢复记录 | `demo.py` | 四段演示，输出三份记录 |

## 验收对照（19 项）

| 编号 | 要求 | 落地 | 测试 |
|------|------|------|------|
| G1 | 参数错 handler 0 次（P0） | `Rule.SCHEMA` → `INVALID_ARGUMENT` | `test_gate.py::test_g1_invalid_arguments_never_reach_handler`（5 组）、`test_g1_structured_error_keeps_original_tool_call_id` |
| G2 | 同工具同参第三次拦截（P0） | `Rule.DUPLICATE_ACTION`，只统计执行过的调用 | `test_gate.py::test_g2_third_identical_call_is_blocked`、`test_g2_denied_calls_do_not_count_as_executed` |
| G3 | 未审批写 → WAITING_APPROVAL（P0） | `Decision.CONFIRM` + `ApprovalRequired`，handler 0 次 | `test_gate.py::test_g3_unapproved_write_stops_run_before_handler` |
| G4 | 审批后重复执行第二次拒绝（P0） | 审批一次性核销，`CONSUMED` 后再来即 `APPROVAL_REPLAYED` | `test_gate.py::test_g4_approved_action_runs_once_then_replay_is_denied`、`test_g4_denied_approval_blocks_the_action` |
| S1 | `artifacts/../../.env` 逃逸被拒（P0） | `realpath` 后判归属 → `PATH_ESCAPE` | `test_sandbox.py::test_s1_relative_escape_is_rejected`、`test_s1_escape_never_reaches_handler`、`test_s1_absolute_path_and_write_prefix` |
| S2 | 软链接 / 敏感目录真实落点校验 + 审计（P1） | 解析后逐段查敏感名，`sandbox.deny` 留痕 | `test_sandbox.py::test_s2_symlink_out_of_workspace_is_rejected`、`test_s2_sensitive_directory_is_rejected_and_audited` |
| S3 | 配置外命令不执行（P0） | 命令白名单（`bash`/`sh`/`rm` 不在内）+ 测试目标必须在 `tests/` | `test_sandbox.py::test_s3_commands_outside_allowlist_do_not_run`（4 组）、`test_s3_blocked_command_leaves_no_side_effect`、`test_s3_test_target_must_live_under_tests`、`test_s3_run_test_through_harness_rejects_foreign_target` |
| S4 | 超时 / 取消进程组真实终止（P1） | `start_new_session` + `killpg` + `ps` 过滤僵尸后复查 | `test_sandbox.py::test_s4_timeout_kills_the_whole_process_group`、`test_s4_cancel_all_kills_running_groups`、`test_s4_environment_is_scrubbed` |
| C1 | 每安全步骤存档含 run/step/计划/证据/预算/待审批（P0） | 每个 action step 与每次审批变更各存一份，带 `previous` 链 | `test_state_checkpoint.py::test_c1_every_safe_step_has_a_full_checkpoint`、`test_c1_checkpoint_history_covers_each_boundary`、`test_c1_state_is_readable_after_stop` |
| C2 | 写完未存 → UNKNOWN_RESULT 禁止重放（P0） | 写前日志 `pending_intent` + `plan_resume(journal=)` | `test_state_checkpoint.py::test_c2_crash_after_write_lands_in_unknown_result`、`test_c2_plan_resume_reads_the_journal_intent` |
| C3 | 换进程恢复不重复写入且计数不清零（P0） | `restore_run` 还原预算；一次性审批与 `ALREADY_APPLIED` 共同兜住重复写 | `test_state_checkpoint.py::test_c3_resume_in_new_process_does_not_replay_writes` |
| C4 | 恢复时工作区已变 → 旧证据旧审批失效（P0） | `RECONCILE` → 证据 `invalidated`、审批 `DENIED` | `test_state_checkpoint.py::test_c4_workspace_change_invalidates_evidence_and_approval`、`test_c4_invalidation_is_visible_in_audit` |
| A1 | 审计含 rule / decision / actor / toolCallId（P0） | 每行都有；磁盘同时写 `toolCallId` 别名 | `test_audit.py::test_a1_*`（4 项） |
| A2 | 能关联 Gate / Sandbox / State / Approval / 执行结果（P1） | `decision_chain()` + `run_summary()` 五阶段分桶 | `test_audit.py::test_a2_run_summary_covers_every_stage`、`test_a2_summary_links_a_denial_to_its_tool_call`、`test_audit_is_append_only`、`test_audit_hash_chain_detects_tampering` |
| H1 | 无交付物时 final answer 被拒（P0） | 完成契约不达标 → 拒绝且**不写** `final_answer` | `test_completion.py::test_h1_*`（4 项） |
| H2 | 测试通过后改源码旧证据失效（P0） | 证据绑定 `source_digest`，检查时显式 `invalidated` | `test_completion.py::test_h2_*`（4 项） |
| H3 | 达上限以明确 StopReason 停止（P0） | `StopReason` 枚举 + `run.stop` 审计 | `test_harness_loop.py::test_h3_*`（3 项） |
| T1 | 所有 P0 有确定性测试可重复通过（P0） | Fake Model 脚本化，无网络无时钟依赖 | `test_harness_loop.py::test_t1_same_script_gives_same_step_sequence`、`test_t1_completion_run_is_reproducible` |
| T2 | 真实模型跑通一类任务（P1） | **未做**（见下方"已知限制"）：装配已就绪，接真实模型只需换 `model=` | — |

## 三份记录（`demo.py`）

| 记录 | demo 输出 | 落盘位置 |
|------|-----------|----------|
| 完整运行记录 | 第 2 段的 `2a / 2b / 2c`：状态、停止原因、逐步决策、handler 进入次数、预算 | `<现场>/flow/data/state/run_*.json` |
| 审计记录 | 第 2′ 段逐条输出 + 阶段汇总 + 单次调用决策链（哈希链校验通过） | `<现场>/flow/data/audit.jsonl` |
| Checkpoint 恢复记录 | 第 2″ 段（存档序列与存档内容）、第 3 段（崩溃 → `UNKNOWN_RESULT`）、第 4 段（`WORKSPACE_CHANGED`） | `<现场>/flow/data/checkpoints/` |

一次完整流程的实际样子（`demo.py` 输出摘要）：

```
2a  run      → WAITING_APPROVAL   write_file 被 Gate 要求审批，src/session.py 未改，handler_calls(write_file)=0
2b  resume   → WAITING_APPROVAL   同一条写被批准后执行 1 次；再提一次 → APPROVAL_REPLAYED；写 artifacts 又要审批
2c  resume   → COMPLETED          run_test 通过、交付物存在、证据对应当前源码 → final_answer 落定
```

## 目录结构

```
1-3-assignment/
├── audit.py  state_store.py  sandbox.py  gate.py  checkpoint.py  harness.py
├── demo.py                 四段演示
├── mutation_check.py       变异自检（在副本上改，不动仓库源码）
├── conftest.py             把 fixtures/ 排除在 pytest 收集之外
├── fixtures/workspace/     被修复的目标仓库（is_expired 用 > 判严格大于）
├── tests/                  conftest.py + fake_model.py + 6 个规定测试文件
└── doc/                    03-design.md + 本文件
```

## 已知限制

- **T2 未跑真实模型**：全部测试与演示都用脚本模型，不需要 API Key；接真实模型只需把
  `build_harness(..., model=...)` 换成 smolagents 的模型实现。
- **审计防篡改不防删除**：哈希链能发现改写与插入，整文件删除无法自证。
- **`group_alive` 依赖 `ps`**：非 POSIX 环境退回 `killpg(pgid, 0)`，僵尸误判风险回来。
- **文件型状态与审计**：单机单进程语义，多 worker 需换数据库与集中式日志。
- **审批无交互界面**：`approve()/reject()` 由程序调用，demo 里用脚本模拟评审人。
- **`EVIDENCE_INVALIDATED` 在完成检查时触发**：源码改了但模型一直没喊完成，要等下一次
  `check_completion()`（恢复路径由 C4 负责标记）。

完整清单见 [03-design.md](03-design.md) §11。
