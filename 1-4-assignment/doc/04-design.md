# 作业四设计：pi 项目长期记忆 + LlamaIndex 混合检索 RAG

两题是两件事，但考核点一致：**能力要落到"真的能跑、能复核"**。

- 第一题把长期记忆做成 pi 的**工具**：写、查读、更新、删除四个动作 + 文件持久化 + 来源指纹，
  验证方式是真的关掉会话、开新会话、改项目、再更新旧记录。
- 第二题把 RAG 做成**同一批节点喂两路索引**：向量与 BM25 必须可比，再靠 RRF 融合，
  最后交给真实模型并核对引用；改资料后旧分块必须真的退出检索。

> 运行方式、交付物与截图对照见 [README.md](README.md)；
> 本作业的命令、测试数与踩过的坑见 [`../AGENTS.md`](../AGENTS.md)。

---

# 第一部分：pi 的项目长期记忆

## 1. 模块地图

| 文件 | 职责 | 关键对象 |
|------|------|----------|
| `src/memory-store.ts` | 记忆的存储层：frontmatter 解析、四动作、来源指纹、目录摘要、路径安全 | `ProjectMemory`、`MemoryRecord`、`MemorySource`、`MemoryError` |
| `extension/project-memory.ts` | 把存储层挂到 pi：四个工具 + 每轮开始注入目录摘要 | `memory_remember` / `memory_recall` / `memory_update` / `memory_forget` |
| `scripts/memory-cli.ts` | 不依赖模型的人眼检查：`list` / `read` / `digest` / `verify` / `forget` | — |
| `scripts/run-verification.sh` | 三段验证的驱动脚本（每次 `pi --no-session` 起新进程） | `reset` / `step1` / `step2` / `change` / `step3` / `forget` / `all` |
| `scripts/templates/auth-service/` | 演示项目模板（`reset` 时复制到 `workspace/`） | `src/session.py`、`tests/test_session.py`、`docs/testing.md` |
| `workspace/auth-service/` | 演示项目现场（含跑完留下的 `.pi/project-memory/`） | — |
| `tests/memory-store.test.ts` | 14 项：跨实例读取、指纹、版本、错误码、空标题、路径穿越 | — |
| `tests/extension.test.ts` | 9 项：四个工具的 `execute` 层（参数真的传下去了）、`before_agent_start` 用 `ctx.cwd` | — |
| `.pi-agent/models.json` / `settings.json` | pi 的 provider 与超时配置（`fuyao` 走 OpenAI 兼容接口） | — |

## 2. 存储布局：一个项目一份，纯 Markdown

```
<项目根>/.pi/project-memory/
├── index.md                      目录表（id / 标题 / 类型 / 版本 / 更新时间）
├── log.md                        变更历史（remember / update / forget 逐条追加）
└── memories/<type>/<slug>.md     每条记忆一个文件
```

为什么不塞进一个大 JSON：

- **可读**：评审时直接 `cat` 就能看懂，不需要先写解析器；
- **可分片 diff**：一条记忆一个文件，`git diff` 能看出到底改了哪条；
- **失败局部化**：某个文件 frontmatter 坏了只影响那一条（`MEMORY_CORRUPT` 会明确报出路径）。

frontmatter 字段：

```yaml
id: testing/auth-service-会话测试路径与运行命令
type: testing
title: auth-service 会话测试路径与运行命令
description: 一句话描述，出现在目录与检索结果里
tags: [pytest, 会话]
project: auth-service
created_at: 2026-11-24T01:20:11.031Z
updated_at: 2026-11-24T01:40:39.060Z
version: 2
sources:
  - path: tests/auth/test_session.py
    note: 3 条用例都在这里
    seen_at: 2026-11-24T01:40:39.060Z
    sha256: 5f0c…（写入时该文件的内容指纹）
```

ID 规则：`type/slug`，含 `/` 时会落进子目录；拒绝 `..`、反斜杠、保留名（`index`、`log`、`memories`），
并在 `absoluteOf()` 里再校验一次真实落点没跑出记忆目录。**记忆 ID 是模型给的，必须当成不可信输入。**

`slugify` 只把标点折叠成 `-`，**中文会原样保留**，所以"不传 id、按标题自动生成"得到的 ID 可能很长
（本次实测是 `testing/auth-service-会话测试路径与运行命令`）。要固定的短 ID 就在 `memory_remember` 里传 `id`；
无论哪种，**实际 ID 一律以工具返回值和 `memory-cli list` 为准**，不要凭模型的口头复述记。

