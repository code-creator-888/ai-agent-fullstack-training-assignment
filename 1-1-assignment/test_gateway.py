"""Mock 测试：使用 FakeProvider 模拟供应商行为，不依赖真实 API。

测试场景：
- 正常调用：返回正确内容 + 审计记录
- 结构化输出：JSON 解析 + Schema 校验
- 主模型连续超时：自动 fallback 到备用模型
- 流式输出：SSE 事件格式正确 + 审计记录
- 非法请求：422 + 错误码
- 模型白名单校验（含流式）
- LLMResponse.model 返回平台名
- _apply_prompt 合并 system 消息
- validate_model_chain 校验
"""

from __future__ import annotations

import asyncio
import json
import sys
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# 确保 1-1-assignment 目录在 sys.path 中
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import (
    MODEL_CONFIGS,
    PROMPT_TEMPLATES,
    ModelConfig,
    PromptTemplate,
    calculate_cost,
    render_prompt,
)
from models import (
    CallTrace,
    GatewayError,
    LLMRequest,
    LLMResponse,
    Message,
    PromptSelection,
    ProviderResponse,
    Role,
    Usage,
)
from provider import (
    AnthropicProvider,
    OpenAICompatibleProvider,
    create_provider,
)


# ──────────────────────────────────────────────
# 辅助工具
# ──────────────────────────────────────────────

def make_request(
    model: str = "general-primary",
    content: str = "你好",
    stream: bool = False,
    response_schema: dict | None = None,
    response_format: dict | None = None,
    prompt: PromptSelection | None = None,
    messages: list[Message] | None = None,
    timeout_seconds: float = 30,
) -> LLMRequest:
    """快速构造一个测试请求。"""
    if messages is None:
        messages = [Message(role=Role.USER, content=content)]
    return LLMRequest(
        model=model,
        messages=messages,
        stream=stream,
        response_schema=response_schema,
        response_format=response_format,
        prompt=prompt,
        timeout_seconds=timeout_seconds,
    )


def make_fake_response(
    content: str = "你好！我是AI助手。",
    model: str = "deepseek-chat",
    input_tokens: int = 10,
    output_tokens: int = 20,
) -> ProviderResponse:
    """构造模拟的供应商响应（ProviderResponse）。"""
    return ProviderResponse(
        content=content,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


# ──────────────────────────────────────────────
# 测试：模型校验
# ──────────────────────────────────────────────

class TestModelValidation:
    """Pydantic 请求校验测试。"""

    def test_extra_field_forbidden(self):
        """未知字段应被拒绝。"""
        with pytest.raises(Exception):
            LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                unknown_field="hack",
            )

    def test_stream_and_schema_conflict(self):
        """stream=True 与 response_schema 不能同时使用。"""
        with pytest.raises(Exception):
            LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                stream=True,
                response_schema={"type": "object"},
            )

    def test_valid_request(self):
        """合法请求应通过校验。"""
        req = make_request()
        assert req.model == "general-primary"
        assert req.stream is False

    def test_invalid_role(self):
        """无效角色应被拒绝。"""
        with pytest.raises(Exception):
            Message(role="invalid_role", content="hi")

    def test_response_format_json_schema_extraction(self):
        """response_format 类型为 json_schema 时应提取 schema 到 response_schema。"""
        schema = {"type": "object", "properties": {"name": {"type": "string"}}}
        req = LLMRequest(
            model="general-primary",
            messages=[Message(role=Role.USER, content="hi")],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": schema},
            },
        )
        assert req.response_schema == schema
        assert req.response_format is not None

    def test_response_format_json_object_no_schema(self):
        """response_format 类型为 json_object 时不提取 schema（无显式 schema）。"""
        req = LLMRequest(
            model="general-primary",
            messages=[Message(role=Role.USER, content="hi")],
            response_format={"type": "json_object"},
        )
        assert req.response_schema is None

    def test_response_schema_takes_precedence(self):
        """response_schema 已设置时不被 response_format 覆盖。"""
        schema_a = {"type": "object", "properties": {"a": {"type": "string"}}}
        schema_b = {"type": "object", "properties": {"b": {"type": "string"}}}
        req = LLMRequest(
            model="general-primary",
            messages=[Message(role=Role.USER, content="hi")],
            response_schema=schema_a,
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "resp", "schema": schema_b},
            },
        )
        assert req.response_schema == schema_a  # 未被覆盖

    def test_response_format_unknown_type_rejected(self):
        """未知 response_format.type 应被拒绝（拼错 type 是高频错误）。"""
        with pytest.raises(Exception, match="response_format.type"):
            LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                response_format={"type": "bogus_type"},
            )

    def test_response_format_json_schema_missing_schema_rejected(self):
        """json_schema 模式缺少 schema 字段应被拒绝。"""
        with pytest.raises(Exception, match="json_schema.schema"):
            LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                response_format={
                    "type": "json_schema",
                    "json_schema": {"name": "resp"},  # 缺少 schema
                },
            )


# ──────────────────────────────────────────────
# 测试：Prompt 模板
# ──────────────────────────────────────────────

class TestPromptTemplate:
    """Prompt 模板渲染测试。"""

    def test_render_success(self):
        """正常渲染。"""
        result = render_prompt("knowledge_decision", "v1", {"product_name": "智能客服"})
        assert "智能客服" in result

    def test_missing_variable(self):
        """变量缺失应抛 GatewayError。"""
        with pytest.raises(GatewayError, match="missing_prompt_variable"):
            render_prompt("knowledge_decision", "v1", {})

    def test_template_not_found(self):
        """模板不存在应抛 GatewayError。"""
        with pytest.raises(GatewayError, match="prompt_not_found"):
            render_prompt("nonexistent", "v1", {})

    def test_invalid_placeholder(self):
        """模板占位符非法（如 "$100"）应抛 prompt_template_invalid。

        Template.substitute 对非法占位符抛 ValueError（非 KeyError），
        render_prompt 必须将其转换为 GatewayError，否则穿透为 500。
        """
        PROMPT_TEMPLATES[("bad_placeholder", "v1")] = PromptTemplate(
            system_template="价格是 $100 元",
        )
        try:
            with pytest.raises(GatewayError, match="prompt_template_invalid"):
                render_prompt("bad_placeholder", "v1", {})
        finally:
            del PROMPT_TEMPLATES[("bad_placeholder", "v1")]


# ──────────────────────────────────────────────
# 测试：成本计算
# ──────────────────────────────────────────────

