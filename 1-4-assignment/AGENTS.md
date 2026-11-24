# 作业 1-4：pi 项目长期记忆 + 混合检索 RAG 专属规范

> 本文件只适用于 `1-4-assignment/`。**仓库级通用规则见根目录 `AGENTS.md`，先读那份。**
> 开工前两份都要读：根目录讲"怎么做事"，本文件讲"这个作业的具体事实与坑"。

---

## 0. 本作业命令与数字

```bash
# 题一：23 项（存储层 14 + 工具 execute 层 9；不调模型，约 0.3s）
cd 1-4-assignment/part1-pi-memory && npm test
#   等价于 node --test 'tests/*.test.ts'；**必须在 part1-pi-memory 目录里跑**

# 题一：四个动作的真实会话驱动（需要模型网关，约 1~3 分钟，网关抽风时会重试更久）
cd 1-4-assignment/part1-pi-memory && bash scripts/run-verification.sh all

# 题二：离线测试 26 项（约 1s，从仓库根执行）
uv run python -m pytest 1-4-assignment/part2-rag/tests -q

# 题二：建索引 / 三路查询 / 改资料并增量更新
cd 1-4-assignment/part2-rag
uv run --project ../.. python -m rag.cli build
uv run --project ../.. python -m rag.cli query "登录会话的有效期是多少分钟？"
uv run --project ../.. python -m rag.cli set-expiry 20
uv run --project ../.. python -m rag.cli set-expiry 30 --from 20   # 恢复原始语料
```

| 对象 | 数字 |
|------|------|
| 题一测试 | 23 项（存储层 14 / execute 层 9；共 9 个 suite） |
| 题二测试 | 26 项 |
| 题二语料 | 11 篇文档 / 35 个分块（改前改后都是 35） |
| 题二增量更新 | 改 8 篇 → 删 25 块 / 增 25 块 |
| pi 版本 | `@earendil-works/pi-coding-agent@0.87.1` |

依赖真实网关：题一的 `run-verification.sh`、题二的 `query`（不加 `--no-answer`）。
密钥从仓库根 `1-1-assignment/.env` 读，不落任何文件。

---

## 1. 文件地图

### 题一 `part1-pi-memory/`

| 文件 | 职责 |
|------|------|
| `src/memory-store.ts` | `ProjectMemory`：`remember` / `read` / `recall` / `update` / `remove` / `digest` / `inspectSource` / `absoluteOf`；`MemoryError` 带 `code` |
| `extension/project-memory.ts` | 四个 pi 工具 + `before_agent_start` 注入目录摘要 |
| `scripts/memory-cli.ts` | `list` / `read` / `digest` / `verify` / `forget`，`--root` 指定项目 |
| `scripts/run-verification.sh` | `reset` / `step1` / `step2` / `change` / `step3` / `forget` / `all`；每次 `pi --no-session` 起新进程 |
| `scripts/templates/auth-service/` | 演示项目模板（`reset` 时复制到 `workspace/`） |
| `workspace/auth-service/` | 演示项目现场，含跑完留下的 `.pi/project-memory/`（随代码入库，便于直接翻看） |
| `tests/memory-store.test.ts` | 14 项：跨实例读取、指纹、版本、错误码、空 title、路径穿越 |
| `tests/extension.test.ts` | 9 项：四个工具的 `execute` 是否真把参数传下去（假 `ExtensionAPI` + `ctx.cwd`）、`before_agent_start` 注入目录 |
| `.pi-agent/models.json` / `settings.json` | provider `fuyao`（OpenAI 兼容）/ 超时与重试 |
| `runs/*.log`、`runs/full-run.out` | 四段真实会话实录（截图素材） |

### 题二 `part2-rag/`

