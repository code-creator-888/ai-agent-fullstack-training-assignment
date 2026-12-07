# 作业 1-5：Agent 对话轨迹可视化（Agent Trace Viewer）

把一次完整的 Agent 对话还原成可读的时间轴：**总运行时长、轮次、每次调用的开始时间、
持续时长与内容摘要**，并支持调用类型、状态、父子调用、错误信息、模型 / 工具名称。

- 纯 Python 标准库 + 原生 HTML/CSS/JS，**没有新增任何第三方依赖**，离线可用
- 直接读 pi / DeepSeek Harness 的 `events.jsonl`，也能导入任意 Agent 的 `trace/v1` JSON
- 内置一份**真实运行**的脱敏轨迹（8 轮 / 16 次调用 / 59.8s）和一份多 Agent 合成轨迹

![总览](doc/screenshot.png)

## 快速开始

```bash
# 在仓库根目录执行（首次先 uv sync）
uv run python 1-5-assignment/demo.py
```

浏览器会自动打开 `http://127.0.0.1:8765/`。默认只监听本机，不联网、不调用模型。

```bash
uv run python 1-5-assignment/demo.py --no-open --port 8766   # 指定端口 / 不自动开浏览器
uv run python 1-5-assignment/demo.py --list                  # 只列样本
uv run python 1-5-assignment/demo.py --events path/to/run.events.jsonl   # 追加自己的轨迹
uv run python 1-5-assignment/demo.py --trace-id multi-agent-review \
    --export /tmp/trace.json                                 # 导出归一化 trace/v1
```

## 页面怎么用

| 操作 | 效果 |
|------|------|
| 左侧会话列表 | 切换轨迹；显示状态、总时长、轮次 |
| 顶部「总览」泳道 | 输入 / 模型 / 工具 / 子 Agent 四条泳道，一屏看完调用分布 |
| 中间「时间轴」 | 按轮次分组，横轴是相对会话起点的耗时；色块长度 = 持续时长 |
| 点击行 / 色块 | 右侧展开该调用的开始时间、结束时间、持续时长、父调用、输入输出、Token、错误 |
| 搜索 / 类型筛选 / 仅看异常 | 过滤时间轴；计数实时更新 |
| 1× / 2× / 4× | 横向放大时间轴，便于分辨毫秒级工具调用 |
| 导入轨迹 / 导出 JSON | 上传本地文件解析；把当前轨迹导出为 `trace/v1` |

深链：`#<traceId>/<spanId>` 可直接定位到某次调用，例如
`http://127.0.0.1:8765/#login-orders-session/tool-call_AExJJ8ELWd1hUW4Gthod4PKX`。

![工具错误详情](doc/screenshot-detail.png)

多 Agent / Subagent 轨迹会把子 Agent 与它的工具缩进显示在主调用之下：

![多 Agent](doc/screenshot-multi-agent.png)

## 数据格式

### 1. pi / DeepSeek Harness `events.jsonl`（内置样本）

```text
samples/
├── login-orders-session.events.jsonl   # 事件流（已脱敏，35KB）
├── login-orders-session.run.json       # 可选：run_id / latency_seconds / status
└── login-orders-session.meta.json      # 可选：title / workspace / description
```

时间还原规则（与 pi 的落盘语义一致）：

| 数据 | 含义 |
|------|------|
| `session.timestamp` | 会话起点（相对 0 点） |
| `message.timestamp`（assistant） | 该次模型请求的**开始**时间 |
| `message.durationMs` | 模型请求耗时 |
| `turn_end.toolResults[].timestamp` | 工具**结束**时间；`start = timestamp - durationMs` |
| `run.json.latency_seconds` | 整段对话的墙钟总时长（优先于时间轴跨度） |

轮次优先按 `turn_start` 划分；没有 `turn_start` 的事件片段，每个新的 assistant 消息视为新的一轮。
工具调用通过 `toolCallId` 绑定到发起它的模型请求，形成父子关系。

### 2. 通用 `trace/v1` JSON

任何 Agent 只要导出下面结构，就能复用同一个查看器（完整字段见
[`traceview/generic.py`](traceview/generic.py)）：

```json
{
  "schema": "trace/v1",
  "title": "一次完整对话",
  "started_at": "2026-11-20T09:30:00.000Z",
  "duration_ms": 19500,
  "status": "completed_with_errors",
  "agent": {"name": "supervisor", "model": "deepseek-chat"},
  "workspace": "orders-service",
  "rounds": [{"index": 1, "user": "巡检订单服务"}],
  "spans": [
    {"id": "s1", "kind": "llm", "name": "supervisor.plan",
     "start_ms": 0, "duration_ms": 1400, "summary": "拆分子任务"},
    {"id": "s2", "parent_id": "s1", "kind": "subagent", "name": "security",
     "start_ms": 1400, "duration_ms": 6400, "summary": "并行安全审查"}
  ]
}
```

`kind` 取值：`user` / `llm` / `tool` / `subagent` / `system`；
`status` 取值：`ok` / `warning` / `error` / `aborted` / `running`。
父引用不存在、指向自己或成环时，解析器会把该调用降级为顶层并写入 `warnings`，页面顶部会提示。

## 轨迹里包含的信息（对应作业必填项）