class TestCostCalculation:
    """成本计算测试。"""

    def test_known_model(self):
        """已知模型的成本计算。"""
        cost = calculate_cost("deepseek-chat", 1_000_000, 1_000_000)
        assert cost == pytest.approx(0.27 + 1.10, abs=0.01)

    def test_unknown_model(self):
        """未知模型成本为 0。"""
        cost = calculate_cost("unknown-model", 1_000_000, 1_000_000)
        assert cost == 0.0


# ──────────────────────────────────────────────
# 测试：模型白名单
# ──────────────────────────────────────────────

class TestModelWhitelist:
    """模型白名单测试。"""

    def test_valid_model(self):
        """白名单内的模型应该存在。"""
        assert "general-primary" in MODEL_CONFIGS
        assert "general-backup" in MODEL_CONFIGS

    def test_invalid_model(self):
        """白名单外的模型不应存在。"""
        assert "gpt-4-turbo" not in MODEL_CONFIGS

    def test_validate_model_chain_rejects_invalid(self):
        """validate_model_chain 应拒绝白名单外的模型。"""
        from gateway import validate_model_chain

        with pytest.raises(GatewayError, match="model_not_found"):
            validate_model_chain("nonexistent-model")

    def test_validate_model_chain_accepts_valid(self):
        """validate_model_chain 应接受白名单内的模型。"""
        from gateway import validate_model_chain

        validate_model_chain("general-primary")  # 不应抛出


# ──────────────────────────────────────────────
# 测试：_apply_prompt 合并 system 消息
# ──────────────────────────────────────────────

class TestApplyPrompt:
    """_apply_prompt system 消息合并测试。"""

    def test_no_prompt_returns_unchanged(self):
        """无 prompt 模板时消息不变。"""
        from gateway import _apply_prompt

        msgs = [
            Message(role=Role.SYSTEM, content="原始 system"),
            Message(role=Role.USER, content="你好"),
        ]
        req = make_request(messages=msgs)
        result = _apply_prompt(req)
        assert len(result) == 2
        assert result[0].content == "原始 system"

    def test_prompt_merges_system(self):
        """模板 system + 原有 system 应合并（不丢弃）。"""
        from gateway import _apply_prompt

        msgs = [
            Message(role=Role.SYSTEM, content="原有 system 消息"),
            Message(role=Role.USER, content="如何退款？"),
        ]
        prompt = PromptSelection(
            name="knowledge_decision",
            version="v1",
            variables={"product_name": "测试产品"},
        )
        req = make_request(messages=msgs, prompt=prompt)
        result = _apply_prompt(req)

        system_msgs = [m for m in result if m.role == Role.SYSTEM]
        assert len(system_msgs) == 2  # 模板 + 原有
        assert "测试产品" in system_msgs[0].content  # 模板渲染在前
        assert "原有 system 消息" in system_msgs[1].content  # 原有保留在后


# ──────────────────────────────────────────────
# 测试：Gateway 核心逻辑（使用 Mock）
# ──────────────────────────────────────────────

class TestGatewayLogic:
    """使用 Mock 测试 Gateway 核心逻辑。"""

    @pytest.mark.asyncio
    async def test_normal_call(self):
        """正常调用应返回正确内容、平台模型名和审计记录。"""
        from gateway import call_with_fallback, _traces

        _traces.clear()
        fake_response = make_fake_response()

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_response,
        ):
            req = make_request()
            resp = await call_with_fallback(req)

            assert resp.content == "你好！我是AI助手。"
            # 修复验证：返回平台名而非供应商名
            assert resp.model == "general-primary"
            assert resp.attempts >= 1
            assert resp.request_id

            # 审计记录
            assert len(_traces) == 1
            trace = _traces[0]
            assert trace.status == "success"
            assert trace.actual_model == "deepseek-chat"  # 审计保留供应商名
            assert trace.requested_model == "general-primary"
            assert trace.cost_usd > 0

    @pytest.mark.asyncio
    async def test_structured_output_valid(self):
        """结构化输出校验通过。"""
        from gateway import call_with_fallback

        schema = {
            "type": "object",
            "properties": {
                "sentiment": {"type": "string"},
                "confidence": {"type": "number"},
            },
            "required": ["sentiment", "confidence"],
        }
        valid_json = json.dumps({"sentiment": "positive", "confidence": 0.95})
        fake_response = make_fake_response(content=valid_json)

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_response,
        ):
            req = make_request(response_schema=schema)
            resp = await call_with_fallback(req)

            assert resp.parsed is not None
            assert resp.parsed["sentiment"] == "positive"

    @pytest.mark.asyncio
    async def test_structured_output_invalid(self):
        """结构化输出校验失败。"""
        from gateway import call_with_fallback

        schema = {
            "type": "object",
            "properties": {"sentiment": {"type": "string"}},
            "required": ["sentiment"],
        }
        fake_response = make_fake_response(content="这不是JSON")

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_response,
        ):
            req = make_request(response_schema=schema)
            with pytest.raises(GatewayError, match="structured_output_invalid"):
                await call_with_fallback(req)

    @pytest.mark.asyncio
    async def test_fallback_on_timeout(self):
        """主模型连续超时 → 自动 fallback 到备用模型。"""
        from gateway import call_with_fallback, _traces
        from openai import APITimeoutError

        _traces.clear()
        call_count = 0
        fake_response = make_fake_response(
            content="备用模型的回复",
            model="gpt-4o-mini",
        )

        async def mock_complete(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            nonlocal call_count
            call_count += 1
            # 前 2 次调用（主模型）超时，后面（备用模型）正常返回
            if call_count <= 2:
                raise APITimeoutError(request=None)
            return fake_response

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            side_effect=mock_complete,
        ):
            req = make_request()
            resp = await call_with_fallback(req)

            assert resp.content == "备用模型的回复"
            # 返回平台名（备用模型的平台名）
            assert resp.model == "general-backup"
            assert resp.attempts == 3  # 主模型2次 + 备用模型1次

    @pytest.mark.asyncio
    async def test_model_not_found(self):
        """白名单外的模型应返回 model_not_found。"""
        from gateway import call_with_fallback

        req = make_request(model="nonexistent-model")
        with pytest.raises(GatewayError, match="model_not_found"):
            await call_with_fallback(req)

    @pytest.mark.asyncio
    async def test_all_models_unavailable(self):
        """所有模型都不可用应返回 model_unavailable。"""
        from gateway import call_with_fallback, _traces
        from openai import APIConnectionError

        _traces.clear()

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            side_effect=APIConnectionError(request=None),
        ):
            req = make_request()
            with pytest.raises(GatewayError, match="model_unavailable"):
                await call_with_fallback(req)

            # 应该有 error 审计记录
            error_traces = [t for t in _traces if t.status == "error"]
            assert len(error_traces) >= 1

    @pytest.mark.asyncio
    async def test_prompt_template_integration(self):
        """Prompt 模板渲染 + 调用：验证 system 消息合并。"""
        from gateway import call_with_fallback

        fake_response = make_fake_response()
        prompt = PromptSelection(
            name="knowledge_decision",
            version="v1",
            variables={"product_name": "测试产品"},
        )

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_response,
        ) as mock:
            req = make_request(prompt=prompt)
            resp = await call_with_fallback(req)

            # 验证消息中包含渲染后的 system 消息
            call_args = mock.call_args
            messages = call_args.kwargs.get(
                "messages", call_args.args[0] if call_args.args else []
            )
            system_msgs = [m for m in messages if m.role == Role.SYSTEM]
            assert len(system_msgs) >= 1
            assert "测试产品" in system_msgs[0].content