## 3. 四个动作的语义

| 工具 | 入参要点 | 行为 | 失败码 |
|------|----------|------|--------|
| `memory_remember` | `type` `title` `body` `description?` `tags?` `sources?` `id?` | 写入并返回**真实磁盘路径**与版本号 | `MEMORY_INVALID`（缺 type/title/正文、ID 非法）、`MEMORY_EXISTS`（同 ID 已存在，要求改用 update） |
| `memory_recall` | `id?` 或 `query?`、`limit?`、`check_sources?` | 给 `id` 读全文；给 `query` 按标题/描述/标签/类型/正文打分排序。**默认核对来源**，返回每条的 `path_exists` / `changed` | `MEMORY_NOT_FOUND`、`MEMORY_CORRUPT` |
| `memory_update` | `id` + 要改的字段 + `note?` | 版本号 +1，旧值记进 `log.md`；`note` 说明为什么改 | `MEMORY_INVALID`（`title` 或 `body` 传了空串）、`MEMORY_NO_CHANGE`（一个字段都没变也算错——否则会在 log 里刷出假更新） |
| `memory_forget` | `id`、`reason?` | 删文件，`log.md` 留一条带原因的删除记录 | `MEMORY_NOT_FOUND` |

三个刻意的设计：

1. **remember 不覆盖**。同 ID 再来一次是错误，逼调用方"要么换 ID，要么走 update"——否则历史版本就丢了。
2. **update 必须有变化**。空更新会让 `log.md` 里出现没有信息的版本，审计价值归零。
3. **delete 也留痕**。记忆删了，但"曾经有过、为什么删"要能查到。

## 4. 来源为什么要带指纹

题目要求"附上来源"，但只记一个路径字符串是不够的：**路径还在、内容早变了**是最常见的过期形态。
所以 `sources[]` 除了 `path` / `note` / `seen_at`，还在写入时算 `sha256`：

```ts
inspectSource(source): SourceIssue {
  const absolute = this.absoluteOfSource(source.path);
  const exists = absolute !== undefined && existsSync(absolute);
  if (!exists || absolute === undefined) return { path: source.path, exists: false, changed: false };
  const digest = sha256OfFile(absolute);
  const changed = source.sha256 !== undefined && digest !== undefined && digest !== source.sha256;
  return { path: source.path, exists: true, changed };
}
```

于是"记忆是否还成立"变成可判定的事实，而不是模型的记忆：

- `missing` → 依据没了，这条记录多半要改或删；
- `changed` → 依据变了，必须回仓库重新核对；
- 两者都正常 → 才能直接引用。

这就是第三步"制造项目变化后更新旧记录"的触发条件——**先由工具报出 changed，模型才被允许 update**。

## 5. 注入方式：每轮只给目录，不给全文

`before_agent_start` 钩子把 `.pi/project-memory/index.md` 的摘要拼进 system prompt（id / 标题 / 类型 / 版本 / 更新时间）。
不注入正文，理由写在扩展的注释里：正文可能很长，塞进提示词等于替模型决定"这条用得上"；
长期记忆的正确用法是**先看目录、再按需取正文**（`memory_recall`）。

目录来自 `ctx.cwd` —— 和四个工具取 cwd 的方式**必须是同一个**。用 `process.cwd()` 时，
pi 从别的目录启动就会出现"注入的目录是 A、工具写的是 B"（测试 `before_agent_start 注入的目录` 钉住这一点）。

## 6. 验证三步（实测，日志在 `part1-pi-memory/runs/`）

| 步骤 | 驱动 | 实测结论 |
|------|------|----------|
| ① 写入 | `bash scripts/run-verification.sh step1` | 读到 `tests/test_session.py`（3 条用例）与 `docs/testing.md`，两条运行命令实测 **3 passed**；写入 `workspace/auth-service/.pi/project-memory/memories/testing/auth-service-会话测试路径与运行命令.md`（ID `testing/auth-service-会话测试路径与运行命令`，v1），来源含 `tests/test_session.py`、`docs/testing.md`、`src/session.py` 及各自 sha256。**注：`runs/1-remember.log` 里模型口头复述的 ID 是它自己编错的，工具返回的路径才是真生效的（同一次调用里两者不一致时以工具返回为准）** |
| ② 新会话读取并核对 | `bash scripts/run-verification.sh step2` | **全新进程、`--no-session`**：从目录里找到该 ID，`memory_recall` 返回 `tests/test_session.py：存在，与写入时一致`，与磁盘一致 |
| ③ 项目变化后更新 | `bash scripts/run-verification.sh change` + `step3` | `change` 把测试迁到 `tests/auth/test_session.py`、`parents[1]`→`parents[2]`、改写 `docs/testing.md`，新命令 **3 passed**；`step3` 里 `recall` 先报旧来源 `missing`，再 `update` 到 v2（新路径、新命令、新 sha256），`log.md` 记下 v1→v2 |
| ④ 删除 | `bash scripts/run-verification.sh forget` | 先写一条临时记录（`verification/临时记录-验证删除动作`）再 `memory_forget`；`log.md` 有 remember + forget 两条，`index.md` 只剩 1 条 |

