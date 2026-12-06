"""
方言单元测试

覆盖：
- NormalizedUsage 各来源形态：chat 方言（DeepSeek prompt_cache_hit_tokens）/
  OpenAI（details 子对象）/ 缺 total / None；responses 方言：input/output + details / None
- chat 方言图片块转换：file_id 直引通道 / base64 兜底 / 多模态消息不被拍平
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.protocol import Context, EventType, ModelConfig
from dialects.base import NormalizedUsage, message_to_dict
from dialects.openai_chat import OpenAIChatDialect
from dialects.responses import ResponsesDialect


# ==================== chat 方言 ====================


def test_chat_convert_deepseek_form():
    usage = SimpleNamespace(
        prompt_tokens=100, completion_tokens=50, total_tokens=150,
        prompt_cache_hit_tokens=30,
    )
    n = OpenAIChatDialect._convert_usage(usage)
    assert n == NormalizedUsage(
        prompt_tokens=100, completion_tokens=50, total_tokens=150, cached_tokens=30,
    )


def test_chat_convert_openai_form():
    usage = SimpleNamespace(
        prompt_tokens=100, completion_tokens=50, total_tokens=150,
        prompt_tokens_details=SimpleNamespace(cached_tokens=25),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=17),
    )
    n = OpenAIChatDialect._convert_usage(usage)
    assert n == NormalizedUsage(
        prompt_tokens=100, completion_tokens=50, total_tokens=150,
        cached_tokens=25, reasoning_tokens=17,
    )


def test_chat_convert_total_missing_falls_back_to_sum():
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    n = OpenAIChatDialect._convert_usage(usage)
    assert n.total_tokens == 15


def test_chat_convert_anthropic_cache_write_reserved():
    """cache_creation_input_tokens -> cache_write_tokens（为 Anthropic 方言预留）"""
    usage = SimpleNamespace(
        prompt_tokens=100, completion_tokens=50, total_tokens=150,
        cache_creation_input_tokens=40,
    )
    n = OpenAIChatDialect._convert_usage(usage)
    assert n.cache_write_tokens == 40


def test_chat_convert_none():
    assert OpenAIChatDialect._convert_usage(None) is None


# ==================== chat 方言图片块转换 ====================


async def _resolver_fail(*args, **kwargs):
    raise AssertionError("resolver 不应被调用")


async def _resolver_data_url(block):
    return "data:image/jpeg;base64,QUJD"


async def test_chat_image_block_file_id_channel():
    """带 file_id 的内部块 + 通道开 -> {"type":"file"} 直引，不读本地副本"""
    block = {"type": "image", "local_id": "img_1", "file_id": "file-api-abc"}
    out = await OpenAIChatDialect._image_to_chat_block(
        block, _resolver_fail, file_id_channel=True,
        file_resolver=AsyncMock(return_value="file-api-abc"),
    )
    assert out == {"type": "file", "file_id": "file-api-abc"}


async def test_chat_image_block_channel_off_falls_back_to_base64():
    """通道关闭（非 deepseek / 开关关）-> base64 data URL 兜底"""
    block = {"type": "image", "local_id": "img_1", "file_id": "file-api-abc"}
    out = await OpenAIChatDialect._image_to_chat_block(
        block, _resolver_data_url, file_id_channel=False,
    )
    assert out == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}


async def test_chat_image_block_without_file_id_falls_back_to_base64():
    """通道开但块内无 file_id -> base64 兜底"""
    block = {"type": "image", "local_id": "img_1"}
    out = await OpenAIChatDialect._image_to_chat_block(
        block, _resolver_data_url, file_id_channel=True,
    )
    assert out == {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}


async def test_chat_prepare_messages_keeps_file_block_multimodal():
    """file 块消息应保持多模态数组形态，不被拍平成字符串"""
    dialect = OpenAIChatDialect()
    cfg = ModelConfig(
        name="m", base_url="https://example.com", api_key="k",
        vision=True, provider="deepseek", chat_file_id_channel=True,
    )
    context = SimpleNamespace(
        image_resolver=None,
        image_file_resolver=AsyncMock(return_value="file-api-abc"),
    )
    messages = [{
        "role": "user",
        "content": [
            {"type": "text", "text": "看这张"},
            {"type": "image", "local_id": "img_1", "file_id": "file-api-abc"},
        ],
    }]
    out = await dialect._prepare_messages(cfg, messages, context)
    assert out[0]["content"] == [
        {"type": "text", "text": "看这张"},
        {"type": "file", "file_id": "file-api-abc"},
    ]


async def test_chat_prepare_messages_skips_roleless_items():
    """history 中的 web_search_call 等无 role item（Responses 专属）应被跳过，不产生非法消息"""
    dialect = OpenAIChatDialect()
    cfg = ModelConfig(name="m", base_url="https://example.com", api_key="k", vision=False)
    context = SimpleNamespace(image_resolver=None)
    messages = [
        {"role": "user", "content": "搜下天气"},
        {"type": "web_search_call", "id": "ws_1", "status": "completed",
         "action": {"type": "search", "queries": ["天气"]}},
        {"role": "assistant", "content": "今天晴"},
        {"role": "user", "content": "好的"},
    ]
    out = await dialect._prepare_messages(cfg, messages, context)
    assert out == [
        {"role": "user", "content": "搜下天气"},
        {"role": "assistant", "content": "今天晴"},
        {"role": "user", "content": "好的"},
    ]


# ==================== responses 方言 ====================


def test_responses_convert_full():
    usage = SimpleNamespace(
        input_tokens=10, output_tokens=5, total_tokens=15,
        input_tokens_details=SimpleNamespace(cached_tokens=4),
        output_tokens_details=SimpleNamespace(reasoning_tokens=2),
    )
    n = ResponsesDialect._convert_usage(usage)
    assert n == NormalizedUsage(
        prompt_tokens=10, completion_tokens=5, total_tokens=15,
        cached_tokens=4, reasoning_tokens=2,
    )


def test_responses_convert_total_missing_falls_back_to_sum():
    usage = SimpleNamespace(input_tokens=10, output_tokens=5)
    n = ResponsesDialect._convert_usage(usage)
    assert n.total_tokens == 15


def test_responses_convert_none():
    assert ResponsesDialect._convert_usage(None) is None


# ==================== 辅助 fakes ====================


class _AsyncChunks:
    def __init__(self, items):
        self._iter = iter(items)

    def __aiter__(self):
        return self

    async def close(self):
        pass

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


def _ctx(user_id=None):
    return Context(current_message="hi", history_messages=[], system_prompt="sys", platform="test", user_id=user_id)


# ==================== chat 方言：新标准与开源模型思考兼容 ====================


async def test_chat_openai_request_params_modern_standard():
    """OpenAI Chat：prompt_cache_key + safety_identifier、跳过冲突 temperature、service_tier 映射"""
    dialect = OpenAIChatDialect()
    create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content="ok", tool_calls=None))],
        usage=None,
        model="gpt-5",
    ))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    long_uid = "u" * 80
    cfg = ModelConfig(
        name="gpt-5", base_url="https://api.openai.com/v1",
        provider="openai_compatible", provider_type="openai",
        stream=False, reasoning_effort="medium", temperature=0.7, service_tier="standard",
    )
    await dialect.call(client, cfg, [{"role": "user", "content": "hi"}], None, _ctx(user_id=long_uid), AsyncMock())
    params = create.call_args.kwargs
    assert params["reasoning_effort"] == "medium"
    assert "temperature" not in params
    assert params["service_tier"] == "default"
    assert params["prompt_cache_key"] == long_uid
    assert len(params["safety_identifier"]) == 64 and params["safety_identifier"] != long_uid
    assert "user" not in params

    # reasoning_effort="none" 时允许 temperature
    cfg_off = ModelConfig(
        name="gpt-5", base_url="https://api.openai.com/v1",
        provider="openai", stream=False, reasoning_effort="none", temperature=0.4, service_tier="flex",
    )
    await dialect.call(client, cfg_off, [{"role": "user", "content": "hi"}], None, _ctx(user_id="short"), AsyncMock())
    params_off = create.call_args.kwargs
    assert params_off["reasoning_effort"] == "none"
    assert params_off["temperature"] == 0.4
    assert params_off["service_tier"] == "flex"
    assert params_off["safety_identifier"] == "short"


async def test_chat_deepseek_reasoning_none_disables_thinking_in_extra_body():
    """DeepSeek V4 Chat：reasoning_effort='none' 时在 extra_body 合并 thinking.disabled 与 user_id"""
    dialect = OpenAIChatDialect()
    create = AsyncMock(return_value=SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(role="assistant", content="ok", tool_calls=None))],
        usage=None,
    ))
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    cfg = ModelConfig(
        name="deepseek-flash", base_url="https://api.deepseek.com",
        provider="deepseek", stream=False, reasoning_effort="none",
    )
    await dialect.call(client, cfg, [{"role": "user", "content": "hi"}], None, _ctx(user_id="u1"), AsyncMock())
    params = create.call_args.kwargs
    assert params["reasoning_effort"] == "none"
    assert params["extra_body"] == {"thinking": {"type": "disabled"}, "user_id": "u1"}


async def test_chat_stream_reads_reasoning_field_and_avoids_duplicate_with_reasoning_content():
    """OpenRouter / 新版 vLLM 返回 delta.reasoning，且与 reasoning_content 共存时不重复拼接"""
    dialect = OpenAIChatDialect()
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content=None, tool_calls=None, reasoning="一步一步想"))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content=None, tool_calls=None, reasoning_content="继续", reasoning="继续"))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content="答案", tool_calls=None))], usage=None),
    ])
    result = await dialect._process_stream(stream, _ctx(), emit)
    assert getattr(result.message, "reasoning_content") == "一步一步想继续"
    assert result.message.content == "答案"
    thinking_chunks = [e.data["content"] for e in events if e.type == EventType.THINKING_DELTA]
    assert thinking_chunks == ["一步一步想", "继续"]


async def test_chat_stream_reads_and_merges_reasoning_details():
    """OpenRouter reasoning_details 流式增量合并并经 message_to_dict 保留"""
    dialect = OpenAIChatDialect()
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content=None, tool_calls=None,
            reasoning_details=[{"index": 0, "type": "reasoning.text", "text": "先看"}],
        ))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content=None, tool_calls=None,
            reasoning_details=[{"index": 0, "type": "reasoning.text", "text": "条件", "signature": "sig-1"}],
        ))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(
            content="结论", tool_calls=None))], usage=None),
    ])
    result = await dialect._process_stream(stream, _ctx(), emit)
    saved = message_to_dict(result.message)
    assert saved["reasoning_content"] == "先看条件"
    assert saved["reasoning_details"] == [{"index": 0, "type": "reasoning.text", "text": "先看条件", "signature": "sig-1"}]
    assert [e.data["content"] for e in events if e.type == EventType.THINKING_DELTA] == ["先看", "条件"]


async def test_chat_non_stream_reads_reasoning_and_think_tags_and_refusal():
    """非流式兼容 reasoning 字段、前导 <think>...</think> 以及 refusal 兜底"""
    dialect = OpenAIChatDialect()

    # 1. reasoning 字段（无 reasoning_content）
    m1 = dialect._normalize_message(SimpleNamespace(role="assistant", content="答", tool_calls=None, reasoning="思"))
    assert getattr(m1, "reasoning_content") == "思"

    # 2. 前导 <think>...</think>
    m2 = dialect._normalize_message(SimpleNamespace(
        role="assistant", content="  <think>先推导</think>\n\n最终答复", tool_calls=None,
    ))
    assert getattr(m2, "reasoning_content") == "先推导"
    assert m2.content == "最终答复"

    # 3. refusal 兜底
    m3 = dialect._normalize_message(SimpleNamespace(
        role="assistant", content=None, refusal="无法协助该请求", tool_calls=None,
    ))
    assert m3.content == "无法协助该请求"


async def test_chat_stream_splits_leading_think_tags_across_chunks():
    """流式拆解跨 chunk 的前导 <think>...</think>，但不误伤正文中间的 <think>"""
    dialect = OpenAIChatDialect()
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" <th", tool_calls=None))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ink>思考1", tool_calls=None))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="思考2</th", tool_calls=None))], usage=None),
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="ink>\n\n正文含 <think> 标签", tool_calls=None))], usage=None),
    ])
    result = await dialect._process_stream(stream, _ctx(), emit)
    assert getattr(result.message, "reasoning_content") == "思考1思考2"
    assert result.message.content == "正文含 <think> 标签"
    assert "".join(e.data["content"] for e in events if e.type == EventType.THINKING_DELTA) == "思考1思考2"
    assert "".join(e.data["content"] for e in events if e.type == EventType.TEXT_DELTA) == "正文含 <think> 标签"


async def test_chat_stream_does_not_hijack_mid_text_think_tag():
    """正文非开头的 <think> 不应被拆分"""
    dialect = OpenAIChatDialect()
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="说明：<think>示例</think>", tool_calls=None))], usage=None),
    ])
    result = await dialect._process_stream(stream, _ctx(), emit)
    assert getattr(result.message, "reasoning_content", None) is None
    assert result.message.content == "说明：<think>示例</think>"
    assert [e for e in events if e.type == EventType.THINKING_DELTA] == []


async def test_chat_prepare_messages_reasoning_replay_by_provider():
    """多轮工具调用思考回传：兼容网关与 OpenRouter 保留，OpenAI 官方过滤"""
    dialect = OpenAIChatDialect()
    history = [
        {"role": "user", "content": "q"},
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "先查工具",
            "reasoning_details": [{"type": "reasoning.text", "text": "先查工具"}],
            "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "echo", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "assistant", "content": "done", "reasoning_content": "收尾思考"},
    ]

    # 通用兼容网关：仅 tool_calls 轮次保留 reasoning_content
    compat_cfg = ModelConfig(name="qwen3", base_url="https://vllm.test", provider="openai_compatible")
    compat_msgs = await dialect._prepare_messages(compat_cfg, history, _ctx())
    assert compat_msgs[1]["reasoning_content"] == "先查工具"
    assert "reasoning_details" not in compat_msgs[1]
    assert "reasoning_content" not in compat_msgs[3]

    # OpenRouter：tool_calls 轮次优先回传 reasoning_details
    or_cfg = ModelConfig(name="deepseek/r1", base_url="https://openrouter.ai/api/v1",
                         provider="openai_compatible", provider_type="openrouter")
    or_msgs = await dialect._prepare_messages(or_cfg, history, _ctx())
    assert or_msgs[1]["reasoning_details"] == [{"type": "reasoning.text", "text": "先查工具"}]
    assert "reasoning_content" not in or_msgs[1]

    # OpenAI 官方：绝不发送任何私有思考字段
    oa_cfg = ModelConfig(name="gpt-5", base_url="https://api.openai.com/v1",
                         provider="openai_compatible", provider_type="openai")
    oa_msgs = await dialect._prepare_messages(oa_cfg, history, _ctx())
    assert "reasoning_content" not in oa_msgs[1]
    assert "reasoning_details" not in oa_msgs[1]
    assert "reasoning" not in oa_msgs[1]


# ==================== responses 方言：新标准与跨厂商兼容 ====================


async def test_responses_openai_gpt62_developer_prefix_summary_cache_key_and_json_schema():
    """OpenAI Responses：system -> input 首条 developer、summary='auto'、跳过 temperature、json_schema 扁平化"""
    dialect = ResponsesDialect()
    create = AsyncMock(return_value=SimpleNamespace(
        status="completed",
        output=[
            SimpleNamespace(type="reasoning", id="r1", content=[], summary=[
                SimpleNamespace(type="summary_text", text="摘要思考"),
            ]),
            SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text='{"ok":true}')]),
        ],
        usage=None,
        model="gpt-6.2",
    ))
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    cfg = ModelConfig(
        name="gpt-6.2", base_url="https://api.openai.com/v1",
        provider="openai_compatible", provider_type="openai", api_style="responses",
        stream=False, reasoning_effort="high", temperature=0.5, service_tier="standard",
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "reply",
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                "strict": True,
            },
        },
    )
    result = await dialect.call(
        client, cfg,
        [{"role": "system", "content": "长期系统规则"}, {"role": "user", "content": "hi"}],
        None, _ctx(user_id="user-42"), AsyncMock(),
    )
    params = create.call_args.kwargs
    assert "instructions" not in params
    assert params["input"][0] == {"role": "developer", "content": "长期系统规则"}
    assert params["input"][1] == {"role": "user", "content": "hi"}
    assert params["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "temperature" not in params
    assert params["service_tier"] == "default"
    assert params["prompt_cache_key"] == "user-42"
    assert params["safety_identifier"] == "user-42"
    assert "user" not in params
    assert params["text"] == {
        "format": {
            "type": "json_schema",
            "name": "reply",
            "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            "strict": True,
        }
    }
    assert getattr(result.message, "reasoning_content") == "摘要思考"


async def test_responses_deepseek_never_sends_summary_and_sanitizes_openai_replay():
    """DeepSeek Responses：绝不传 reasoning.summary；回传跨厂商 reasoning 时清洗 summary 与 encrypted_content"""
    dialect = ResponsesDialect()
    create = AsyncMock(return_value=SimpleNamespace(
        status="completed",
        output=[SimpleNamespace(type="message", content=[SimpleNamespace(type="output_text", text="ok")])],
        usage=None,
    ))
    client = SimpleNamespace(responses=SimpleNamespace(create=create))
    cfg = ModelConfig(
        name="deepseek-v4-pro", base_url="https://api.deepseek.com",
        provider="deepseek", api_style="responses", stream=False, reasoning_effort="high",
    )
    history = [
        {"role": "system", "content": "sys"},
        {"role": "developer", "content": "dev-note"},
        {"role": "user", "content": "hi"},
        {
            "role": "assistant",
            "content": "ans",
            "responses_output": [
                {"type": "reasoning", "id": "r-oa", "encrypted_content": "cipher", "summary": [{"type": "summary_text", "text": "s"}]},
                {"type": "reasoning", "id": "r-ds", "content": [{"type": "reasoning_text", "text": "ds thought"}], "summary": []},
                {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ans"}]},
            ],
        },
        {"role": "user", "content": "next"},
    ]
    await dialect.call(client, cfg, history, None, _ctx(user_id="u1"), AsyncMock())
    params = create.call_args.kwargs
    assert params["instructions"] == "sys"
    assert params["reasoning"] == {"effort": "high"}
    assert "summary" not in params["reasoning"]
    assert params["user"] == "u1"
    # developer 角色不被丢弃
    assert params["input"][0] == {"role": "developer", "content": "dev-note"}
    # 纯加密 OpenAI reasoning 被省略；带明文 content 的 reasoning 剔除 summary 字段
    replayed_reasoning = [item for item in params["input"] if item.get("type") == "reasoning"]
    assert replayed_reasoning == [{"type": "reasoning", "id": "r-ds", "content": [{"type": "reasoning_text", "text": "ds thought"}]}]
    # 原始历史对象不被原地修改
    assert "encrypted_content" in history[3]["responses_output"][0]


async def test_responses_stream_dedupes_raw_and_summary_and_fallbacks_on_item_done():
    """Responses 流式：同 item 去重 raw/summary delta；无 delta 时从 output_item.done 兜底提取思考"""
    dialect = ResponsesDialect()
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(type="response.reasoning_text.delta", item_id="r1", delta="原始思维"),
        SimpleNamespace(type="response.reasoning_summary_text.delta", item_id="r1", delta="重复摘要"),
        SimpleNamespace(type="response.output_item.done", item=SimpleNamespace(
            type="reasoning", id="r1",
            content=[SimpleNamespace(type="reasoning_text", text="原始思维")],
            summary=[SimpleNamespace(type="summary_text", text="重复摘要")],
        )),
        # r2 跳过 delta，仅在 output_item.done 出现
        SimpleNamespace(type="response.output_item.done", item=SimpleNamespace(
            type="reasoning", id="r2",
            content=[],
            summary=[SimpleNamespace(type="summary_text", text="兜底摘要")],
        )),
        SimpleNamespace(type="response.output_text.delta", delta="完成"),
        SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None, output=None)),
    ])
    result = await dialect._process_responses_stream(stream, _ctx(), emit)
    assert getattr(result.message, "reasoning_content") == "原始思维兜底摘要"
    assert [e.data["content"] for e in events if e.type == EventType.THINKING_DELTA] == ["原始思维", "兜底摘要"]


async def test_responses_stream_top_level_error_event_raises():
    """Responses 流式顶层 SSE error 事件应抛出明确异常"""
    dialect = ResponsesDialect()
    stream = _AsyncChunks([
        SimpleNamespace(type="error", message="rate limit exceeded"),
    ])
    with pytest.raises(RuntimeError, match="rate limit exceeded"):
        await dialect._process_responses_stream(stream, _ctx(), AsyncMock())


async def test_responses_refusal_fallback_stream_and_non_stream():
    """Responses refusal 在无 output_text 时兜底为正文"""
    dialect = ResponsesDialect()
    # 非流式
    resp = SimpleNamespace(
        output=[SimpleNamespace(type="message", content=[SimpleNamespace(type="refusal", refusal="安全拒绝")])],
        usage=None,
    )
    msg, _, _ = dialect._parse_response_output(resp)
    assert msg.content == "安全拒绝"

    # 流式
    events = []

    async def emit(ev):
        events.append(ev)

    stream = _AsyncChunks([
        SimpleNamespace(type="response.refusal.delta", delta="拒绝"),
        SimpleNamespace(type="response.refusal.delta", delta="理由"),
        SimpleNamespace(type="response.completed", response=SimpleNamespace(usage=None, output=None)),
    ])
    result = await dialect._process_responses_stream(stream, _ctx(), emit)
    assert result.message.content == "拒绝理由"
    assert [e.data["content"] for e in events if e.type == EventType.TEXT_DELTA] == ["拒绝理由"]


def test_config_manager_chat_role_does_not_force_reasoning_effort(monkeypatch):
    """未显式配置 reasoning_effort 的 chat 角色不注入默认值，避免非推理模型 400"""
    from config.manager import ConfigManager

    monkeypatch.setenv("SYNTHETIC_API_KEY", "sk-synthetic")
    raw = {
        "config_version": 2,
        "providers": {
            "p1": {"type": "openai_compatible", "base_url": "https://example.test/v1", "api_key_env": "SYNTHETIC_API_KEY"},
        },
        "models": {
            "m_chat": {"provider": "p1", "name": "gpt-4o-mini", "api_style": "chat"},
            "m_resp": {"provider": "p1", "name": "gpt-5", "api_style": "responses"},
        },
        "roles": {
            "compress": {"model": "m_chat", "overrides": {"temperature": 0.3}},
            "chat": {"model": "m_resp"},
        },
    }
    manager = ConfigManager.__new__(ConfigManager)
    manager._raw_config = raw
    manager._config_cache = None
    assert manager.get_model("compress").reasoning_effort == ""
    assert manager.get_model("chat").reasoning_effort == "high"