# ──────────────────────────────────────────────
# 测试：流式输出 + 审计
# ──────────────────────────────────────────────

class TestStreaming:
    """流式输出 + 审计测试。"""

    @pytest.mark.asyncio
    async def test_stream_normal(self):
        """正常流式输出应产生正确的 SSE 事件 + 审计记录。"""
        from gateway import stream_with_fallback, _traces

        _traces.clear()

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            # 模拟文本块
            for chunk in ["你好", "！", "我是", "AI", "助手。"]:
                yield ProviderResponse(
                    text_delta=chunk, model="deepseek-chat",
                )
            # 模拟 usage 信息（显式 is_usage_chunk）
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=10, output_tokens=20, total_tokens=30,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            deltas = [e for e in events if e["type"] == "content.delta"]
            completed = [e for e in events if e["type"] == "response.completed"]

            assert len(deltas) == 5
            assert "".join(e["delta"] for e in deltas) == "你好！我是AI助手。"
            assert len(completed) == 1
            # completed 事件应包含 usage
            assert "usage" in completed[0]

            # 流式审计记录
            assert len(_traces) == 1
            trace = _traces[0]
            assert trace.status == "success"
            assert trace.input_tokens == 10
            assert trace.output_tokens == 20

    @pytest.mark.asyncio
    async def test_stream_model_not_found_via_validate(self):
        """validate_model_chain 应在 endpoint 层拦截白名单外模型。"""
        from gateway import validate_model_chain

        with pytest.raises(GatewayError, match="model_not_found"):
            validate_model_chain("nonexistent-model")


# ──────────────────────────────────────────────
# 测试：Anthropic 协议适配器
# ──────────────────────────────────────────────

class TestAnthropicProvider:
    """Anthropic Messages 协议 Mock 测试。"""

    @pytest.mark.asyncio
    async def test_anthropic_complete(self):
        """非流式调用：验证 system 提取、max_tokens 传参、响应解析。"""
        config = MODEL_CONFIGS["anthropic-claude"]
        provider = AnthropicProvider(config)

        # Mock Anthropic 响应对象
        fake_msg = type("FakeMsg", (), {
            "content": [type("FakeBlock", (), {"type": "text", "text": "Hello from Claude"})()],
            "model": "claude-sonnet-4-6",
            "usage": type("FakeUsage", (), {
                "input_tokens": 15, "output_tokens": 25,
            })(),
        })()

        fake_client = AsyncMock()
        fake_client.messages.create = AsyncMock(return_value=fake_msg)
        provider._client = fake_client

        messages = [
            Message(role=Role.SYSTEM, content="你是助手"),
            Message(role=Role.USER, content="你好"),
        ]
        result = await provider.complete(messages)

        assert result.content == "Hello from Claude"
        assert result.input_tokens == 15
        assert result.output_tokens == 25
        assert result.total_tokens == 40

        # 验证 system 被提取为顶层参数，不在 messages 中
        call_kwargs = fake_client.messages.create.call_args.kwargs
        assert call_kwargs["system"] == "你是助手"
        assert all(m["role"] != "system" for m in call_kwargs["messages"])
        assert call_kwargs["max_tokens"] == 4096  # PROTOCOL_DEFAULT_MAX_TOKENS

    @pytest.mark.asyncio
    async def test_anthropic_stream(self):
        """流式调用：验证 text 事件 → text_delta 映射 + usage 收集。"""
        config = MODEL_CONFIGS["anthropic-claude"]
        provider = AnthropicProvider(config)

        # 构造 Mock 流事件
        text_event_1 = type("E", (), {"type": "text", "text": "你好"})()
        text_event_2 = type("E", (), {"type": "text", "text": "世界"})()

        final_msg = type("FakeMsg", (), {
            "model": "claude-sonnet-4-6",
            "usage": type("FakeUsage", (), {
                "input_tokens": 8, "output_tokens": 4,
            })(),
        })()

        async def mock_events():
            yield text_event_1
            yield text_event_2

        class FakeStream:
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            def __aiter__(self):
                return mock_events()
            async def get_final_message(self):
                return final_msg

        fake_client = AsyncMock()
        fake_client.messages.stream = MagicMock(return_value=FakeStream())
        provider._client = fake_client

        messages = [Message(role=Role.USER, content="说两个字")]
        results = []
        async for pr in provider.stream(messages):
            results.append(pr)

        # 2 个 text 事件 + 1 个 usage chunk
        assert len(results) == 3
        assert results[0].text_delta == "你好"
        assert results[1].text_delta == "世界"
        assert results[2].is_usage_chunk is True
        assert results[2].input_tokens == 8
        assert results[2].output_tokens == 4

    @pytest.mark.asyncio
    async def test_anthropic_schema_injection(self):
        """结构化输出：Schema 应注入 system 参数（Anthropic 无原生 JSON mode）。"""
        config = MODEL_CONFIGS["anthropic-claude"]
        provider = AnthropicProvider(config)

        fake_msg = type("FakeMsg", (), {
            "content": [type("FakeBlock", (), {"type": "text", "text": '{"ok": true}'})()],
            "model": "claude-sonnet-4-6",
            "usage": type("FakeUsage", (), {
                "input_tokens": 10, "output_tokens": 5,
            })(),
        })()

        fake_client = AsyncMock()
        fake_client.messages.create = AsyncMock(return_value=fake_msg)
        provider._client = fake_client

        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        messages = [Message(role=Role.USER, content="test")]
        await provider.complete(messages, response_schema=schema)

        call_kwargs = fake_client.messages.create.call_args.kwargs
        # 无原始 system 消息时，应自动创建并注入 Schema
        assert "system" in call_kwargs
        assert "JSON Schema" in call_kwargs["system"]

    def test_create_provider_factory(self):
        """工厂函数应根据 protocol 返回正确的适配器类型。"""
        openai_config = ModelConfig(
            provider_model="test", base_url="http://test", api_key_env="K",
        )
        anthropic_config = ModelConfig(
            provider_model="test", base_url="http://test", api_key_env="K",
            protocol="anthropic",
        )

        p1 = create_provider(openai_config)
        p2 = create_provider(anthropic_config)

        assert isinstance(p1, OpenAICompatibleProvider)
        assert isinstance(p2, AnthropicProvider)