---

# 第二部分：LlamaIndex 向量 + BM25 + RRF 混合检索

## 7. 管线

```
corpus/login/{docs,app,tables,web,history}
   │  ingest.py：一次分块，产出 nodes（id = doc_id#chunk-NN）
   ├──────────────► 向量：SimpleVectorStore + SimpleDocumentStore → storage/vector/
   └──────────────► 关键词：同一批 nodes 的原文 → storage/chunks.jsonl（加载时重建 BM25）
                          │
问题 ──► 向量 top-k ──┐    │
        BM25  top-k ──┴──► RRF 融合 ──► 编号证据 ──► 真实模型 ──► 引用核对
```

**"同一批节点"是这一题的硬约束**：两路吃不同的分块，混合检索就变成了拿苹果比橘子。
代码上它是结构保证——`build_nodes()` 只被调用一次，向量索引与 `chunks.jsonl` 拿的是同一个 `nodes` 列表。

## 8. 分块决策（`rag/ingest.py`）

| 语料类型 | 处理 | 为什么 |
|----------|------|--------|
| `.md` | `MarkdownNodeParser` 按标题切 → `SentenceSplitter`（220 字 / 44 字重叠）细切 | 标题路径进 `section` 元数据，出结果能指到"§ 有效期长度" |
| `.md` frontmatter | 剥离，`updated` 单独进元数据 | 不剥离的话第一块永远是 `--- service: login_demo …`，纯噪声（实测过） |
| 只有标题的块 | 丢弃（`_has_body`） | 检索不到任何东西，只会挤占 top-k 名额 |
| `.csv` | 每 4 行一块，**每块都带表头** | 丢了表头的一行数据没人能看懂 |
| `.html` | 先转成 `# 标题` / `- 列表` 的纯文本再按 markdown 切 | 标签本身会变成 BM25 的高频词（实测 html 曾排 BM25 第一） |
| `.py` / `.txt` | 按句子切 | 代码块不适合按标题切 |

节点元数据：`doc_id`、`source`、`section`、`chunk_index`、`suffix`、`char_len`、`updated`。
节点 ID 由「文档 + 序号」决定，重复建索引不会漂；`ref_doc_id` 由 `NodeRelationship.SOURCE` 关系给出
（llama-index 0.14 里它是只读属性，直接赋值会 `AttributeError`）。

## 9. 两路索引为什么这样落盘

- **向量**：`SimpleVectorStore` + `SimpleDocumentStore` 一起 persist 到 `storage/vector/`，
  文本、元数据、向量都在里面，`load_index_from_storage` 能原样加载。
- **BM25**：不落"索引"，落**节点原文**（`storage/chunks.jsonl`），加载时用同一份节点重建。
  理由：BM25 本质是"当前这批节点的词频统计"，它必须跟着节点走。
  `chunks.jsonl` 同时是**"当前索引里到底有哪些分块"的清单**，用来证明旧分块已退出。

`chunks.jsonl` 存的是**整份 metadata**（不是挑四个字段）。第一版只挑了 `id/doc_id/source/section/chunk_index`，
结果 BM25 那一路的节点比向量那一路少了 `updated` / `char_len` / `suffix`——两份 metadata 悄悄分叉了。
现在有一条测试专门钉这个（`test_vector_and_bm25_paths_see_identical_metadata`）。

## 10. 关键词这一路为什么自己实现 BM25

先用了 `llama_index.retrievers.bm25.BM25Retriever.from_defaults(tokenizer=jieba_tokenizer, ...)`，
**签名收下了 `tokenizer`，但只打一行 deprecation warning 就丢掉**（0.9.0 里真正建索引用的是 `token_pattern`）。
后果是中文被当成整句一个 token，实测 5 条分数全是 `[0.0000]`，排序等同随机：

