# 作业 1-5：Agent 对话轨迹可视化 专属规范

> 本文件只适用于 `1-5-assignment/`。**仓库级通用规则见根目录 `AGENTS.md`，先读那份。**
> 开工前两份都要读：根目录讲"怎么做事"，本文件讲"这个作业的具体事实与坑"。

---

## 0. 本作业命令与数字

```bash
# 测试（当前 79 项，约 0.2s，从仓库根执行）
uv run python -m pytest 1-5-assignment -q

# 启动查看器（默认 127.0.0.1:8765，自动开浏览器）
uv run python 1-5-assignment/demo.py

# 不打扰的验收方式
uv run python 1-5-assignment/demo.py --no-open --port 8765    # 常驻后台
uv run python 1-5-assignment/demo.py --list
uv run python 1-5-assignment/demo.py --trace-id multi-agent-review --export /tmp/trace.json
curl -s http://127.0.0.1:8765/api/health
```

| 对象 | 数字 |
|------|------|
| 测试 | 79 项（pi 12 / generic 13 / model 8 / redact 10 / server 20 / cli 6 / samples 10） |
| 真实样本 | `login-orders-session`：8 轮、16 span、7 工具、2 错误、59.814s、89,135 tokens |
| 多 Agent 样本 | `multi-agent-review`：2 轮、15 span、3 模型、7 工具、1 错误 + 1 中止、19.5s |
| 页面资源 | `index.html` + `styles.css` + `app.js`，无框架、无 CDN、无内联脚本 |
| Python | 3.14，**本作业只用标准库**，没有新增依赖 |

**本作业未安装** ruff / mypy。**测试数量一变，同步更新 README、`doc/05-design.md`、本文件。**

---

## 1. 文件地图

| 文件 | 职责 |
|------|------|
| `demo.py` | 演示入口，转调 `traceview.cli.main` |
| `traceview/model.py` | `Span / Round / Trace`、`finalize_trace()`（排序、统计、时长兜底、状态聚合） |
| `traceview/pi.py` | pi `events.jsonl` → `trace/v1`：时间还原、轮次、`toolCallId` 父子、running 兜底 |
| `traceview/generic.py` | `trace/v1` 校验：schema、父引用、自指、环、重复 id、未知 kind |
| `traceview/loader.py` | 样本发现 + mtime 缓存、`--events` 注册、上传解析（JSONL / JSON / 数组 / 单事件） |
| `traceview/redact.py` | 密钥正则与敏感字典键脱敏 |
| `traceview/server.py` | 零依赖 `ThreadingHTTPServer`：API、静态资源、CSP、路径校验、8 MiB 上限 |
| `traceview/cli.py` | `--host/--port/--events/--list/--export/--trace-id/--no-open` |
| `web/index.html` | 页面骨架（列表 / 筛选 / KPI / 泳道 / 时间轴 / 详情） |
| `web/app.js` | 渲染与交互（无框架）：泳道、瀑布、详情、筛选、缩放、深链、导入导出 |
| `web/styles.css` | 浅色主区 + 深色侧栏；状态色、响应式、`[hidden]` 规则 |
| `samples/login-orders-session.*` | 真实 pi 运行的脱敏事件 + run/meta |
| `samples/multi-agent-review.trace.json` | 合成多 Agent 演示（父子、error、aborted、warning） |
| `scripts/prepare_sample.py` | 真实样本脱敏脚本（**样本变更必须重跑**） |
| `doc/05-design.md`、`doc/screenshot*.png` | 设计说明与运行截图 |
| `tests/` | 79 项：解析、模型、API、CLI、样本与 UI 契约 |

---

## 2. 本作业踩过的坑（详细记录，不要重复踩）

### 2.1 详情面板"渲染了但看不见"：`hidden` 被 CSS 覆盖

`.detail-empty { display:flex }` 的优先级高于 `hidden` 属性默认的 `display:none`，
导致「空状态」和「对话概览」同时显示，右栏看起来永远停在"点击任意调用"。
**修法**：全局 `[hidden] { display:none !important; }`。
**守卫**：`tests/test_samples.py::test_detail_panel_hidden_rule_exists`。
**教训**：`--dump-dom` 已经能看到新内容时，不要再怀疑"没渲染"，先查布局/可见性。

### 2.2 隐式分轮：`round_index` 不前进，多条 assistant 全落第 1 轮

没有 `turn_start` 时，每个 assistant 是新的一轮。但 `round_index` 初值为 0，
第一次自增后仍是 1，第二次又自增到 1，全部落到第 1 轮。
**修法**：确定 `index` 后执行 `round_index = index`。
**守卫**：`test_without_turn_start_each_assistant_is_a_round`。

### 2.3 `message.timestamp` 是请求**开始**时间，不是结束时间

真实样本已验证：`1791989500567 = 1791989495002 + 5557 + 5`。
若把它当成结束时间，整条时间轴会向右平移一个 duration，且轮次间隙消失。
**判据**：`llm.start + duration <= 下一个工具结束`，且 `tool.end = turn_end.timestamp - t0`。

### 2.4 工具结果是 block 数组，`str()` 会写出 Python repr

`turn_end.toolResults[].content` 形如 `[{"type":"text","text":"ENOENT..."}]`。
早期 `_result_text()` 不认 list，错误信息变成 `[{'type': 'text', ...}]`。
**修法**：list 走 `text_of()`；空文本再退回 `json_text()`。
**守卫**：`test_real_sample_error_text_is_plain`。

### 2.5 样本脱敏漏了 `agent_end.messages`

