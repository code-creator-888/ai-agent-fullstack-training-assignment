# 05 · Agent 对话轨迹可视化 —— 设计说明

## 1. 目标与验收项

作业要求：展示**一次完整对话**的轨迹，必须包含总运行时长、轮次、每次调用的开始时间 /
持续时长 / 内容摘要；可选展示调用类型、状态、父子关系、错误信息、模型与工具名称。

| 验收项 | 落点 | 证据 |
|--------|------|------|
| 总运行时长 | `Trace.duration_ms` → KPI / 时间轴总计 | 真实样本 59.8s（`run.json.latency_seconds`） |
| 轮次 | `Round` → KPI / 时间轴分组 | 真实样本 8 轮；多 Agent 样本 2 轮 |
| 开始时间 | `Span.start_ms` → 行尾 `+x.xxs`、详情绝对时间 | `llm-1 = 159ms`、`tool = 6034ms` |
| 持续时长 | `Span.duration_ms` → 色块宽度、详情 | `llm-1 = 5872ms`、工具 1~23ms |
| 内容摘要 | `Span.summary/input/output` | 行内摘要 + 详情三块 |
| 调用类型 | `kind` ∈ user/llm/tool/subagent | 四色图标 + 筛选 chip |
| 状态 | `status` ∈ ok/warning/error/aborted/running | 颜色/斜纹/虚线 + 「仅看异常」 |
| 父子调用 | `parent_id` | 缩进、`↳` 标记、详情可点击父调用 |
| 错误信息 | `Span.error` | 红色错误框（真实样本 2 处） |
| 模型/工具名 | `Span.model` / `Span.name` | KPI、详情「类别」、行标题 |

参考形态（作业文档附图，`doc/reference.png`）是「左侧会话 + 顶部 mini 泳道 + 中部调用列表 +
右侧请求详情」。本实现保留这个信息架构，把中部列表换成了按轮分组的瀑布时间轴，
使「开始时间 / 持续时长」可以直接用位置和长度阅读，而不必逐条读文本。

## 2. 总体结构

```text
                 ┌──────────────────────────────┐
 pi events.jsonl │ traceview/pi.py              │
 trace/v1 JSON   │ traceview/generic.py         │──► Trace / Round / Span
 上传的 JSONL    │ traceview/loader.py          │        （trace/v1 归一化）
                 └──────────────────────────────┘
                                │
                 ┌──────────────┴───────────────┐
                 │ traceview/server.py          │
                 │  /api/traces  /api/parse     │──► web/index.html + app.js
                 │  静态资源 + 安全头            │       泳道 / 瀑布 / 详情
                 └──────────────────────────────┘
```

- 解析层只产出 `trace/v1`，前端不做任何时间计算（除了把毫秒换算成显示字符串）。
- 服务层只做发现、缓存、校验与传输，不解释业务字段。
- 前端只消费一份结构，新增数据源（如另一家 Agent 的导出）不需要改 UI。

## 3. 归一化数据模型（`traceview/model.py`）

```text
Trace
├── trace_id / title / agent / workspace / source / started_at
├── duration_ms / status / warnings / stats
├── rounds: Round[]
│   └── index / user / start_ms / end_ms / span_ids
└── spans: Span[]
    ├── id / kind / name / round
    ├── start_ms / duration_ms / end_ms（派生）
    ├── status / parent_id
    ├── summary / input / output / error
    └── model / tokens / cost / attributes
```

`finalize_trace()` 是唯一的收口：

1. 按 `(round, start_ms, kind 优先级)` 排序：同一时刻 **user → llm → subagent → tool → system**，
   保证用户输入在前、工具挂在发起它的模型请求之后。
2. 归一化非法 `kind` / `status`，把负的开始时间和时长夹到 0。
3. 重算每轮 `[start_ms, end_ms]` 与 `span_ids`；轮次用户文本取该轮第一个 user span。
4. 汇总统计：轮次、模型/工具次数、错误/中止数、Token、成本、span 总数。
5. 总时长兜底：
   - `duration_ms <= 0` → 取时间轴跨度；
   - 记录值比时间轴还短 → 取时间轴跨度，并写 warning；
   - 记录值更长（墙钟包含尾部收尾）→ 保留记录值。
