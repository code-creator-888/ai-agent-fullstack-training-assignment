# 作业四：pi 项目长期记忆 + LlamaIndex 混合检索 RAG

两题各自独立、各自可跑：

- **题一** 给 pi（`@earendil-works/pi-coding-agent`）加一套项目长期记忆：写入 / 查读 / 更新 / 删除四个动作，
  落盘在 `.pi/project-memory/`，每条记忆都带来源与内容指纹。
- **题二** 用 LlamaIndex 做向量 + BM25 + RRF 混合检索：同一批节点喂两路索引，真实 BGE Embedding，
  检索证据交给真实模型生成带引用回答；改资料后增量更新，旧分块退出检索。

> 设计细节（存储格式、四动作语义、BM25 为什么自己实现、RRF 公式、实测数据、已知限制）见
> [04-design.md](04-design.md)；本作业的命令、测试数与踩过的坑见 [`../AGENTS.md`](../AGENTS.md)。

## 目录

```
1-4-assignment/
├── part1-pi-memory/        题一：pi 扩展 + 存储层 + 演示项目 + runs/
└── part2-rag/              题二：rag/ 包 + corpus/login/ + tests/ + runs/
```

---

## 题一：项目长期记忆

```bash
cd 1-4-assignment/part1-pi-memory
npm install                                # pi 与扩展依赖（node_modules 不入库）

npm test                                   # 23 项（存储层 14 + 工具 execute 层 9），不调模型
bash scripts/run-verification.sh all        # 四个动作的真实会话驱动（需要模型网关）
bash scripts/run-verification.sh reset      # 只把演示项目恢复初始状态
```

`run-verification.sh` 每一步都是一个**独立的 pi 进程**（`--no-session`），也就是"关掉会话再开一个"。
密钥从仓库根 `1-1-assignment/.env` 读取（`DEEPSEEK_API_KEY` 映射成 pi 用的 `FUYAO_API_KEY`），不写进任何文件。

只想知道记住/忘了什么，不启动模型：

```bash
node --experimental-strip-types scripts/memory-cli.ts list   --root workspace/auth-service
node --experimental-strip-types scripts/memory-cli.ts read   'testing/auth-service-会话测试路径与运行命令' --root workspace/auth-service
node --experimental-strip-types scripts/memory-cli.ts verify --root workspace/auth-service   # 来源缺失/被改则 exit 1
```

> 记忆 ID 由写入时生成（不传 `id` 时是 `type/标题`，中文会原样保留），**以 `list` 的输出为准**。
> 注意：`runs/1-remember.log` 里模型**口头复述**的 ID 是它自己编错的，同一次调用中工具返回的路径才是真生效的；
> `run-verification.sh` 的 step3 也是动态从 `list` 取 ID，而不是写死。

### 交付物

| 题目要求 | 实现 | 位置 |
|----------|------|------|
| 四个动作（写 / 查读 / 更新 / 删除） | `memory_remember` / `memory_recall` / `memory_update` / `memory_forget` | `extension/project-memory.ts` |
| 可持久化 | 每个项目一份 `.pi/project-memory/`：`index.md` 目录、`log.md` 变更历史、`memories/<type>/<slug>.md` | `src/memory-store.ts` |
| 附来源 | `sources[]` 带 `path` / `note` / `seen_at` / `sha256`，`recall` 回报 `exists` / `changed` | 同上 |
| ① 写入并返回实际路径 | 日志里有真实磁盘路径与版本号 | `runs/1-remember.log` |
| ② 关闭会话后新会话读取核对 | 全新进程读目录 → 按 ID 取正文 → 核对文件存在 | `runs/2-new-session-recall.log` |
| ③ 项目变化后更新旧记录 | 迁移测试 + 改说明 + 跑新命令（3 passed）→ `recall` 报旧来源 missing → `update` 到 v2 | `runs/project-change.log`、`runs/3-update.log` |
| 删除也留痕 | 临时记录写入后删除，`log.md` 有 remember + forget 两条 | `runs/4-forget.log` |

### 三张截图怎么截

| # | 截什么 | 打开 | 画面里要能看清 |
|---|--------|------|----------------|
| 1 | 写入记忆并返回路径 | `runs/1-remember.log` | 读到的测试文件/命令、`3 passed`、`实际保存路径：…/.pi/project-memory/memories/testing/…md` |
| 2 | 新会话读取并核对 | `runs/2-new-session-recall.log` | `从目录找到 ID` + `tests/test_session.py：存在，与写入时一致` |
| 3 | 变化后更新旧记录 | `runs/project-change.log` + `runs/3-update.log` | 迁移后的新命令 `3 passed`；`missing` 判定；v1 → v2 的差异 |