`agent_end` 带一份整段对话的重复副本（含系统提示与所有增量），
只删 `message_update` 仍会留下 `/Users/...` 且文件 159KB。
**修法**：跳过 `message_update`、清空系统提示、删除 `agent_end.messages`，
再做 `/Users/<name>` → `/workspace/project` 替换。样本降到 35KB，密钥/本机路径 0 命中。
**守卫**：`test_samples_have_no_local_paths_or_keys`。

### 2.6 同一时刻的排序：user 必须在 llm 前

多 Agent 样本里用户输入和 `supervisor.plan` 的 `start_ms` 都是 0。
早期按 "llm 优先" 排序，时间轴第一行成了模型、用户输入掉到第二行。
**修法**：`KIND_ORDER = {user:0, llm:1, subagent:2, tool:3, system:4}`。
**守卫**：`test_same_start_order_user_then_llm_then_tool`、`test_user_precedes_llm_at_same_offset`。

### 2.7 测试夹具名 `http` 覆盖了 `http.client` 模块

`def http(server)` 之后，夹具内部 `http.client.HTTPConnection` 解析成夹具函数自身，
报 `'FixtureFunctionDefinition' object has no attribute 'client'`。
**修法**：`from http.client import HTTPConnection`，不要用模块名当夹具名。

### 2.8 改了 `traceview/*.py` 必须重启服务

服务进程内持有已解析的 trace（按 mtime 缓存），但 Python 模块本身不会热重载。
截图/`curl` 看到的仍是旧解析结果时，先 `pkill -f "1-5-assignment/demo.py"` 再启动。

### 2.9 截图命令

```bash
~/Library/Caches/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-mac-arm64/chrome-headless-shell \
  --headless --disable-gpu --hide-scrollbars --window-size=1680,1050 \
  --force-device-scale-factor=1 --virtual-time-budget=6000 \
  --screenshot=/tmp/overview.png "http://127.0.0.1:8765/"
```

深链截图把 URL 换成 `.../#login-orders-session/<spanId>`；
**不同截图字节完全相同不一定是缓存**，先确认 DOM 是否真的不同，再查 CSS 可见性。

---

## 3. 语义契约与实测参考值

改 `pi.py` / `model.py` / `finalize_trace()` 后逐项复核：

| 契约 | 期望 | 实测参考值（真实样本） |
|------|------|----------------------|
| 会话起点 | `session.timestamp` | `2026-10-14T14:52:02.310Z`（1791989522310ms） |
| 用户输入开始 | `user.timestamp - t0` | 145ms |
| 模型请求开始 | `message.timestamp - t0` | 159ms |
| 模型请求时长 | `durationMs` | 5872ms |
| 工具区间 | `end = turn_end.timestamp - t0`，`start = end - duration` | read：6034 → 6037ms |
| 轮次 | `turn_start` 或每个 assistant | 8 轮 |
| 整段时长 | `run.json.latency_seconds` | 59814ms（时间轴 58970ms，尾部 844ms 保留） |
| 统计 | llm/tool/error/span | 8 / 7 / 2 / 16 |
| Token | 各 span `usage` 求和 | 输入 88441 / 输出 694 / 合计 89135 |
| 成本 | `usage.cost.total` 求和 | 0.02347863 |

**判定标准**：`llm.start + llm.duration <= 该轮工具结束 <= 下一轮 llm.start`；
任何 `None`、负数、越界都算 bug。

---

## 4. 接口与 UI 契约

| 端 | 契约 |
|----|------|
| `GET /api/health` | `{ok, data:{version,samples,readonly}}`，samples 与目录一致 |
| `GET /api/traces` | 每条含 `id/title/status/duration_ms/stats` |
| `GET /api/traces/<id>` | 完整 `trace/v1`；未知 id → 404 JSON |
| `POST /api/parse` | JSONL / JSON / 事件数组；坏输入 400、>8MiB 413、未知路径 404 |
| 静态资源 | `web/` 内才可读；`..`、编码穿越、隐藏文件一律 404；favicon 204 |
| 错误体 | 固定 `{"ok":false,"error":{"message","status"}}`，不退化成 HTML |
| 页面必填文案 | 总运行时长 / 轮次 / 开始时间 / 持续时长 / 内容摘要（HTML+JS 都要能检到） |
| 页面资源 | 无内联脚本、无 `http(s)://` 外链；CSP `default-src 'self'` |

---

## 5. 提交前 Checklist（本作业专属）

- [ ] `uv run python -m pytest 1-5-assignment -q` 79 项全绿
- [ ] `--list` 能看到两份样本；`/api/health` 的 `samples` 与实际一致
- [ ] 改了 `traceview/*.py` 后重启过服务，并用浏览器/截图确认新行为
- [ ] 样本仍无 `/Users/`、`sk-`、`Bearer `、`api_key`、`password`（`grep -c` 全 0）
- [ ] 改了 UI 后重拍 `doc/screenshot.png` / `screenshot-detail.png` / `screenshot-multi-agent.png`
- [ ] README 的命令、测试数、目录结构与代码一致；`doc/05-design.md` 的实测值未被改坏
- [ ] 新增/修改字段时，`to_dict()`、`app.js` 的 `renderDetail`／`renderRows` 同步
- [ ] `git status` 里没有误提交 `__pycache__`、临时截图或真实 `events.jsonl` 原件

---

## 6. 已知遗留

- 不实时 tail 事件流；上传轨迹不落盘，刷新即丢。
- 时间轴为 DOM 渲染，未做虚拟滚动；上千 span 的轨迹会卡。
- 多 Agent 样本是合成的（页面有「数据提示」）；真实样本只有一份 pi 对话。
- 成本直接累加 `usage.cost.total`，未做跨 provider 计价归一。
- `doc/reference.png` 是作业文档附带的参考界面，仅用于对照信息架构，不是本项目截图。