```
【BM25 检索 top-k】
  1. [0.0000] web/release-notes-2.4.0.html — </li> <li>新增响应头 <code>X-Session-Expires-At</code>…
  2. [0.0000] docs/payment-session.md § 支付会话规则 — …
```

这正是"参数透传失效"的经典形态：**签名里有个参数、但值没到下游**。所以改为自己实现 Okapi BM25：

```
score(q, d) = Σ_{t∈q} idf(t) · tf·(k1+1) / (tf + k1·(1 − b + b·|d|/avgdl))
idf(t) = ln(1 + (N − df + 0.5) / (df + 0.5))          k1 = 1.5, b = 0.75
```

`idf` 用这个形式恒为正，常见词不会被算成负分；切词统一走 `jieba.cut_for_search`；
**分数为 0 的节点不返回**——一个词都没匹配上的分块不该占 top-k 冒充分结果。
（`llama-index-retrievers-bm25` 依赖已从 `pyproject.toml` 移除。）

## 11. RRF 融合

`score = Σ 1/(k + rank)`，`k = 60`。用排名而不是分数，是因为两路分数量纲不可比
（向量是余弦相似度 ~0.8，BM25 是 7~10 的无界值）。同一分块被两路同时命中会自然上浮：

```
【RRF 混合检索 top-k】
  1. [0.0328] docs/session-rules.md § 登录会话有效期规则 … 30 分钟 …     ← 向量第 1 + BM25 第 1
  2. [0.0310] docs/payment-session.md § 支付会话规则 … 5 分钟 …
```

`0.0328 ≈ 1/(60+1) + 1/(60+1)`，测试里也按这个式子断言，不是"看着差不多"。

## 12. 真实 Embedding 与真实模型

- **Embedding**：`BAAI/bge-small-zh-v1.5`（512 维），走 `fastembed` 本地推理；
  `query_embed` / `passage_embed` 分开调用（BGE 的检索用法），批量走 `_get_text_embeddings`。
  这里没有退化成"随机向量"的偷懒选项——索引里的向量是真的。
- **回答模型**：OpenAI 兼容网关，配置复用 `1-1-assignment/.env`；
  优先级 `RAG_* → FUYAO_* → OPENAI_* → DEEPSEEK_*`（实测顺序，见下）。
- **两个网关踩出来的坑**：
  1. `DEEPSEEK_MODEL=fuyao-work` 曾持续 ReadTimeout（60s 无回包），而 `OPENAI_MODEL=fuyao-coding` 0.9s 就回，
     所以默认顺序把 OPENAI 排在 DEEPSEEK 前面；想换模型导出 `RAG_MODEL` 即可，不改代码。
  2. 网关后面是**推理模型**：它先写 reasoning 再写正文，`max_tokens=300` 会被 reasoning 吃光、正文截在半句。
     因此 `MAX_ANSWER_TOKENS=2000`，并且 `finish_reason == "length"` 时显式打印"回答被截断，不能当完整答案"。
- **网络失败不伪造答案**：超时 / 5xx / 429 重试 3 次（退避 2s、4s），仍失败就抛错；
  `attempts` 记进结果并打印——"重试过几次"本身就是回答可信度的一部分。

## 13. 引用核对

`answer.py` 只做三件事：给证据编号、约束引用格式、核对引用是否落在证据范围内。

- 证据块按 `[1] 来源：<path> § <section>` 编号，编号与最终引用一一对应；
- 提示词要求"每个结论后必须紧跟编号""证据里没有的不要猜""证据冲突要点明冲突"；
- 回答后 `citation_report` 把"引用了哪几条"摊开：落界内几条、有没有越界编号、有没有一条都没引。

它**不重新检索**：检索错了应该回去改检索，而不是靠提示词让模型自己找对。

## 14. 更新验证：30 分钟 → 20 分钟（实测，`part2-rag/runs/`）

```bash
python -m rag.cli set-expiry 20          # 改资料 + 增量更新两路索引
python -m rag.cli query                  # 再查：答案变 20 分钟
python -m rag.cli set-expiry 30 --from 20   # 原样恢复（可选）
```

实测结果：