6. 状态聚合：有 error → `completed_with_errors`；有 aborted → `aborted`。

## 4. pi 事件的时间还原

pi 的 `events.jsonl` 不直接给每段的 `[start, end]`，需要按字段语义还原：

| 事件 | 字段 | 用法 |
|------|------|------|
| `session` | `timestamp` | 会话起点 `t0` |
| `message_end`（assistant） | `timestamp` | 请求**开始**的绝对毫秒 |
| 同上 | `durationMs` | 请求耗时 |
| `turn_end` | `toolResults[].timestamp` | 工具**结束**的绝对毫秒 |
| 同上 | `toolResults[].durationMs` | 工具耗时 → `start = end - duration` |
| `run.json` | `latency_seconds` | 整段墙钟时长 |

```text
start_ms = timestamp - t0
tool.start_ms = tool.end_ms - tool.durationMs
trace.duration_ms = latency_seconds * 1000   （缺失/偏小时用时间轴跨度）
```

真实样本实测（`login-orders-session`）：

```text
t0               = 1791989522310 ms  (2026-10-14T14:52:02.310Z)
user-1.start     = 145 ms
llm-1.start      = 159 ms            # message.timestamp - t0
llm-1.duration   = 5872 ms
tool(read).start = 6034 ms           # 6037 - 3
tool(read).end   = 6037 ms
时间轴跨度        = 58970 ms
trace.duration   = 59814 ms          # run.json wall clock（末尾收尾 ~844ms 如实保留）
```

**不把空隙抹平**：模型调用之间有 2~5ms 的调度/落盘间隙、结束时还有收尾时间，
这些都应该在图上可见；如果强行首尾相接，会把「调度开销」伪装成「模型耗时」。

## 5. 轮次推断

1. 有 `turn_start`：每次 `turn_start` 开启新一轮（与 pi 的 turn 语义一致）。
2. 没有 `turn_start`（手工切片、其他导出）：每个新的 assistant 消息视为新的一轮。
   实现上在确定 `index` 后同步 `round_index = index`，
   否则多条 assistant 会全部落在第 1 轮——这是开发中真实出现的 bug。
3. 工具 span 的轮次跟随其父模型请求，而不是按事件顺序猜。

## 6. 父子关系

- pi：`message_end` 里的 `toolCall.id` 建 `call_parent[callId] = llmId`；
  `turn_end.toolResults[].toolCallId` 回查父 span，同时得到轮次。
- 通用：直接读 `parent_id`。解析时做三件事：
  - 父不存在 → 降级为顶层，写 warning；
  - `parent_id == id` → 降级为顶层；
  - 沿父链检测环（深度哨兵）→ 降级为顶层。
- 前端 `depthOf()` 计算缩进；详情面板的父调用按钮可跳转，并更新深链。

## 7. 前端渲染

- **总览泳道**：每个 kind 一行，每个 span 一个 `left%/width%` 色块，
  颜色区分类型，异常红色；子 Agent 未记录时显示「未记录」而不是空白。
- **时间轴**：按轮分组；每行 = 图标 + 名称 + 摘要 + 色块 + 时长/相对开始时间。
  行高固定，色块最小宽度 0.05%，毫秒级工具也可见；1×/2×/4× 调整 `--track` 宽度。
- **详情面板**：无选中时显示「对话概览」（起止、总时长、轮次、模型、调用数、Token、成本、
  来源、阅读方法）；选中后显示概览字段、用量、内容摘要、输入/输出/错误、原始 attributes。
- **必填文案**：`index.html` 与 `app.js` 都能检到「总运行时长 / 轮次 / 开始时间 / 持续时长 /
  内容摘要」，由测试守卫。
- **转义**：所有动态文本经 `esc()`；颜色类名由白名单映射，不直接拼用户输入。
- **深链**：`#traceId/spanId`；选中时 `history.replaceState`，刷新后能回到同一调用。
- **XSS/注入边界**：无内联脚本（CSP `script-src 'self'`），导入内容只进入 `textContent` 等价路径。

## 8. HTTP 接口与错误契约