# ──────────────────────────────────────────────
# 测试：TTFT 度量
# ──────────────────────────────────────────────

class TestTTFT:
    """TTFT（首 Token 时间）度量测试。"""

    @pytest.mark.asyncio
    async def test_stream_ttft_recorded(self):
        """流式调用应记录 ttft_ms > 0。"""
        from gateway import stream_with_fallback, _traces

        _traces.clear()

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            await asyncio.sleep(0.05)  # 模拟首 Token 延迟
            yield ProviderResponse(text_delta="你好", model="deepseek-chat")
            yield ProviderResponse(text_delta="世界", model="deepseek-chat")
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=5, output_tokens=4, total_tokens=9,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            async for _ in stream_with_fallback(req):
                pass

            assert len(_traces) == 1
            assert _traces[0].ttft_ms is not None
            assert _traces[0].ttft_ms > 0

    @pytest.mark.asyncio
    async def test_stream_ttft_in_completed_event(self):
        """response.completed SSE 事件应包含 ttft_ms。"""
        from gateway import stream_with_fallback

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            yield ProviderResponse(text_delta="A", model="m")
            yield ProviderResponse(
                text_delta="", model="m",
                input_tokens=1, output_tokens=1, total_tokens=2,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            completed = [e for e in events if e["type"] == "response.completed"]
            assert len(completed) == 1
            assert "ttft_ms" in completed[0]
            assert completed[0]["ttft_ms"] is not None

    @pytest.mark.asyncio
    async def test_non_stream_ttft_is_none(self):
        """非流式调用的 ttft_ms 应为 None。"""
        from gateway import call_with_fallback

        fake_response = make_fake_response()
        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_response,
        ):
            req = make_request()
            resp = await call_with_fallback(req)
            assert resp.ttft_ms is None


# ──────────────────────────────────────────────
# 测试：按模型限流 429
# ──────────────────────────────────────────────

class TestRateLimiting:
    """线程安全按模型限流测试。"""

    @pytest.mark.asyncio
    async def test_rate_limit_exceeded(self):
        """rpm=2 时第 3 次调用应抛出 rate_limited。"""
        from gateway import _ModelRateLimiter

        limiter = _ModelRateLimiter()
        await limiter.acquire("test-rl-model", 2)
        await limiter.acquire("test-rl-model", 2)

        with pytest.raises(GatewayError, match="rate_limited"):
            await limiter.acquire("test-rl-model", 2)

    @pytest.mark.asyncio
    async def test_rate_limit_per_model_isolation(self):
        """模型 A 触发限流不影响模型 B。"""
        from gateway import _ModelRateLimiter

        limiter = _ModelRateLimiter()
        await limiter.acquire("model-A", 1)

        with pytest.raises(GatewayError, match="rate_limited"):
            await limiter.acquire("model-A", 1)

        # 模型 B 不受影响
        await limiter.acquire("model-B", 1)  # 不应抛出

    @pytest.mark.asyncio
    async def test_rate_limit_sliding_window(self):
        """窗口滑过后新请求应可通过。"""
        from gateway import _ModelRateLimiter

        limiter = _ModelRateLimiter()
        await limiter.acquire("test-sw-model", 1)

        with pytest.raises(GatewayError, match="rate_limited"):
            await limiter.acquire("test-sw-model", 1)

        # 模拟时间前进 61 秒，窗口外记录应被清除
        original_now = time.monotonic
        time.monotonic = lambda: original_now() + 61.0
        try:
            await limiter.acquire("test-sw-model", 1)  # 不应抛出
        finally:
            time.monotonic = original_now

    @pytest.mark.asyncio
    async def test_rate_limit_zero_means_unlimited(self):
        """rpm=0 表示不限制。"""
        from gateway import _ModelRateLimiter

        limiter = _ModelRateLimiter()
        for _ in range(100):
            await limiter.acquire("test-unlimited", 0)


# ──────────────────────────────────────────────
# 测试：模型隔离
# ──────────────────────────────────────────────

class TestModelIsolation:
    """验证不同协议模型使用正确的适配器。"""

    def test_openai_model_uses_openai_provider(self):
        """OpenAI 协议模型应使用 OpenAICompatibleProvider。"""
        config = MODEL_CONFIGS["general-primary"]
        provider = create_provider(config)
        assert isinstance(provider, OpenAICompatibleProvider)

    def test_anthropic_model_uses_anthropic_provider(self):
        """Anthropic 协议模型应使用 AnthropicProvider。"""
        config = MODEL_CONFIGS["anthropic-claude"]
        provider = create_provider(config)
        assert isinstance(provider, AnthropicProvider)


# ──────────────────────────────────────────────
# 测试：HTTP 状态码契约
# ──────────────────────────────────────────────