| 文件 | 职责 |
|------|------|
| `rag/config.py` | 路径、`EMBED_MODEL`（bge-small-zh-v1.5，512 维）、`CHUNK_SIZE=220/OVERLAP=44`、`TOP_K=5`、`RRF_K=60`、`MAX_ANSWER_TOKENS=2000`、模型配置优先级 |
| `rag/embedding.py` | `BgeZhEmbedding`（fastembed，`query_embed` / `passage_embed`） |
| `rag/ingest.py` | `load_documents` / `split_frontmatter` / `html_to_markdown` / `split_document` / `build_nodes` |
| `rag/index.py` | `build` / `load` / `load_chunks` / `update_documents` / `document_chunk_map` |
| `rag/retrieve.py` | `jieba_tokenizer` / `build_bm25` / `bm25_scores` / `bm25_hits` / `vector_hits` / `rrf_fuse` / `to_rows` |
| `rag/answer.py` | 证据编号、`ask`（重试 + `attempts` + `truncated`）、`citation_report` |
| `rag/cli.py` | `build` / `query` / `chunks` / `set-expiry` / `update` |
| `corpus/login/` | 11 篇登录资料（md / py / csv / html / 历史记录） |
| `tests/test_rag.py` | 26 项，离线；`HashEmbedding` 替代 BGE |
| `runs/*.log` | 建库 / 三路查询 / 改资料 / 更新后查询 / 恢复的实测日志（截图素材） |
| `storage/` | 索引产物，**不入库**（`.gitignore` 已排除，`build` 可重建） |

---

## 2. 本作业踩过的坑（全部实际发生过）

### 2.1 `models.json` 的 `baseUrl` 不支持 `$ENV` 插值

写 `"baseUrl": "$FUYAO_BASE_URL"` 时 pi 直接报 `Invalid URL`；`apiKey` 支持 `$ENV`。
**当前配置是字面 URL + `apiKey: "$FUYAO_API_KEY"`**，换网关要改这个文件而不是只改环境变量。

### 2.2 `cost` 四个字段缺一个就 schema 报错

`input` / `output` / `cacheRead` / `cacheWrite` 都要写，缺 `cache*` 会直接拒绝加载。

### 2.3 `list()` 只扫一层 → 嵌套 ID 时目录显示"（空）"

`memories/<type>/<slug>.md` 有两层，第一版只 `readdir` 一层。现在 `walk()` 递归，
`index.md` 里的相对路径也按多层拼。

### 2.4 macOS bash 3.2：全角括号会被并进变量名

`echo "$PROJECT（"` 报 `PROJECT?: unbound variable`。**写成 `${PROJECT}（`**。

### 2.5 pi 的网关会假死

`fuyao-work` 先后出现过 503 `no_available_workers`、60s/180s `ReadTimeout`。
`run_pi` 因此做 5 次重试（匹配 `no_available_workers|circuit breaker|timed out|timeout|ECONNRESET`），
默认模型改成 `fuyao-coding`（实测 0.9~2s）。**这不是脚本死循环，别去改循环条件。**

### 2.6 llama-index 0.14 的 `TextNode.ref_doc_id` 是只读属性

`node.ref_doc_id = doc_id` 直接 `AttributeError: property has no setter`。
正解：`node.relationships[NodeRelationship.SOURCE] = RelatedNodeInfo(node_id=...)`，
`build` 与增量更新两处都要设，否则 `delete_ref_doc` 删不掉旧分块。

### 2.7 `BM25Retriever.from_defaults(tokenizer=...)` 收下参数但不生效

0.9.0 里 `tokenizer` 只打一行 deprecation warning 就丢了，真正建索引走 `token_pattern`；
中文被当整句一个 token，**5 条分数全 `0.0000`**、排序等同随机。
现在自己实现 Okapi BM25（jieba 切词），`llama-index-retrievers-bm25` 依赖已移除。
**判定方式：分数全 0 就是这一步没生效，不是"语料里没这个词"。**

### 2.8 `chunks.jsonl` 只存部分 metadata → 两路悄悄分叉

第一版只写 `id/doc_id/source/section/chunk_index`，BM25 那路就少了 `updated/char_len/suffix`。
现在存整份 metadata，并有一条测试逐字段对比两路（`test_vector_and_bm25_paths_see_identical_metadata`）。

### 2.9 YAML frontmatter 进正文 / 只有标题的块占 top-k

前者让"分块样例"输出的是 `--- service: login_demo …`；后者让空块挤掉真结果。
现在 `split_frontmatter()` 剥离并把 `updated` 放进元数据，`_has_body()` 过滤纯标题块。

### 2.10 HTML 标签会变成 BM25 的高频词