| 方法 | 路径 | 成功 | 失败 |
|------|------|------|------|
| GET | `/api/health` | `{ok, data:{version,samples,readonly}}` | — |
| GET | `/api/traces` | `{ok, data:[summary...]}` | — |
| GET | `/api/traces/<id>` | `{ok, data:Trace}` | 404 JSON |
| POST | `/api/parse` | `{ok, data:Trace}` | 400 / 413 / 500 JSON |
| GET | 静态资源 | 文件字节 + 安全头 | 404 JSON（favicon 204） |

错误体固定为 `{"ok": false, "error": {"message", "status"}}`，
即使上传的是 JSONL 坏行，也不会退化成 HTML 或空响应。

## 9. 安全与隐私

| 风险 | 措施 | 测试 |
|------|------|------|
| 任意文件读取 | 静态路径 `resolve()` 后必须在 `web/` 下；隐藏文件 404 | `test_path_traversal_blocked` |
| 上传过大 | `Content-Length > 8 MiB` 直接 413，不读 body | `test_upload_oversized_is_rejected` |
| 跨站脚本 | CSP、无内联脚本、动态文本 `esc()` | `test_index_page_ships_required_copy`、`test_app_escapes_dynamic_text` |
| 密钥泄漏 | 解析阶段正则 + 敏感字典键脱敏；样本提交前二次清洗 | `test_redact.py`、`test_samples_have_no_local_paths_or_keys` |
| 本机暴露 | 默认 `127.0.0.1`，只读 API | `test_health` 的 `readonly` 标记 |

## 10. 样本准备

`scripts/prepare_sample.py` 从真实 pi 运行目录复制事件并做四件事：

1. 跳过 `message_update`（增量快照，会把文件放大 4 倍以上）；
2. 清空 `message_end` 中的系统提示正文（只保留结构）；
3. 删除 `agent_end.messages`（整段对话的重复副本，且含系统提示）；
4. 把 `/Users/<name>/...` 替换为 `/workspace/project/...`，并执行密钥正则。

结果：159KB → 35KB，`grep` 本机路径 / 常见密钥 0 命中；
两份样本（真实 + 合成）都在 `samples/` 下，可直接提交。

## 11. 测试策略

共 **79 项**（`uv run python -m pytest 1-5-assignment -q`，约 0.2s）：

| 层 | 文件 | 项数 | 重点 |
|----|------|------|------|
| 解析 | `test_pi.py` | 12 | 真实样本的每个时间锚点、父子、错误、隐式分轮、截断、running、坏行 |
| 解析 | `test_generic.py` | 13 | 多 Agent 父链、缺失父/环/自指降级、重复 id、坏 schema |
| 模型 | `test_model.py` | 8 | 统计、状态聚合、总时长兜底、同刻排序 |
| 安全 | `test_redact.py` | 10 | 真密钥命中、普通文本不误伤、嵌套敏感键 |
| 接口 | `test_server.py` | 20 | 真实端口、静态资源、穿越、8MiB、上传、统一错误 |
| 入口 | `test_cli.py` | 6 | `--list` / `--export` / 退出码 |
| 交付物 | `test_samples.py` | 10 | 样本脱敏、必填文案、`[hidden]` 规则、转义守卫 |

其中两个守卫来自真实 bug：

- `test_detail_panel_hidden_rule_exists`：`[hidden]` 必须 `display:none !important`。
  详情空状态用 `display:flex`，会覆盖 `hidden` 属性，导致右侧同时显示空状态和概览；
  截图排查时才发现，DOM 里内容其实早已渲染。
- `test_without_turn_start_each_assistant_is_a_round`：隐式分轮时 `round_index`
  必须随 `index` 前进，否则多条 assistant 全落第 1 轮。

## 12. 取舍与已知限制

- **零依赖 vs 图表库**：手写 CSS 泳道/瀑布足够表达本作业的 16~15 个 span，
  换来「克隆即跑」；如果轨迹上万条，需要虚拟滚动或 canvas（当前未做）。
- **只读 vs 编辑**：不提供注释、对比、写入磁盘；避免引入持久化和鉴权问题。
- **事后 vs 实时**：不 tail 事件流；实时需要 WebSocket/SSE 与增量合并，超出本次范围。
- **合成多 Agent 样本**：用于演示父子/中止/错误形态，页面明确标注「数据提示」，
  不冒充真实运行记录；真实样本只有一份 pi 对话。
- **成本口径**：直接累加各 span 的 `usage.cost.total`；不同 provider 的计价口径未做归一。
