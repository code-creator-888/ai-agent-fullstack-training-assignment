"""FastAPI REST API：LLM Gateway 的 HTTP 入口。

端点：
  POST /v1/llm           — 统一调用（stream=true 时返回 SSE）
  POST /v1/llm/stream    — 流式 SSE 调用（兼容别名）
  GET  /v1/traces        — 查询调用审计记录
  GET  /v1/traces/stats  — 按模型聚合的 Token / 成本统计
"""

from __future__ import annotations

import json
from typing import Any

from dotenv import load_dotenv

load_dotenv()  # 自动读取 .env 文件到 os.environ

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

from gateway import (
    call_with_fallback,
    get_model_stats,
    get_traces,
    preflight_request,
    stream_with_fallback,
)
from models import GatewayError, LLMRequest, LLMResponse, ModelUsageStats

app = FastAPI(title="LLM Gateway", version="1.0.0")


# ──────────────────────────────────────────────
# 异常处理
# ──────────────────────────────────────────────

@app.exception_handler(GatewayError)
async def gateway_error_handler(_request: Request, exc: GatewayError) -> JSONResponse:
    """统一的 Gateway 业务异常响应。

    HTTP 状态码由 GatewayError.http_status 控制：
    - rate_limited → 429
    - provider_auth_error → 401
    - 其他业务异常 → 422
    """
    return JSONResponse(
        status_code=exc.http_status,
        content={"error_code": exc.error_code, "message": exc.message},
    )


# ──────────────────────────────────────────────
# REST 端点
# ──────────────────────────────────────────────

@app.post(
    "/v1/llm",
    response_model=LLMResponse,
    responses={
        200: {
            "description": "非流式 LLMResponse JSON / 流式 text/event-stream",
            "content": {
                "application/json": {
                    "schema": {"$ref": "#/components/schemas/LLMResponse"},
                },
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": 'data: {"type": "content.delta", ...}\n\n',
                },
            },
        },
    },
)
async def chat(request: LLMRequest):
    """统一调用入口：根据 stream 字段自动分流。

    - stream=false → 非流式调用，返回 LLMResponse JSON
    - stream=true  → 流式 SSE 调用，返回 StreamingResponse
    """
    if request.stream:
        return await _stream_response(request)
    return await call_with_fallback(request)


@app.post("/v1/llm/stream")
async def chat_stream(request: LLMRequest) -> StreamingResponse:
    """流式 SSE 调用（兼容别名，等同于 stream=true）。

    在返回 StreamingResponse 之前由 preflight_request() 统一执行 pre-flight：
    白名单 → 422 JSON，Prompt 模板 → 422 JSON，限流 → 429 JSON。
    """
    return await _stream_response(request)


async def _stream_response(request: LLMRequest) -> StreamingResponse:
    """构建流式 SSE 响应（含统一 pre-flight 检查）。"""
    # preflight_request 返回已渲染的 messages，直接透传给 stream_with_fallback，
    # 避免 Prompt 模板被渲染两次
    messages = preflight_request(request, check_rate_limit=True)

    async def event_generator():
        async for event in stream_with_fallback(request, messages=messages):
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
    )


@app.get("/v1/traces")
async def traces() -> list[dict[str, Any]]:
    """查询调用审计记录。"""
    return [t.model_dump() for t in get_traces()]


@app.get("/v1/traces/stats", response_model=list[ModelUsageStats])
async def trace_stats() -> list[ModelUsageStats]:
    """按平台模型聚合的 Token / 成本统计（成本治理视角）。"""
    return get_model_stats()