| 作业要求 | 实现 |
|---------|------|
| 本次对话总运行时长 | KPI「总运行时长」+ 时间轴总计；优先取 `run.json.latency_seconds` |
| 轮次 | KPI「轮次」+ 时间轴按轮分组，轮头显示本轮耗时 |
| 每次调用的开始时间 | 每行右侧 `+相对时间`；详情面板给出绝对时间与相对时间 |
| 每次调用的持续时长 | 色块长度 + 行尾时长 + KPI 汇总 |
| 内容 / 摘要 | 行内摘要；详情面板的「内容摘要」「输入」「输出」 |
| 调用类型（可选） | 输入 / 模型 / 工具 / 子 Agent 四类，颜色与图标区分，可筛选 |
| 状态（可选） | 成功 / 警告 / 错误 / 中止 / 运行中；错误红色、警告斜纹、中止虚线 |
| 父子调用（可选） | `parent_id` 缩进 + 详情面板可点击跳转父调用 |
| 错误信息（可选） | 详情面板「错误信息」，工具失败时显示原始错误文本 |
| 模型 / 工具名称（可选） | KPI 与详情「类别」；工具名称即行标题 |

## 设计思路

1. **先归一化，再画图**：pi 事件、通用 JSON 都解析成同一份 `Trace / Round / Span`，
   前端只认 `trace/v1`，新增数据源不用改 UI。
2. **时间不"凑"**：模型请求、工具调用各自的 `[start, end]` 来自原始事件，
   中间的空隙如实保留（启动、调度、落盘开销），总时长用墙钟值兜底。
3. **四条泳道 + 瀑布**：泳道看"调用在整段对话中的位置与密度"，瀑布看"每一轮内部谁先谁后"；
   两者共享同一份 span，不重复计算。
4. **零依赖可交付**：只用 Python 标准库起 HTTP 服务，页面无框架、无 CDN，
   评审拿到仓库就能跑，不担心内网或依赖版本。

更完整的取舍、边界与测试策略见 [`doc/05-design.md`](doc/05-design.md)。

## HTTP 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/health` | 版本、样本数量、只读标记 |
| GET | `/api/traces` | 轨迹列表（轻量元信息 + 统计） |
| GET | `/api/traces/<id>` | 单条轨迹的完整 `trace/v1` |
| POST | `/api/parse` | 上传 JSONL / JSON 解析，返回 `trace/v1`；上限 8 MiB |

所有错误统一返回 `{"ok": false, "error": {"message", "status"}}`。

## 安全与隐私

- 服务默认只监听 `127.0.0.1`，不提供写入磁盘的接口。
- 静态文件按 `web/` 根目录做 `resolve()` 校验，阻断 `..` 与符号链接逃逸；隐藏文件一律 404。
- 响应带 `CSP: default-src 'self'`、`nosniff`、`no-referrer`；页面无内联脚本、无外部资源。
- 解析阶段对所有文本执行密钥脱敏（`sk-`、GitHub Token、AWS Key、Bearer、`api_key=...` 等）。
- 提交的样本是真实运行的脱敏副本：**移除系统提示正文与增量事件、替换本机绝对路径**，
  由 [`scripts/prepare_sample.py`](scripts/prepare_sample.py) 生成，仓库内不含任何 API Key。

## 测试

```bash
uv run python -m pytest 1-5-assignment -q     # 79 项，约 0.2s
```

| 文件 | 项数 | 覆盖 |
|------|------|------|
| `tests/test_pi.py` | 12 | 真实样本时间/轮次/父子/状态、隐式分轮、截断、未结束工具、坏行 |
| `tests/test_generic.py` | 13 | 多 Agent 父链、排序、缺失父引用、环、重复 id、坏 schema |
| `tests/test_model.py` | 8 | 统计、状态聚合、总时长兜底、同刻排序 |
| `tests/test_redact.py` | 10 | 各类密钥、普通文本不误伤、嵌套敏感字段 |
| `tests/test_server.py` | 20 | 真实端口打 API、静态资源、路径穿越、上传上限、统一错误格式 |
| `tests/test_cli.py` | 6 | `--list` / `--export` / 错误退出码 |
| `tests/test_samples.py` | 10 | 样本无本机路径与密钥、必填文案、隐藏规则、转义守卫 |

## 目录结构

```text
1-5-assignment/
├── demo.py                    # 演示入口
├── traceview/
│   ├── model.py               # Trace / Round / Span 与统计
│   ├── pi.py                  # pi events.jsonl → trace/v1
│   ├── generic.py             # trace/v1 校验与父子关系
│   ├── loader.py              # 样本发现、缓存、上传解析
│   ├── redact.py              # 密钥脱敏
│   ├── server.py              # 零依赖 HTTP 服务
│   └── cli.py                 # 命令行
├── web/                       # index.html / styles.css / app.js
├── samples/                   # 真实脱敏样本 + 多 Agent 合成样本
├── scripts/prepare_sample.py  # 样本脱敏脚本
├── tests/                     # 79 项 pytest
└── doc/                       # 设计文档与截图
```

## 已知限制

- 只做**事后查看**，不实时 tail 事件流；长对话依赖浏览器滚动与 1×/2×/4× 缩放。
- `trace/v1` 目前按绝对毫秒理解 `start_ms`，不解析嵌套的跨进程时钟。
- 没有持久化：上传的轨迹只在当前请求内解析，页面刷新后需重新导入。
- 多 Agent 样本是手工构造的演示数据（页面会显示「数据提示」），真实运行样本只有一份
  pi 对话；接入其他 Agent 时按 `trace/v1` 导出即可。