class TestHTTPStatusContract:
    """HTTP 状态码映射契约测试。

    确保 GatewayError.http_status 映射稳定，
    防止重构翻转映射条件或删掉 pre-flight 调用时测试能捕获。
    """

    def test_gateway_error_rate_limited_429(self):
        """rate_limited 错误码应映射为 HTTP 429。"""
        exc = GatewayError("rate_limited", "test")
        assert exc.http_status == 429

    def test_gateway_error_auth_401(self):
        """provider_auth_error 应映射为 HTTP 401。"""
        exc = GatewayError("provider_auth_error", "test")
        assert exc.http_status == 401

    def test_gateway_error_default_422(self):
        """未注册错误码应默认 HTTP 422。"""
        exc = GatewayError("structured_output_invalid", "test")
        assert exc.http_status == 422

    def test_gateway_error_custom_status(self):
        """显式 http_status 应覆盖默认映射。"""
        exc = GatewayError("custom_error", "test", http_status=503)
        assert exc.http_status == 503

    @pytest.mark.asyncio
    async def test_validate_rate_limit_raises_429(self):
        """validate_rate_limit 在所有模型超限时抛出 rate_limited (429)。"""
        from gateway import validate_rate_limit, _ModelRateLimiter
        import gateway as gw

        # 临时给 fallback 链中所有模型设置限流，避免 backup 的 rpm=0 无条件放行
        rl_config_primary = ModelConfig(
            provider_model="test-p", base_url="http://test", api_key_env="K",
            rate_limit_rpm=1,
        )
        rl_config_backup = ModelConfig(
            provider_model="test-b", base_url="http://test", api_key_env="K",
            rate_limit_rpm=1,
        )
        original_primary = MODEL_CONFIGS["general-primary"]
        original_backup = MODEL_CONFIGS["general-backup"]
        MODEL_CONFIGS["general-primary"] = rl_config_primary
        MODEL_CONFIGS["general-backup"] = rl_config_backup
        # 临时替换限流器实例避免污染全局状态
        original_limiter = gw._rate_limiter
        gw._rate_limiter = _ModelRateLimiter()
        try:
            # 填满两个模型的配额
            await gw._rate_limiter.acquire("general-primary", 1)
            await gw._rate_limiter.acquire("general-backup", 1)
            with pytest.raises(GatewayError) as exc_info:
                validate_rate_limit("general-primary")
            assert exc_info.value.error_code == "rate_limited"
            assert exc_info.value.http_status == 429
        finally:
            MODEL_CONFIGS["general-primary"] = original_primary
            MODEL_CONFIGS["general-backup"] = original_backup
            gw._rate_limiter = original_limiter

    @pytest.mark.asyncio
    async def test_validate_rate_limit_passes_when_under_limit(self):
        """validate_rate_limit 未超限时应正常通过。"""
        from gateway import validate_rate_limit
        validate_rate_limit("general-primary")  # rpm=0 → 不限制

    @pytest.mark.asyncio
    async def test_streaming_provider_auth_error_event(self):
        """流式调用认证失败应产生 provider_auth_error SSE 事件。"""
        from gateway import stream_with_fallback
        from openai import AuthenticationError

        auth_error = AuthenticationError(
            message="Invalid API key",
            response=MagicMock(),
            body=None,
        )

        # AsyncMock 无法正确通过 async for 传播异常，
        # 需要用 async generator 函数 + yield 哨兵
        async def fake_auth_error_stream(*args, **kwargs):
            raise auth_error
            yield  # pragma: no cover — 使其成为 async generator

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_auth_error_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            error_events = [e for e in events if e["type"] == "error"]
            assert len(error_events) == 1
            assert error_events[0]["error_code"] == "provider_auth_error"

    @pytest.mark.asyncio
    async def test_would_accept_does_not_consume_quota(self):
        """would_accept 只读检查，不应修改窗口内容。"""
        from gateway import _ModelRateLimiter

        limiter = _ModelRateLimiter()
        await limiter.acquire("wa-test", 2)
        # would_accept 多次调用不应消费配额
        assert limiter.would_accept("wa-test", 2) is True
        assert limiter.would_accept("wa-test", 2) is True
        # 再 acquire 一次，还有 1 个配额
        await limiter.acquire("wa-test", 2)
        # 现在满了
        assert limiter.would_accept("wa-test", 2) is False


# ──────────────────────────────────────────────
# 测试：流式重试（指数退避 + 全局预算）
# ──────────────────────────────────────────────

class TestStreamRetry:
    """流式首内容前临时失败的指数退避重试测试。"""

    @pytest.mark.asyncio
    async def test_stream_retry_before_emit(self):
        """流首内容前可重试异常应触发指数退避重试。"""
        from gateway import stream_with_fallback, _traces
        from openai import APITimeoutError

        _traces.clear()
        call_count = 0

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                # 第一次尝试失败（流未开始）
                raise APITimeoutError(request=None)
            # 第二次尝试成功
            yield ProviderResponse(text_delta="重试成功", model="deepseek-chat")
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=5, output_tokens=3, total_tokens=8,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            # 应该成功
            completed = [e for e in events if e["type"] == "response.completed"]
            assert len(completed) == 1
            # 应重试：调用次数 > 1
            assert call_count == 2
            # 审计记录应记录 attempts > 1
            assert len(_traces) == 1
            assert _traces[0].attempts >= 2

    @pytest.mark.asyncio
    async def test_stream_no_retry_after_emit(self):
        """流已开始后不应重试，直接返回 stream_interrupted。"""
        from gateway import stream_with_fallback, _traces
        from openai import APIConnectionError

        _traces.clear()

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            # 先发一些内容
            yield ProviderResponse(text_delta="已开始", model="deepseek-chat")
            # 然后失败
            raise APIConnectionError(request=None)

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            error_events = [e for e in events if e["type"] == "error"]
            assert len(error_events) == 1
            assert error_events[0]["error_code"] == "stream_interrupted"

    @pytest.mark.asyncio
    async def test_stream_global_budget_timeout(self):
        """全局时间预算耗尽时应切换到下一个模型或返回失败。"""
        from gateway import stream_with_fallback, _traces
        from openai import APITimeoutError

        _traces.clear()

        async def always_timeout(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            raise APITimeoutError(request=None)
            yield  # pragma: no cover — 使其成为 async generator

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=always_timeout,
        ):
            # 用极短的超时确保全局预算快速耗尽
            req = make_request(timeout_seconds=0.3)
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            error_events = [e for e in events if e["type"] == "error"]
            assert len(error_events) >= 1
            # 最终应该是 model_unavailable
            last_error = error_events[-1]
            assert last_error["error_code"] == "model_unavailable"

    @pytest.mark.asyncio
    async def test_stream_attempts_tracked_in_trace(self):
        """流式审计记录应正确跟踪 attempts 计数。"""
        from gateway import stream_with_fallback, _traces
        from openai import APITimeoutError

        _traces.clear()
        call_count = 0

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise APITimeoutError(request=None)
            # 第三次成功（主模型重试1次 + 备用模型第1次）
            yield ProviderResponse(text_delta="成功", model="gpt-4o-mini")
            yield ProviderResponse(
                text_delta="", model="gpt-4o-mini",
                input_tokens=3, output_tokens=2, total_tokens=5,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            completed = [e for e in events if e["type"] == "response.completed"]
            assert len(completed) == 1
            # 审计应记录正确的 attempts
            assert len(_traces) == 1
            assert _traces[0].attempts == 3


# ──────────────────────────────────────────────
# 测试：统一端点 stream=true
# ──────────────────────────────────────────────

class TestUnifiedEndpoint:
    """统一 /v1/llm 端点测试。"""

    def test_response_format_field_accepted(self):
        """响应格式字段应被接受。"""
        req = LLMRequest(
            model="general-primary",
            messages=[Message(role=Role.USER, content="hi")],
            response_format={"type": "json_object"},
        )
        assert req.response_format == {"type": "json_object"}
        # json_object 无显式 schema，不提取到 response_schema；
        # 但 response_format 原样保留，供 provider 层做模式协商
        assert req.response_schema is None
        assert req.response_format == {"type": "json_object"}

    def test_stream_true_with_response_format_json_object(self):
        """stream=True + response_format={type:json_object} 应允许。

        response_format 原样透传给 provider，不经过 response_schema 提取。
        """
        req = LLMRequest(
            model="general-primary",
            messages=[Message(role=Role.USER, content="hi")],
            stream=True,
            response_format={"type": "json_object"},
        )
        assert req.stream is True
        assert req.response_schema is None
        # 关键：response_format 保留，provider 可据此做 json_object 协商
        assert req.response_format == {"type": "json_object"}

    @pytest.mark.asyncio
    async def test_post_v1_llm_non_stream(self):
        """POST /v1/llm stream=false 应返回 LLMResponse JSON。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app
        from gateway import _traces

        _traces.clear()
        fake_resp = make_fake_response()

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_resp,
        ):
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
            })
            assert resp.status_code == 200
            data = resp.json()
            assert data["content"] == "你好！我是AI助手。"
            assert data["model"] == "general-primary"
            assert "request_id" in data

    @pytest.mark.asyncio
    async def test_post_v1_llm_stream_true_sse(self):
        """POST /v1/llm stream=true 应返回 text/event-stream。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            yield ProviderResponse(text_delta="你好", model="deepseek-chat")
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=5, output_tokens=3, total_tokens=8,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            })
            assert resp.status_code == 200
            assert "text/event-stream" in resp.headers.get("content-type", "")
            # 解析 SSE 事件
            lines = [l for l in resp.text.split("\n") if l.startswith("data:")]
            assert len(lines) >= 2  # 至少 content.delta + response.completed
            # 第一个事件应该是 content.delta
            first_event = json.loads(lines[0].replace("data: ", ""))
            assert first_event["type"] == "content.delta"
            assert first_event["delta"] == "你好"