`<li>` `<p>` `<code>` 被当 token，`web/release-notes-2.4.0.html` 一度排 BM25 第一且分数为 0。
现在先 `html_to_markdown()` 转成 `#` / `-` 文本再切。

### 2.11 `str.replace("30 分钟", "20 分钟")` 会把 `120 分钟` 改成 `130 分钟`

表格里"匿名浏览会话 120 分钟"含子串。现在用负向前目 `(?<!\d)30 分钟` 与 `(?<![\d.])30 \* 60`，
并有测试钉住（`test_rewrite_corpus_keeps_numbers_that_merely_end_with_the_old_value`）。

### 2.12 网关后面是推理模型，`max_tokens` 会被 reasoning 吃光

`max_tokens=300` 实测全耗在 `reasoning_tokens` 上，正文截在半句（`finish_reason=length`）。
现在 `MAX_ANSWER_TOKENS=2000`，且 `truncated=True` 时显式打印"回答被截断，不能当完整答案"。

### 2.13 模型优先级是第一版写错的

`DEEPSEEK_MODEL=fuyao-work` 长期超时，而 `OPENAI_MODEL=fuyao-coding` 0.9s 就回。
现在 `RAG_* → FUYAO_* → OPENAI_* → DEEPSEEK_*`，有测试钉住 OPENAI 优先于 DEEPSEEK。

### 2.14 工具层漏传 `id`：schema 教了模型自定义 ID，execute 却没透传

`memory_remember` 的参数表里有 `id?`（"不填按类型+标题生成"），但 `execute` 构造 `memory.remember({...})` 时漏了 `id: params.id`。
存储层支持、工具层断了：模型传了 `testing/session-entry`，落盘却是一长串自动 slug，之后按自己传的 ID 去
recall/update/forget 全部 `MEMORY_NOT_FOUND`，**而且不报错**（就是一次没命中的 recall）。
**为什么旧测试没抓到**：原来那 13 项全直调 `memory-store.ts`，execute 层零覆盖。
现在 `tests/extension.test.ts` 用假 `ExtensionAPI` 直接调 `execute`，并实测过"删掉 `id: params.id` → 7 项变红"。

### 2.15 `before_agent_start` 用 `process.cwd()`，工具用 `ctx.cwd` → 两处目录分叉

四个工具都用 `ctx.cwd`，注入钩子第一版用 `process.cwd()`。当前脚本 `cd` 进项目跑所以没暴露；
pi 从别处启动时，注入的目录和工具写的目录就不是同一个。现在统一 `ctx.cwd`，有测试钉住。

### 2.16 `set-expiry` / `update` 忽略 `--corpus`

`build` / `query` 尊重 `args.corpus`，但 `_rewrite_corpus` 内部硬用模块级 `CORPUS`，两个 cmd 也传
`corpus=CORPUS`。测试恰好 monkeypatch 了 `cli.CORPUS`，所以测的就是这条硬编码路径——
和 1-1 的"流式路径恒为 None"是同一结构性盲区。现在 `_rewrite_corpus(..., corpus=None)` 里 `corpus or CORPUS`
（默认 None 保住 monkeypatch），两个 cmd 传 `args.corpus`，并有一条 `main([...])` 级测试确认没动默认语料。

### 2.17 文档写死了记忆 ID，而模型口头复述的 ID 是错的

`runs/1-remember.log` 里工具返回的**路径**是对的，但模型在总结里编了一个不存在的 ID
（`testing/session-test-path-and-command`）；文档作者照抄了模型的话，导致 README 里的 `read` 命令直接
`MEMORY_NOT_FOUND`。实际 ID 是 `testing/auth-service-会话测试路径与运行命令`（中文标题 slugify 后保留中文）。
**规矩：文档里的 ID 一律从 `memory-cli list` 的输出拷，不凭日志里模型的措辞；并加一句"以 list 为准"。**

---

## 3. 语义契约与实测参考值