| 观察点 | 结果 |
|--------|------|
| 改动范围 | 8 篇文档（`docs/session-rules.md` 3 处、`app/session.py` 1 处、表格 / 发布说明 / FAQ / 测试说明 / 历史各 1 处） |
| 增量更新 | 删除旧分块 25 个、写入新分块 25 个，当前总块数 35（不变） |
| 旧分块是否退出 | 统计 `storage/chunks.jsonl`：`30 分钟` → **0**、`20 分钟` → 8、`120 分钟` → 1（见下方 grep 实录） |
| 恢复原状 | `set-expiry 30 --from 20` 后 `30 分钟` → 8、`20 分钟` → 0、`120 分钟` → 1，见 `runs/5-restore-expiry.log` |
| 再查答案 | 向量 / BM25 / RRF 三路前 1 名都变成"20 分钟"，模型回答"**登录会话的有效期是 20 分钟**"，引用 `[1]` 文档 + `[4]` 代码常量 `20 * 60` |
| 无副作用 | 表格里"匿名浏览会话 120 分钟"未被误改（见下）、"记住我令牌 30 天"不受影响 |

旧分块退出的直接证据（`runs/3-update-expiry.log` 末尾，可直接复现）：

```bash
$ grep -cE "(^|[^0-9])30 分钟" storage/chunks.jsonl     # 期望 0
0
$ grep -cE "(^|[^0-9])20 分钟" storage/chunks.jsonl     # 期望 8
8
$ grep -cE "(^|[^0-9])120 分钟" storage/chunks.jsonl    # 期望 1（没被误改）
1
```

正则里的 `(^|[^0-9])` 是必要的：裸 `grep "30 分钟"` 会把 `130 分钟` 也算进去（上一版就是在这类边界上把 120 改成了 130）。

**`str.replace` 的坑（真实发生）**：第一版用 `text.replace("30 分钟", "20 分钟")`，
表格里的 `120 分钟` 被改成了 **130 分钟**——因为它包含子串 `20 分钟`（反向恢复时）。
现在用负向前目 `(?<!\d)30 分钟` / `(?<![\d.])30 \* 60` 排掉"前面还有数字"的情况，并且有测试钉住。

## 15. 测试地图（`tests/test_rag.py`，26 项，离线）

| 分组 | 钉住的行为 |
|------|-----------|
| 分块与解析（7） | frontmatter 不进正文但 `updated` 进元数据；只有标题的块被丢弃；HTML 无标签且有 `#`/`-` 结构；CSV 每块带表头；节点 ID 稳定且不重复 |
| BM25（4） | jieba 切出"登录/会话"；命中文档分数 > 无关文档 > 0；0 分不返回；`20 分钟` 排在 `120 分钟` 前面 |
| RRF（1） | 两路都命中的排第一，分数 = `1/62 + 1/61` |
| 索引与增量（4） | `build` 落盘向量与清单（行数 == 节点数）；两路 metadata 完全一致；`update` 后旧值不在、新值在；未知文档报 `KeyError` |
| 改语料与回答（10） | `120 分钟` 不被误改；命中处数准确；**显式 `corpus=` 不会去改默认语料**；`--corpus` 一路传到 `_rewrite_corpus` 与 `update_documents`；证据编号从 1 开始且带来源；越界编号 / 零引用被判不合格；`_retryable` 只对超时与 5xx/429 为真；模型优先级 OPENAI > DEEPSEEK；端到端"改资料 → 更新 → 检索到新值" |

用 `HashEmbedding`（把词哈希到 64 维，确定性）代替 BGE，所以**测试不联网、不下载模型**；
真实链路（BGE + 网关模型）由 `runs/` 下的实测日志证明。

## 16. 已知限制

- **索引是单机本地文件**：没有并发写保护，多进程同时 `update` 会互相覆盖，也没做事务。
- **BM25 每次查询重建**（35 个分块，毫秒级）：语料上万块时要换成持久化倒排表。
- **PDF 没纳入**：它需要单独的版式解析（表格里的条件与值容易错行），与"混合检索链路"是两件事。
- **引用只校验编号范围**：能发现"引用了不存在的 [9]"，发现不了"这条证据其实不支撑这句话"（需要人看）。
- **改资料是字符串改写**：跨文档一致性靠命令一次改全，没有做语义级校验（比如"代码常量与文档数字是否一致"）。
- **记忆是文件级持久化**：没有锁、没有并发合并；`sha256` 只覆盖文件内容，不覆盖"语义没变但文件重排"。
- **pi 的模型网关不稳定**：`fuyao-work` 曾长时间不可用（503 / ReadTimeout），脚本里做了 5 次重试并切到 `fuyao-coding`；
  这是环境问题，不是代码问题，但会让"一次跑完"看起来像卡住。