（也可以直接截终端里 `bash scripts/run-verification.sh all` 的运行过程；`runs/full-run.out` 是完整实录。）

> 作业描述里题一的截图措辞（“建库结果、查询对比与回答”）是从题二复制的，与题一的三个验证步骤对不上；
> 这里按**验证步骤**截图（①写入返路径 → ②新会话读取核对 → ③变化后更新），逐张对应上表。

---

## 题二：向量 + BM25 + RRF 混合检索

```bash
cd 1-4-assignment/part2-rag

# ① 建索引：分块 → 两路索引 → 落盘（首次会下载 BGE-small-zh-v1.5，约 50MB）
uv run --project ../.. python -m rag.cli build

# ② 三路检索对比 + 真实模型带引用回答
uv run --project ../.. python -m rag.cli query "登录会话的有效期是多少分钟？"

# ③ 改资料 30 → 20 分钟，增量更新两路索引，再查
uv run --project ../.. python -m rag.cli set-expiry 20
uv run --project ../.. python -m rag.cli query "登录会话的有效期是多少分钟？"

# 可选：恢复原始语料（把 20 改回 30，索引同步更新）
uv run --project ../.. python -m rag.cli set-expiry 30 --from 20

# 只想看检索、不调模型
uv run --project ../.. python -m rag.cli query --no-answer
uv run --project ../.. python -m rag.cli chunks --doc docs/session-rules.md
```

测试（离线，用确定性哈希向量代替 BGE）：

```bash
uv run python -m pytest 1-4-assignment/part2-rag/tests -q     # 26 passed，约 1s
```

### 交付物

| 题目要求 | 实现 | 位置 / 日志 |
|----------|------|-------------|
| 读登录资料并分块，同一批节点建向量与 BM25 | `build_nodes()` 只算一次，向量索引与 `chunks.jsonl` 共用 | `rag/ingest.py`、`rag/index.py` |
| 真实 Embedding + 保存索引 | `BAAI/bge-small-zh-v1.5`（512 维，fastembed）；`storage/vector/` + `storage/chunks.jsonl` | `rag/embedding.py` |
| 输出节点数量与带来源的分块样例 | 11 文档 / 35 分块；样例 `docs/faq.md#chunk-00` + `§ 常见问题（FAQ）` | `runs/1-build.log` |
| 三路检索各前 5 条 + 来源 | 向量 / BM25 / RRF 并列打印 score、来源、章节 | `runs/2-query.log` |
| 真实模型带引用回答 | OpenAI 兼容网关，回答后逐条核对引用落在证据范围内 | `runs/2-query.log` |
| 改 20 分钟 → 更新两路索引 → 旧分块退出 | 8 篇文档改动、删 25 增 25、`chunks.jsonl` 里 30 分钟的分块数 → 0（grep 实录见日志末尾） | `runs/3-update-expiry.log`、`runs/4-query-after-update.log` |

### 三张截图怎么截

| # | 截什么 | 打开 | 画面里要能看清 |
|---|--------|------|----------------|
| 1 | 建库结果 | `runs/1-build.log` | `文档数：11　分块数：35`、每篇文档的分块数、`一条带来源的分块样例` |
| 2 | 三路查询对比 + 回答 | `runs/2-query.log` | 向量 / BM25 / RRF 三段 top-5（带来源与分数）、模型回答（结论 30 分钟）、`引用核对：共 5 条，落在证据范围内 5 条` |
| 3 | 更新后的回答 | `runs/4-query-after-update.log` | 三路 top-1 都变成 20 分钟、模型回答"20 分钟"、引用 `[4] app/session.py` 的 `20 * 60` |

### 环境说明

- 回答模型复用 `1-1-assignment/.env` 的网关配置；优先级为 `RAG_*` → `FUYAO_*` → `OPENAI_*` → `DEEPSEEK_*`。
  想换模型直接导出 `RAG_MODEL`，示例：`RAG_MODEL=fuyao-coding uv run --project ../.. python -m rag.cli query`。
- 实测 `fuyao-work` 路由长时间超时，默认走 `fuyao-coding`；网络失败会重试 3 次，仍失败则如实报错，不伪造答案。
- `storage/` 是索引产物（可 `build` 重建），已在 `.gitignore` 中排除；`corpus/login/` 与 `runs/` 随代码入库。
- 语料不含 PDF：PDF 要单独做版式解析，与"混合检索链路"是两件事（详见设计文档 §16）。
