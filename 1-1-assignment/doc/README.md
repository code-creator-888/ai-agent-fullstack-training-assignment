# LLM Gateway — 统一模型调用服务

生产级的 LLM 网关，作为 Agent 与模型供应商之间的统一中间层。

## 核心特性

- **模型白名单管控** — 调用方只能使用平台模型名，不能直接指定供应商模型
- **密钥隔离** — API Key 只存在于 Gateway 进程，Agent 不接触任何供应商密钥
- **主备自动切换** — 主模型超时/异常后自动 fallback 到备用模型
- **结构化输出** — 支持 JSON Schema 约束 + 二次校验
- **Prompt 模板版本管理** — 模板由 Gateway 统一管理
- **调用审计与成本治理** — 每次调用记录 token 用量、延迟、成本

## 快速开始

### 1. 安装依赖

```bash
# 在项目根目录执行
pip install -e .
```

### 2. 配置环境变量

在 `1-1-assignment/` 目录下创建 `.env` 文件（已在 `.gitignore` 中屏蔽，不会提交）：

```bash
# 必填：API 密钥
DEEPSEEK_API_KEY=sk-xxx

# 可选：覆盖默认 API 地址
DEEPSEEK_BASE_URL=https://api.deepseek.com

# 可选：覆盖默认模型名
DEEPSEEK_MODEL=deepseek-chat

# 备用模型配置（可选）
OPENAI_API_KEY=sk-xxx
OPENAI_BASE_URL=https://api.openai.com/v1
OPENAI_MODEL=gpt-4o-mini
```

> 服务启动时通过 `python-dotenv` 自动加载 `.env` 文件，无需手动 `export`。

### 3. 启动服务

```bash
cd 1-1-assignment
uvicorn app:app --reload --host 0.0.0.0 --port 8000
```

启动成功后访问：
- Swagger UI：http://localhost:8000/docs
- ReDoc：http://localhost:8000/redoc

## API 使用

### 端点总表

| 端点 | 方法 | 功能 | 成功响应 |
|------|------|------|----------|
| `/v1/llm` | POST | 统一调用入口 | `stream=false` → `LLMResponse` JSON；`stream=true` → `text/event-stream` SSE |
| `/v1/llm/stream` | POST | 流式调用（兼容别名，等同 `stream=true`） | `text/event-stream` SSE |
| `/v1/traces` | GET | 查询调用审计记录 | `list[CallTrace]` JSON |
| `/v1/traces/stats` | GET | 按模型聚合的 Token / 成本统计 | `list[ModelUsageStats]` JSON |

### 非流式调用

```bash
curl -X POST http://localhost:8000/v1/llm \
  -H "Content-Type: application/json" \
  -d '{
    "model": "general-primary",
    "messages": [{"role": "user", "content": "你好"}]
  }'
```

### 结构化输出（response_schema）

```bash
curl -X POST http://localhost:8000/v1/llm \
  -H "Content-Type: application/json" \
  -d '{
    "model": "general-primary",
    "messages": [{"role": "user", "content": "分析情感：今天天气真好"}],
    "response_schema": {
      "type": "object",
      "properties": {
        "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
        "confidence": {"type": "number"}
      },
      "required": ["sentiment", "confidence"]
    }
  }'
```

### 结构化输出（response_format，兼容 OpenAI 风格）

```bash
curl -X POST http://localhost:8000/v1/llm \
  -H "Content-Type: application/json" \
  -d '{
    "model": "general-primary",
    "messages": [{"role": "user", "content": "分析情感：今天天气真好"}],
    "response_format": {
      "type": "json_schema",
      "json_schema": {
        "name": "sentiment",
        "schema": {
          "type": "object",
          "properties": {
            "sentiment": {"type": "string", "enum": ["positive", "negative", "neutral"]},
            "confidence": {"type": "number"}
          },
          "required": ["sentiment", "confidence"]
        }
      }
    }
  }'
```

> **注意**：`response_format.type` 仅支持 `json_schema` 和 `json_object`，不支持 `text`（OpenAI 的纯文本模式）。未知 type 将返回 422 错误。

### 流式调用（统一入口 stream=true）

```bash
curl -X POST http://localhost:8000/v1/llm \
  -H "Content-Type: application/json" \
  -d '{
    "model": "general-primary",
    "messages": [{"role": "user", "content": "讲一个故事"}],
    "stream": true
  }'
```

> 也可使用兼容别名 `/v1/llm/stream`。

### Prompt 模板调用

```bash
curl -X POST http://localhost:8000/v1/llm \
  -H "Content-Type: application/json" \
  -d '{
    "model": "general-primary",
    "messages": [{"role": "user", "content": "如何退款？"}],
    "prompt": {
      "name": "knowledge_decision",
      "version": "v1",
      "variables": {"product_name": "智能客服"}
    }
  }'
```