# ──────────────────────────────────────────────
# 测试：stream_interrupted usage 审计
# ──────────────────────────────────────────────

class TestStreamInterruptedUsage:
    """流中断场景下 usage 审计完整性测试。"""

    @pytest.mark.asyncio
    async def test_stream_interrupted_trace_has_usage(self):
        """stream_interrupted 审计应包含已收集的 usage。"""
        from gateway import stream_with_fallback, _traces
        from openai import APIConnectionError

        _traces.clear()

        async def fake_stream(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            # 先发一些内容
            yield ProviderResponse(text_delta="已开始", model="deepseek-chat")
            # 发 usage
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=10, output_tokens=5, total_tokens=15,
                is_usage_chunk=True,
            )
            # 然后失败
            raise APIConnectionError(request=None)

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = make_request()
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            # 审计记录应包含已收集的 usage
            assert len(_traces) == 1
            trace = _traces[0]
            assert trace.error_code == "stream_interrupted"
            assert trace.input_tokens == 10
            assert trace.output_tokens == 5
            assert trace.cost_usd > 0


# ──────────────────────────────────────────────
# 回归测试：N1 / N2（流式结构化输出 + json_object 模式）
# ──────────────────────────────────────────────

class TestStreamStructuredRegression:
    """N1/N2 回归测试：验证 response_format 和 response_schema 正确透传到 provider。"""

    @pytest.mark.asyncio
    async def test_stream_json_object_passes_response_format(self):
        """N1: stream=True + json_object 应将 response_format 透传给 provider。

        之前只传 response_schema（恒为 None），导致约束完全丢失。
        现在同时传 response_format，provider 据此做 json_object 协商。
        """
        from gateway import stream_with_fallback

        captured_format = None

        async def fake_stream(messages, response_format=None, response_schema=None,
                              timeout_seconds=30, max_tokens=None):
            nonlocal captured_format
            captured_format = response_format
            yield ProviderResponse(text_delta="ok", model="deepseek-chat")
            yield ProviderResponse(
                text_delta="", model="deepseek-chat",
                input_tokens=3, output_tokens=1, total_tokens=4,
                is_usage_chunk=True,
            )

        with patch(
            "provider.OpenAICompatibleProvider.stream",
            side_effect=fake_stream,
        ):
            req = LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                stream=True,
                response_format={"type": "json_object"},
            )
            events = []
            async for event in stream_with_fallback(req):
                events.append(event)

            # N1 核心断言：provider 收到了 response_format
            assert captured_format == {"type": "json_object"}
            # response_schema 应为 None（json_object 不提取 schema）
            completed = [e for e in events if e["type"] == "response.completed"]
            assert len(completed) == 1

    @pytest.mark.asyncio
    async def test_non_stream_json_object_passes_response_format(self):
        """N2: 非流式 json_object 也应将 response_format 传给 provider stream。

        json_object 是 general-primary 的配置模式（config.py:41），
        必须确保 provider 收到响应格式指令而不是仅靠 response_schema is None 推断。
        """
        from gateway import call_with_fallback

        captured_format = None

        async def fake_complete(messages, response_format=None, response_schema=None,
                                timeout_seconds=30, max_tokens=None):
            nonlocal captured_format
            captured_format = response_format
            return ProviderResponse(
                content='{"ok": true}', model="deepseek-chat",
                input_tokens=5, output_tokens=3, total_tokens=8,
            )

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            side_effect=fake_complete,
        ):
            req = LLMRequest(
                model="general-primary",
                messages=[Message(role=Role.USER, content="hi")],
                response_format={"type": "json_object"},
            )
            resp = await call_with_fallback(req)
            # N2 核心断言：provider 收到了 response_format
            assert captured_format == {"type": "json_object"}


# ──────────────────────────────────────────────
# 守卫测试：OpenAPI schema 可生成
# ──────────────────────────────────────────────