| 契约 | 期望 | 断言/日志位置 |
|------|------|---------------|
| 记忆跨会话可读 | 新进程 `recall` 能读到，且来源 `exists=true` | `runs/2-new-session-recall.log` |
| 同 ID 重复 remember | `MEMORY_EXISTS`，要求改用 update | `tests/memory-store.test.ts` |
| update 无变化 | `MEMORY_NO_CHANGE`（不刷假版本） | 同上 |
| 记忆 ID 带 `..` / 反斜杠 / 保留名 | `MEMORY_INVALID`，且真实落点在记忆目录内 | 同上 |
| 来源被改 | `recall` 返回 `changed=true`；文件消失 → `exists=false` | 同上 + `runs/3-update.log` |
| 分块总数 | 11 文档 / 35 块（改前改后一致） | `runs/1-build.log` |
| BM25 分数 | 命中块 10.3010，配置说明块 9.5306，表格 9.3497（**不允许全 0**） | `runs/2-query.log` |
| RRF 首条分数 | `1/61 + 1/61 ≈ 0.0328`（两路都第 1） | `tests/test_rag.py::test_rrf_*` |
| 改资料后旧值退出 | `chunks.jsonl` 里 `30 分钟` → `0`、`20 分钟` → 8、`120 分钟` → 1（统计要用 `(^\|[^0-9])` 排除前面是数字） | `runs/3-update-expiry.log` 末尾的 grep 实录 |
| `--corpus` 生效 | `set-expiry` / `update` 只改 `--corpus` 指向的目录，默认语料不动 | `test_set_expiry_and_update_pass_the_corpus_flag_through` |
| update 空 title | `MEMORY_INVALID`（不是静默跳到 `MEMORY_NO_CHANGE`） | `memory-store.test.ts` + `extension.test.ts` |
| 工具层参数透传 | `memory_remember` 传 `id` 就按该 ID 落盘、能按同一 ID 读回 | `extension.test.ts::memory_remember 的 execute` |
| 改资料不动更大的数字 | `120 分钟` 仍是 120 | `test_rewrite_corpus_keeps_...` |
| 引用核对 | 回答里的 `[n]` 必须落在证据条数内 | `runs/2-query.log`、`test_citation_report_*` |
| 检索测试离线 | 不联网、不下载模型（`HashEmbedding`） | 26 项 1s 跑完 |

---

## 4. 提交前 Checklist

- [ ] `cd 1-4-assignment/part1-pi-memory && npm test` 全绿（23 项）
- [ ] `uv run python -m pytest 1-4-assignment/part2-rag/tests -q` 全绿（26 项）
- [ ] 动过 BM25 / 分块 / 索引后，重跑 `build` + `query --no-answer`，**确认 BM25 分数不是全 0**
- [ ] 动过分块后确认 `storage/chunks.jsonl` 里两路 metadata 一致、节点数 == `build` 报告的分块数
- [ ] 动过 `set-expiry` / 语料后确认 `120 分钟`、`30 天` 这类数字没被误改，且跑一次 `set-expiry 30 --from 20` 能原样恢复
- [ ] 动过 `ask()` 签名后 grep mock / fake：`grep -rn "def fake_\|monkeypatch.setattr" 1-4-assignment/part2-rag/`
- [ ] 动过工具/扩展的参数映射后，跑 `tests/extension.test.ts`，并做一次"删掉那行透传 → 必须变红"的自检
- [ ] 动过 `_rewrite_corpus` / 子命令的 `--corpus` / `--storage` 后，确认测试里 `main([...])` 级用例仍盯住非默认路径
- [ ] 动过对外输出格式后同步：`doc/README.md`（命令与截图对照）+ `doc/04-design.md`（实测值）+ 本文件（数字）
- [ ] `git status` 确认 `node_modules/`、`storage/` 没被加进来
- [ ] `git diff` 自查：无残留调试 `print` / 注释掉的代码

---

## 5. 已知遗留

- **题二索引是单机本地文件**：并发写无保护；BM25 每次查询重建（35 块毫秒级，万块以上要换持久化倒排）。
- **PDF 未纳入语料**：需要单独做版式解析，与混合检索链路分开（理由写在 `rag/config.py` 注释与设计文档 §16）。
- **引用只校验编号范围**：能抓越界 `[9]`，抓不到"证据其实不支撑这句话"。
- **改资料是字符串改写**：跨文档一致性靠命令一次改全，没有语义级校验。
- **记忆是文件级持久化**：无锁、无并发合并；`sha256` 只覆盖文件内容。
- **题一依赖真实网关**：`runs/` 里的日志是实测产物，重跑会因模型措辞不同而不完全一致（结论应一致）。