### 查询审计记录

```bash
curl http://localhost:8000/v1/traces
```

### 按模型聚合统计（Token / 成本）

```bash
curl http://localhost:8000/v1/traces/stats
```

响应示例：

```json
[
  {
    "requested_model": "general-primary",
    "actual_model": "deepseek-chat",
    "total_calls": 2,
    "success_calls": 2,
    "error_calls": 0,
    "input_tokens": 20,
    "output_tokens": 40,
    "total_tokens": 60,
    "cost_usd": 0.0000494,
    "avg_latency_ms": 842.3
  },
  {
    "requested_model": "general-primary",
    "actual_model": "gpt-4o-mini",
    "total_calls": 1,
    "success_calls": 1,
    "error_calls": 0,
    "input_tokens": 10,
    "output_tokens": 20,
    "total_tokens": 30,
    "cost_usd": 0.0000135,
    "avg_latency_ms": 1205.8
  }
]
```

> 按（**请求平台模型** × **实际计费模型**）聚合：fallback 调用归实际出账模型
> （如上例第二条：请求 `general-primary`，实际打到 `gpt-4o-mini`，按 gpt-4o-mini 计价），
> 成本归属与价格表的计价主体始终一致。全部失败的调用 `actual_model` 为空串
> （tokens/cost 为 0；流中断场景保留已收集用量）。

## 统一错误码

### 业务错误（按路径区分形态）

`GatewayError` 业务异常对**非流式**请求返回统一 JSON：`{"error_code": "...", "message": "..."}`。
**流式请求（`stream=true`）只有 pre-flight 阶段（HTTP 200 返回之前）的错误才是 JSON**；
响应建立后发生的错误以 SSE 流内 error 事件下发，不会再有 HTTP 错误状态码。

| error_code | 非流式 | 流式（stream=true） |
|------------|--------|---------------------|
| `model_not_found` | 422 JSON | 422 JSON（pre-flight） |
| `prompt_not_found` / `missing_prompt_variable` / `prompt_template_invalid` | 422 JSON | 422 JSON（pre-flight） |
| `rate_limited` | 不直接返回（限流自动 fallback；全模型超限 → `model_unavailable` 422） | 429 JSON（pre-flight） |
| `provider_auth_error` | 401 JSON | 200 + 流内 error 事件 |
| `gateway_misconfigured` | 422 JSON | 200 + 流内 error 事件 |
| `model_unavailable` | 422 JSON | 200 + 流内 error 事件 |
| `structured_output_invalid` | 422 JSON | 不会发生（`stream` + `response_schema` 入口已被 422 拒绝） |
| `unknown_error` | 422 JSON | 200 + 流内 error 事件 |
| `stream_interrupted` | 不会发生（仅流式） | 200 + 流内 error 事件 |

**pre-flight 校验顺序**（非流式与流式一致，由共享的 `preflight_request()` 统一决策）：
白名单 → Prompt 模板 → 限流。同一请求同时命中多项时，两条路径返回同一错误码。
（限流预检仅流式；非流式限流在调用循环内，超限自动切换备用模型而非直接拒绝。）

**流内 error 事件**格式（HTTP 200 已返回后）：

```
data: {"type": "error", "error_code": "stream_interrupted", "message": "...", "request_id": "..."}
```

### 请求校验错误（422）

Pydantic 入口校验失败由 FastAPI 返回 `{"detail": [...]}` 格式，包括：

- 未知字段（`extra="forbid"` 防注入）
- 缺少必填字段（如 `model` / `messages`）
- `stream=true` 与 `response_schema` 同时使用（流式无法做 JSON 校验）
- `response_format.type` 非 `json_schema` / `json_object`（含 `text`）
- `response_format.type=json_schema` 但缺少 `json_schema.schema`

## 运行测试

```bash
# Mock 测试（不需要 API Key）
pytest test_gateway.py -v

# 集成测试（需要 DEEPSEEK_API_KEY）
pytest test_gateway_e2e.py -v
```

## 扩展

### 新增供应商

在 `../config.py` 的 `MODEL_CONFIGS` 中添加配置即可（OpenAI 兼容协议）：

```python
"qwen-primary": ModelConfig(
    provider_model="qwen-plus",
    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    api_key_env="QWEN_API_KEY",
    supports_structured_output=True,
    structured_output_mode="json_object",
),
```

### 新增 Prompt 模板

在 `../config.py` 的 `PROMPT_TEMPLATES` 中注册：

```python
("translate", "v1"): PromptTemplate(
    system_template="将内容从${source_lang}翻译为${target_lang}",
),
```