class TestOpenAPISchemaGuard:
    """守卫：确保 OpenAPI schema 能正常生成。

    防止 responses 写法错误导致 /openapi.json 500，
    进而让 Swagger UI / ReDoc 完全不可用。
    """

    def test_openapi_json_generates(self):
        """GET /openapi.json 必须返回 200，不能有序列化错误。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        client = TestClient(fastapi_app)
        resp = client.get("/openapi.json")
        assert resp.status_code == 200
        schema = resp.json()
        # 基本结构完整性
        assert "paths" in schema
        assert "/v1/llm" in schema["paths"]
        # 200 响应应包含双 content type
        llm_200 = schema["paths"]["/v1/llm"]["post"]["responses"]["200"]
        content_types = llm_200.get("content", {})
        assert "application/json" in content_types
        assert "text/event-stream" in content_types


# ──────────────────────────────────────────────
# 测试：按模型聚合统计接口
# ──────────────────────────────────────────────

class TestModelUsageStats:
    """GET /v1/traces/stats 按模型聚合 Token / 成本统计测试。"""

    @pytest.mark.asyncio
    async def test_stats_aggregates_by_model(self):
        """多次成功调用后，统计接口按平台模型聚合次数 / Token / 成本。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app
        from gateway import _traces

        _traces.clear()
        fake_resp = make_fake_response()  # input=10 output=20

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            return_value=fake_resp,
        ):
            client = TestClient(fastapi_app)
            for _ in range(2):
                resp = client.post("/v1/llm", json={
                    "model": "general-primary",
                    "messages": [{"role": "user", "content": "hi"}],
                })
                assert resp.status_code == 200
            resp = client.post("/v1/llm", json={
                "model": "general-backup",
                "messages": [{"role": "user", "content": "hi"}],
            })
            assert resp.status_code == 200

            stats_resp = client.get("/v1/traces/stats")
            assert stats_resp.status_code == 200
            stats = {
                (s["requested_model"], s["actual_model"]): s
                for s in stats_resp.json()
            }

            primary = stats[("general-primary", "deepseek-chat")]
            assert primary["total_calls"] == 2
            assert primary["success_calls"] == 2
            assert primary["error_calls"] == 0
            assert primary["input_tokens"] == 20
            assert primary["output_tokens"] == 40
            assert primary["total_tokens"] == 60
            single_cost = calculate_cost("deepseek-chat", 10, 20)
            assert primary["cost_usd"] == pytest.approx(2 * single_cost, abs=1e-8)

            backup = stats[("general-backup", "gpt-4o-mini")]
            assert backup["total_calls"] == 1
            assert backup["success_calls"] == 1
            assert backup["input_tokens"] == 10
            assert backup["output_tokens"] == 20
            assert backup["cost_usd"] == pytest.approx(
                calculate_cost("gpt-4o-mini", 10, 20), abs=1e-8
            )

    @pytest.mark.asyncio
    async def test_stats_fallback_cost_attributed_to_actual_model(self):
        """fallback 调用的成本归实际计费模型桶（gpt-4o-mini 价）。

        主模型 2 次超时后备用模型成功：trace 记 requested=general-primary /
        actual=gpt-4o-mini，成本必须按 gpt-4o-mini 计价（1.35e-05），
        不得按请求模型的 deepseek 价（2.47e-05）归入请求桶。
        """
        from fastapi.testclient import TestClient
        from app import app as fastapi_app
        from gateway import _traces
        from openai import APITimeoutError

        _traces.clear()
        call_count = 0
        fake_resp = make_fake_response(content="备用回复", model="gpt-4o-mini")

        async def mock_complete(messages, response_format=None, response_schema=None, timeout_seconds=30, max_tokens=None):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:  # 主模型 2 次尝试均超时
                raise APITimeoutError(request=None)
            return fake_resp

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            side_effect=mock_complete,
        ):
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
            })
            assert resp.status_code == 200

            stats = {
                (s["requested_model"], s["actual_model"]): s
                for s in client.get("/v1/traces/stats").json()
            }
            # 成本归实际计费模型 gpt-4o-mini，而非请求模型的 deepseek 价
            fallback_bucket = stats[("general-primary", "gpt-4o-mini")]
            assert fallback_bucket["success_calls"] == 1
            assert fallback_bucket["cost_usd"] == pytest.approx(
                calculate_cost("gpt-4o-mini", 10, 20), abs=1e-8
            )
            assert ("general-primary", "deepseek-chat") not in stats

    @pytest.mark.asyncio
    async def test_stats_includes_error_calls(self):
        """失败调用计入 error_calls，tokens / 成本为 0。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app
        from gateway import _traces
        from openai import APIConnectionError

        _traces.clear()

        with patch(
            "provider.OpenAICompatibleProvider.complete",
            new_callable=AsyncMock,
            side_effect=APIConnectionError(request=None),
        ):
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
            })
            assert resp.status_code == 422  # model_unavailable
            assert resp.json()["error_code"] == "model_unavailable"

            stats = {
                (s["requested_model"], s["actual_model"]): s
                for s in client.get("/v1/traces/stats").json()
            }
            # 全部失败时 actual_model 为空串，归入 (requested, "") 桶
            primary = stats[("general-primary", "")]
            assert primary["total_calls"] == 1
            assert primary["success_calls"] == 0
            assert primary["error_calls"] == 1
            assert primary["total_tokens"] == 0
            assert primary["cost_usd"] == 0.0


# ──────────────────────────────────────────────
# 测试：Prompt 模板错误统一 422 JSON
# ──────────────────────────────────────────────

class TestPromptErrorContract:
    """Prompt 模板错误应走统一 422 JSON 错误响应（而非 500）。

    此前 render_prompt 的 KeyError 未转换：非流式冒泡为 500，流式在
    StreamingResponse 内部炸开。修复后两条路径都返回
    {"error_code", "message"} JSON（流式由 pre-flight 拦截）。
    """

    @pytest.mark.asyncio
    async def test_prompt_not_found_422(self):
        """未注册模板 → 422 prompt_not_found。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        client = TestClient(fastapi_app)
        resp = client.post("/v1/llm", json={
            "model": "general-primary",
            "messages": [{"role": "user", "content": "hi"}],
            "prompt": {"name": "nonexistent", "version": "v1", "variables": {}},
        })
        assert resp.status_code == 422
        assert resp.headers["content-type"].startswith("application/json")
        assert resp.json()["error_code"] == "prompt_not_found"

    @pytest.mark.asyncio
    async def test_missing_prompt_variable_422(self):
        """模板变量缺失 → 422 missing_prompt_variable。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        client = TestClient(fastapi_app)
        resp = client.post("/v1/llm", json={
            "model": "general-primary",
            "messages": [{"role": "user", "content": "hi"}],
            "prompt": {"name": "knowledge_decision", "version": "v1", "variables": {}},
        })
        assert resp.status_code == 422
        assert resp.json()["error_code"] == "missing_prompt_variable"

    @pytest.mark.asyncio
    async def test_missing_prompt_variable_stream_422_json(self):
        """流式路径 prompt 错误 → 422 JSON（pre-flight 拦截，非 SSE 内嵌 error）。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        client = TestClient(fastapi_app)
        resp = client.post("/v1/llm", json={
            "model": "general-primary",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "prompt": {"name": "knowledge_decision", "version": "v1", "variables": {}},
        })
        assert resp.status_code == 422
        assert "application/json" in resp.headers["content-type"]
        assert "text/event-stream" not in resp.headers["content-type"]
        assert resp.json()["error_code"] == "missing_prompt_variable"

    @pytest.mark.asyncio
    async def test_prompt_template_invalid_422(self):
        """模板占位符非法 → 422 prompt_template_invalid（非流式）。

        Template.substitute 的 ValueError 曾穿透 except KeyError 造成 500，
        本测试钉住修复后的正确行为。
        """
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        PROMPT_TEMPLATES[("bad_placeholder", "v1")] = PromptTemplate(
            system_template="价格是 $100 元",
        )
        try:
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
                "prompt": {"name": "bad_placeholder", "version": "v1", "variables": {}},
            })
            assert resp.status_code == 422
            assert resp.json()["error_code"] == "prompt_template_invalid"
        finally:
            del PROMPT_TEMPLATES[("bad_placeholder", "v1")]

    @pytest.mark.asyncio
    async def test_prompt_template_invalid_stream_422_json(self):
        """模板占位符非法 → 422 JSON（流式 pre-flight，非 SSE 内嵌 error）。"""
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        PROMPT_TEMPLATES[("bad_placeholder", "v1")] = PromptTemplate(
            system_template="价格是 $100 元",
        )
        try:
            client = TestClient(fastapi_app)
            resp = client.post("/v1/llm", json={
                "model": "general-primary",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
                "prompt": {"name": "bad_placeholder", "version": "v1", "variables": {}},
            })
            assert resp.status_code == 422
            assert "application/json" in resp.headers["content-type"]
            assert "text/event-stream" not in resp.headers["content-type"]
            assert resp.json()["error_code"] == "prompt_template_invalid"
        finally:
            del PROMPT_TEMPLATES[("bad_placeholder", "v1")]

    @pytest.mark.asyncio
    async def test_preflight_error_priority_consistent(self):
        """同一请求（白名单外模型 + 未注册模板）两条路径返回同一错误码。

        preflight_request 统一校验顺序：白名单 → Prompt → 限流，
        非流式与流式都必须先报 model_not_found（此前非流式报
        prompt_not_found、流式报 model_not_found，优先级分叉）。
        """
        from fastapi.testclient import TestClient
        from app import app as fastapi_app

        client = TestClient(fastapi_app)
        body = {
            "model": "nonexistent-model",
            "messages": [{"role": "user", "content": "hi"}],
            "prompt": {"name": "nonexistent", "version": "v1", "variables": {}},
        }
        for stream in (False, True):
            resp = client.post("/v1/llm", json={**body, "stream": stream})
            assert resp.status_code == 422
            assert "application/json" in resp.headers["content-type"]
            assert resp.json()["error_code"] == "model_not_found"

    @pytest.mark.asyncio
    async def test_gateway_layer_error_priority_consistent(self):
        """gateway 层直接调用（不经 HTTP）两条路径也必须同一错误码。

        HTTP 层由 app 的 preflight_request 拦截后，gateway 层若不共用同一
        决策仍会分叉：此前 call_with_fallback 走 preflight（先白名单），
        而 stream_with_fallback 仍先 _apply_prompt → 报 prompt_not_found。
        """
        from gateway import call_with_fallback, stream_with_fallback
        from models import LLMRequest, Message, Role

        req = LLMRequest(
            model="nonexistent-model",
            messages=[Message(role=Role.USER, content="hi")],
            prompt={"name": "nonexistent", "version": "v1", "variables": {}},
        )

        with pytest.raises(GatewayError, match="model_not_found"):
            await call_with_fallback(req)

        with pytest.raises(GatewayError, match="model_not_found"):
            async for _ in stream_with_fallback(req):
                pass  # 不应产出任何事件，直接抛错

    @pytest.mark.asyncio
    async def test_stream_prompt_rendered_once(self):
        """流式路径 Prompt 模板只渲染一次（app pre-flight 结果透传复用）。

        此前 app 层 preflight_request 渲染一次、stream_with_fallback 内
        _apply_prompt 再渲染一次，共 2 次；重复渲染无副作用但纯属浪费。
        """
        from unittest.mock import AsyncMock, patch

        import config
        import gateway
        from app import app as fastapi_app
        from fastapi.testclient import TestClient

        render_count = 0
        original = config.render_prompt
        captured = {}

        def counting_render(*args, **kwargs):
            nonlocal render_count
            render_count += 1
            return original(*args, **kwargs)

        async def fake_stream(messages, **kwargs):
            captured["messages"] = messages  # 探针：provider 真实收到的入参
            if False:  # pragma: no cover - 仅需空异步生成器
                yield

        gateway.render_prompt = counting_render
        try:
            with patch(
                "provider.OpenAICompatibleProvider.stream",
                side_effect=fake_stream,
            ):
                client = TestClient(fastapi_app)
                resp = client.post("/v1/llm", json={
                    "model": "general-primary",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                    "prompt": {
                        "name": "knowledge_decision",
                        "version": "v1",
                        "variables": {"product_name": "智能客服"},
                    },
                })
                assert resp.status_code == 200
        finally:
            gateway.render_prompt = original

        assert render_count == 1
        # 内容级断言：渲染结果真实到达 provider（system 已注入模板变量），
        # 防止透传被改坏（如误传未渲染的 request.messages）时本测试仍绿
        provider_messages = captured["messages"]
        assert provider_messages[0].role == Role.SYSTEM
        assert "智能客服" in provider_messages[0].content

    @pytest.mark.asyncio
    async def test_stream_messages_param_not_a_safety_bypass(self):
        """直传 messages 不跳过白名单防御（messages 仅省渲染，非安全开关）。

        stream_with_fallback(req, messages=...) 会跳过兜底 preflight，
        若模型不在白名单，循环内防御必须报 GatewayError("model_not_found")，
        而非 MODEL_CONFIGS 裸下标的 KeyError 穿透（实测修复前行为）。
        变异自检：删循环内防御 → 本测试红（KeyError 非 GatewayError）。
        """
        from gateway import stream_with_fallback

        req = LLMRequest(
            model="nonexistent-model",
            messages=[Message(role=Role.USER, content="hi")],
        )
        with pytest.raises(GatewayError, match="model_not_found"):
            async for _ in stream_with_fallback(req, messages=list(req.messages)):
                pass  # 不应产出任何事件，直接抛错


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
