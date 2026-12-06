"""
OpenAI Chat Completions 方言

覆盖范围：DeepSeek / OpenAI 官方 / OpenRouter / 各 OpenAI 兼容网关。

provider quirks（同一方言内的供应商差异）：
- deepseek: user_id 经 extra_body 传递（模块级 KV cache 隔离）；
  reasoning_effort="none" 时额外传 extra_body={"thinking": {"type": "disabled"}}
- openai: user_id 映射为标准 prompt_cache_key + safety_identifier；
  开启思考时跳过 temperature 避免 400；支持 service_tier
- openrouter / 其他兼容网关: 兼容读取 reasoning_content / reasoning /
  reasoning_details 与正文前导 <think>...</think>，并在非 OpenAI 工具调用
  多轮循环中保留思考上下文

图片输入（cfg.vision 门控）：Chat Completions 无 file_id 图片通道，
vision=True 时图片块经 context.image_resolver 转 base64 data URL
（各家通用最小公分母）；vision=False 扁平化为文本并替换 "[图片]" 占位。
"""

import json
import logging
from typing import Callable

from agent.protocol import Context, Event, EventType, ModelConfig
from config.providers import compatibility
from dialects.base import (
    AdapterResult,
    CanonicalFunction,
    CanonicalMessage,
    CanonicalToolCall,
    DialectAdapter,
    NormalizedUsage,
    is_deepseek_provider,
    is_openai_provider,
    is_openrouter_provider,
    openai_safety_identifier,
    openai_service_tier,
    reasoning_active,
)

logger = logging.getLogger(__name__)

_THINK_OPEN = "<think>"
_THINK_CLOSE = "</think>"


def _read_field(obj, name: str) -> tuple[bool, object]:
    """从 dict、SDK 对象或 Pydantic model_extra 中安全读取字段。"""
    if isinstance(obj, dict):
        if name in obj:
            return True, obj[name]
        return False, None
    sentinel = object()
    val = getattr(obj, name, sentinel)
    if val is not sentinel:
        return True, val
    extra = getattr(obj, "model_extra", None)
    if isinstance(extra, dict) and name in extra:
        return True, extra[name]
    return False, None


def _serialize_item(item):
    if hasattr(item, "model_dump"):
        return item.model_dump(mode="json", exclude_none=True)
    if isinstance(item, dict):
        return item
    if hasattr(item, "__dict__"):
        return json.loads(json.dumps(vars(item), default=vars))
    return item


def _extract_reasoning_details_text(details: list) -> str:
    parts: list[str] = []
    for item in details:
        if isinstance(item, dict):
            text = item.get("text") or item.get("summary") or ""
        else:
            text = getattr(item, "text", None) or getattr(item, "summary", None) or ""
        if isinstance(text, str) and text:
            parts.append(text)
    return "".join(parts)


def _extract_reasoning(obj) -> tuple[bool, str, list | None]:
    """
    从 Chat Completions 的 delta 或 message 提取结构化思考内容。

    兼容各开源模型与网关字段：
    - reasoning_content: DeepSeek / DashScope / SiliconFlow / 旧版 vLLM
    - reasoning: OpenRouter / 新版 vLLM / OpenAI 兼容网关（str 或 dict）
    - reasoning_details: OpenRouter 结构化推理明细（list）

    若服务端同时回传 reasoning_content 与 reasoning，仅取优先字段，避免重复拼接。
    """
    saw = False
    text = ""
    details: list | None = None

    has_rc, rc = _read_field(obj, "reasoning_content")
    if has_rc and rc is not None:
        saw = True
        if isinstance(rc, str):
            text = rc

    has_r, r = _read_field(obj, "reasoning")
    if has_r and r is not None:
        saw = True
        if not text:
            if isinstance(r, str):
                text = r
            elif isinstance(r, dict):
                val = r.get("text") or r.get("content") or ""
                if isinstance(val, str):
                    text = val

    has_rd, rd = _read_field(obj, "reasoning_details")
    if has_rd and isinstance(rd, list):
        saw = True
        details = [_serialize_item(item) for item in rd]
        if not text:
            text = _extract_reasoning_details_text(details)

    return saw, text, details


def _partial_suffix_len(text: str, tag: str) -> int:
    max_len = min(len(text), len(tag) - 1)
    for length in range(max_len, 0, -1):
        if tag.startswith(text[-length:]):
            return length
    return 0


class _ThinkTagSplitter:
    """
    流式/非流式前导 <think>...</think> 拆分器。

    仅在正文开头（允许前导空白）出现 <think> 时触发，避免误伤正文中间讨论标签的文本。
    """

    def __init__(self) -> None:
        self._state = "start"
        self._buf = ""

    def feed(self, chunk: str) -> tuple[str, str]:
        if not chunk:
            return "", ""
        if self._state == "passthrough":
            return "", chunk

        thinking_parts: list[str] = []
        text_parts: list[str] = []
        self._buf += chunk

        while self._buf:
            if self._state == "start":
                stripped = self._buf.lstrip()
                if not stripped:
                    break
                if stripped.startswith(_THINK_OPEN):
                    self._buf = stripped[len(_THINK_OPEN):]
                    self._state = "in_think"
                    continue
                if _THINK_OPEN.startswith(stripped):
                    break
                text_parts.append(self._buf)
                self._buf = ""
                self._state = "passthrough"
                break

            if self._state == "in_think":
                end_idx = self._buf.find(_THINK_CLOSE)
                if end_idx != -1:
                    if end_idx > 0:
                        thinking_parts.append(self._buf[:end_idx])
                    self._buf = self._buf[end_idx + len(_THINK_CLOSE):]
                    self._state = "after_think"
                    continue
                keep = _partial_suffix_len(self._buf, _THINK_CLOSE)
                emit_len = len(self._buf) - keep
                if emit_len > 0:
                    thinking_parts.append(self._buf[:emit_len])
                    self._buf = self._buf[emit_len:]
                break

            if self._state == "after_think":
                trimmed = self._buf.lstrip("\r\n")
                if not trimmed:
                    self._buf = ""
                    break
                text_parts.append(trimmed)
                self._buf = ""
                self._state = "passthrough"
                break

        return "".join(thinking_parts), "".join(text_parts)

    def finish(self) -> tuple[str, str]:
        if not self._buf:
            return "", ""
        leftover = self._buf
        self._buf = ""
        if self._state == "in_think":
            self._state = "passthrough"
            return leftover, ""
        if self._state == "after_think":
            self._state = "passthrough"
            return "", leftover.lstrip("\r\n")
        self._state = "passthrough"
        return "", leftover


def _canonical_tool_calls(raw_calls) -> list[CanonicalToolCall] | None:
    if not raw_calls:
        return None
    out: list[CanonicalToolCall] = []
    for tc in raw_calls:
        fn = getattr(tc, "function", None)
        out.append(CanonicalToolCall(
            id=getattr(tc, "id", "") or "",
            type=getattr(tc, "type", "function") or "function",
            function=CanonicalFunction(
                name=getattr(fn, "name", "") or "",
                arguments=getattr(fn, "arguments", "") or "",
            ),
        ))
    return out


class OpenAIChatDialect(DialectAdapter):
    """Chat Completions 方言适配器"""

    name = "chat"

    async def call(
        self,
        client,
        cfg: ModelConfig,
        full_messages: list[dict],
        tools,
        context: Context,
        emit: Callable,
    ) -> AdapterResult:
        create_params = {
            "model": cfg.name,
            "messages": await self._prepare_messages(cfg, full_messages, context),
            "stream": cfg.stream,
        }
        extra_body: dict = {}
        if tools:
            create_params["tools"] = tools

        effort = (cfg.reasoning_effort or "").strip().lower()
        if effort:
            create_params["reasoning_effort"] = effort
            if is_deepseek_provider(cfg) and effort == "none":
                extra_body["thinking"] = {"type": "disabled"}

        if cfg.temperature is not None:
            if is_openai_provider(cfg) and reasoning_active(effort):
                logger.debug("[chat 分支] OpenAI 推理模式启用，跳过 temperature 避免 400")
            else:
                create_params["temperature"] = cfg.temperature
        if cfg.response_format is not None:
            create_params["response_format"] = cfg.response_format
        if cfg.service_tier and is_openai_provider(cfg):
            tier = openai_service_tier(cfg.service_tier)
            if tier:
                create_params["service_tier"] = tier
        if cfg.stream:
            create_params["stream_options"] = {"include_usage": True}

        # Context 中的 user_id 优先级高于 ModelConfig 中的默认值
        effective_user_id = (getattr(context, "user_id", None) or cfg.user_id)
        if effective_user_id:
            if compatibility(cfg.provider).user_id_in_extra_body:
                # DeepSeek 要求经 extra_body 传 user_id，实现模块级 KV cache 隔离
                extra_body["user_id"] = effective_user_id
            elif is_openai_provider(cfg):
                # OpenAI 已将 user 拆分为 prompt_cache_key（缓存路由）+ safety_identifier（风控）
                create_params["prompt_cache_key"] = effective_user_id
                create_params["safety_identifier"] = openai_safety_identifier(effective_user_id)
            else:
                create_params["user"] = effective_user_id

        if extra_body:
            create_params["extra_body"] = extra_body

        if cfg.stream:
            stream = await client.chat.completions.create(**create_params)
            try:
                return await self._process_stream(stream, context, emit)
            finally:
                await stream.close()

        response = await client.chat.completions.create(**create_params)
        return AdapterResult(
            message=self._normalize_message(response.choices[0].message),
            usage=self._convert_usage(response.usage),
            response_model=getattr(response, 'model', ''),
        )

    @staticmethod
    def _normalize_message(raw_msg):
        """归一化非流式 assistant 消息：兼容 reasoning / reasoning_details / <think> 与 refusal。"""
        saw_reasoning, reasoning_text, reasoning_details = _extract_reasoning(raw_msg)
        content = getattr(raw_msg, "content", None)
        refusal = getattr(raw_msg, "refusal", None)

        if not saw_reasoning and isinstance(content, str) and content.lstrip().startswith(_THINK_OPEN):
            splitter = _ThinkTagSplitter()
            t1, c1 = splitter.feed(content)
            t2, c2 = splitter.finish()
            think_text = t1 + t2
            clean_content = c1 + c2
            if think_text:
                msg = CanonicalMessage(
                    role=getattr(raw_msg, "role", "assistant") or "assistant",
                    content=clean_content or None,
                    tool_calls=_canonical_tool_calls(getattr(raw_msg, "tool_calls", None)),
                )
                object.__setattr__(msg, "reasoning_content", think_text)
                return msg

        if not content and isinstance(refusal, str) and refusal:
            msg = CanonicalMessage(
                role=getattr(raw_msg, "role", "assistant") or "assistant",
                content=refusal,
                tool_calls=_canonical_tool_calls(getattr(raw_msg, "tool_calls", None)),
            )
            if saw_reasoning:
                object.__setattr__(msg, "reasoning_content", reasoning_text)
            if reasoning_details is not None:
                object.__setattr__(msg, "reasoning_details", reasoning_details)
            return msg

        if saw_reasoning and getattr(raw_msg, "reasoning_content", None) is None:
            object.__setattr__(raw_msg, "reasoning_content", reasoning_text)
        if reasoning_details is not None and getattr(raw_msg, "reasoning_details", None) is None:
            object.__setattr__(raw_msg, "reasoning_details", reasoning_details)
        return raw_msg

    async def _prepare_messages(
        self, cfg: ModelConfig, full_messages: list[dict], context: Context,
    ) -> list[dict]:
        """
        Chat Completions 消息准备（cfg.vision 能力驱动）

        vision=False：content 数组扁平化为字符串，图片块替换 "[图片]" 占位，
        避免 API 400（原 _sanitize_for_chat 行为，纯文本模型兜底）。
        vision=True：产出多模态 content 数组，图片块转 base64 data URL
        （Chat Completions 各家通用形态；file_id 通道仅 Responses API 有，
        此处一律走 base64）。外部 URL 的 image_url 块直接透传。
        """
        resolver = getattr(context, "image_resolver", None)
        out = []
        tool_images = []
        for msg in full_messages:
            # Standard Chat tool messages accept text only. Attach tool images
            # as a following user message after all parallel tool replies.
            # DeepSeek's native file tool results retain their existing shape.
            if msg.get("role") and msg["role"] != "tool" and tool_images:
                out.append({"role": "user", "content": tool_images})
                tool_images = []
            # 厂商元数据/纯思考记录仍保留在 canonical history；chat 请求不能发送空 assistant。
            # 只在请求副本中省略，不改原历史，也不把思考内容冒充正文。
            if (msg.get("role") == "assistant" and not msg.get("tool_calls")
                    and msg.get("content") in (None, "", [])):
                continue
            allowed = {'role', 'content', 'tool_calls', 'tool_call_id', 'name'}
            has_tool_calls = msg.get("role") == "assistant" and bool(msg.get("tool_calls"))
            if is_deepseek_provider(cfg):
                allowed.add('reasoning_content')
            elif is_openrouter_provider(cfg) and has_tool_calls:
                allowed.add('reasoning_details')
            elif not is_openai_provider(cfg) and has_tool_calls:
                # 开源模型网关（vLLM / SGLang / DashScope 等）在多轮工具调用时需回传思考字段
                allowed.add('reasoning_content')
            filtered = {k: v for k, v in msg.items() if k in allowed}
            if (is_openrouter_provider(cfg) and has_tool_calls
                    and 'reasoning_details' not in filtered
                    and msg.get('reasoning_content')):
                filtered['reasoning'] = msg['reasoning_content']
            msg = filtered
            # 服务端工具 item（web_search_call 等）无 role 字段，仅 Responses input 可识别，
            # chat 协议下无对应物，跳过（assistant 最终回答文本仍在历史中）
            if not msg.get("role"):
                continue
            content = msg.get("content")
            if not isinstance(content, list):
                out.append(msg)
                continue

            parts: list[dict] = []
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype in ("text", "input_text"):
                    parts.append({"type": "text", "text": block.get("text", "")})
                elif btype in ("audio", "video"):
                    label = "音频" if btype == "audio" else "视频"
                    parts.append({"type": "text", "text": f"[{label}：当前接口不支持此输入]"})
                elif btype in ("image", "input_image", "image_url"):
                    converted = None
                    if cfg.vision:
                        converted = await self._image_to_chat_block(
                            block,
                            resolver,
                            file_id_channel=compatibility(cfg.provider).chat_file_ids and cfg.chat_file_id_channel,
                            file_resolver=getattr(context, "image_file_resolver", None),
                        )
                    if converted is not None:
                        parts.append(converted)
                    else:
                        parts.append({"type": "text", "text": "[图片不可用]" if cfg.vision else "[图片]"})
                        if cfg.vision:
                            logger.warning("[chat 分支] 图片块无法解析为 base64，已替换占位文本")
                        else:
                            logger.warning("[chat 分支] 消息含图片块，已替换为占位文本")

            if cfg.vision and any(p.get("type") in ("image_url", "file") for p in parts):
                if msg["role"] == "tool" and compatibility(cfg.provider).compatibility != "deepseek":
                    label = f"[工具 {msg.get('tool_call_id', '')} 返回的图片]"
                    tool_images.append({"type": "text", "text": label})
                    tool_images.extend(p for p in parts if p.get("type") in ("image_url", "file"))
                    text = "\n".join(p["text"] for p in parts if p.get("type") == "text")
                    out.append({**msg, "content": f"{text}\n{label}".strip()})
                    continue
                # 多模态消息：合并相邻 text 块，保持消息紧凑
                merged: list[dict] = []
                for p in parts:
                    if (p.get("type") == "text" and merged
                            and merged[-1].get("type") == "text"):
                        merged[-1] = {"type": "text", "text": merged[-1]["text"] + p["text"]}
                    else:
                        merged.append(p)
                msg = {**msg, "content": merged}
            else:
                # 纯文本消息（含 vision=True 但图片全部解析失败的兜底）保持字符串形态
                text = "".join(p["text"] for p in parts if p.get("type") == "text") or "[图片]"
                msg = {**msg, "content": text}
            out.append(msg)
        if tool_images:
            out.append({"role": "user", "content": tool_images})
        return out

    @staticmethod
    async def _image_to_chat_block(block: dict, resolver, file_id_channel: bool = False,
                                   file_resolver=None) -> dict | None:
        """
        内部图片块 -> Chat Completions 图片块

        三级通道（与 Responses 方言的双通道设计对称）：
        1. file_id 直引（DeepSeek Files API 支持 chat completions 经
           {"type": "file", "file_id": ...} 引用，避免 base64 内联撑爆请求体）
        2. base64 data URL（resolver 读本地副本）
        3. 外链 image_url 透传

        Returns:
            图片块；无法解析（无 resolver / 读取失败）返回 None
        """
        # 仅使用解析器确认属于 DeepSeek Files API 的引用，绝不盲传 gs:// 等他厂 ID。
        if file_id_channel and file_resolver:
            file_id = await file_resolver(block, ("deepseek_files",))
            if file_id:
                return {"type": "file", "file_id": file_id}

        # image_url 块（外部 URL 或已是 data URL）直接透传
        if block.get("type") == "image_url" and isinstance(block.get("image_url"), dict):
            url = block["image_url"].get("url", "")
            if not url:
                return None
            img = {"type": "image_url", "image_url": {"url": url}}
            detail = block["image_url"].get("detail")
            if detail:
                img["image_url"]["detail"] = detail
            return img

        # image/input_image 块内嵌字符串 image_url 的形态
        if isinstance(block.get("image_url"), str) and block["image_url"]:
            return {"type": "image_url", "image_url": {"url": block["image_url"]}}

        # base64 兜底通道：经 resolver 读本地副本（无 file_id / 通道关闭 / 非 deepseek 时走）
        if resolver is None:
            return None
        try:
            data_url = await resolver(block)
        except Exception as e:
            logger.warning(f"[chat 分支] 图片 base64 解析失败: {e}")
            return None
        if not data_url:
            return None
        return {"type": "image_url", "image_url": {"url": data_url}}

    @staticmethod
    def _merge_reasoning_details(acc: list[dict], incoming: list[dict]) -> None:
        for item in incoming:
            if (
                isinstance(item, dict)
                and acc
                and isinstance(acc[-1], dict)
                and item.get("index") is not None
                and acc[-1].get("index") == item.get("index")
                and acc[-1].get("type") == item.get("type")
            ):
                prev = acc[-1]
                for key in ("text", "summary"):
                    if isinstance(item.get(key), str):
                        prev[key] = (prev.get(key) or "") + item[key]
                for key, val in item.items():
                    if key not in ("text", "summary") and val is not None:
                        prev[key] = val
            else:
                acc.append(dict(item) if isinstance(item, dict) else item)

    async def _process_stream(self, stream, context: Context, emit: Callable) -> AdapterResult:
        """
        处理流式响应

        实时派发增量事件（THINKING_DELTA、TEXT_DELTA），同时收集完整内容用于后续处理。
        兼容 reasoning_content / reasoning / reasoning_details、前导 <think>...</think>
        以及 refusal 增量。

        Returns:
            AdapterResult: (完整的 message 对象, usage 对象)
        """
        full_content = ""
        full_reasoning = ""
        full_refusal = ""
        saw_structured_reasoning = False
        reasoning_details: list[dict] = []
        think_splitter = _ThinkTagSplitter()
        response_model = ''
        tool_calls_chunks: dict[int, dict] = {}
        usage = None

        async for chunk in stream:
            response_model = getattr(chunk, 'model', None) or response_model
            if not chunk.choices:
                # 最后一个 chunk 可能没有 choices，但有 usage
                if chunk.usage:
                    usage = chunk.usage
                continue

            delta = chunk.choices[0].delta

            # 处理结构化思考 delta（reasoning_content / reasoning / reasoning_details）
            chunk_saw, chunk_reasoning, chunk_details = _extract_reasoning(delta)
            if chunk_saw:
                if not saw_structured_reasoning:
                    t_flush, c_flush = think_splitter.finish()
                    if t_flush:
                        full_reasoning += t_flush
                        await emit(Event(
                            type=EventType.THINKING_DELTA,
                            data={"content": t_flush},
                            context=context,
                        ))
                    if c_flush:
                        full_content += c_flush
                        await emit(Event(
                            type=EventType.TEXT_DELTA,
                            data={"content": c_flush},
                            context=context,
                        ))
                saw_structured_reasoning = True
            if chunk_details:
                self._merge_reasoning_details(reasoning_details, chunk_details)
            if chunk_reasoning:
                full_reasoning += chunk_reasoning
                await emit(Event(
                    type=EventType.THINKING_DELTA,
                    data={"content": chunk_reasoning},
                    context=context,
                ))

            # 处理 content delta（无结构化思考字段时兼容前导 <think>...</think>）
            if delta.content:
                if saw_structured_reasoning:
                    full_content += delta.content
                    await emit(Event(
                        type=EventType.TEXT_DELTA,
                        data={"content": delta.content},
                        context=context,
                    ))
                else:
                    think_part, text_part = think_splitter.feed(delta.content)
                    if think_part:
                        full_reasoning += think_part
                        await emit(Event(
                            type=EventType.THINKING_DELTA,
                            data={"content": think_part},
                            context=context,
                        ))
                    if text_part:
                        full_content += text_part
                        await emit(Event(
                            type=EventType.TEXT_DELTA,
                            data={"content": text_part},
                            context=context,
                        ))
            elif getattr(delta, "refusal", None):
                full_refusal += delta.refusal

            # 收集 tool_calls delta
            if delta.tool_calls:
                for tc in delta.tool_calls:
                    idx = tc.index
                    if idx not in tool_calls_chunks:
                        tool_calls_chunks[idx] = {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    if tc.id:
                        tool_calls_chunks[idx]["id"] = tc.id
                    if tc.function and tc.function.name:
                        tool_calls_chunks[idx]["function"]["name"] += tc.function.name
                    if tc.function and tc.function.arguments:
                        tool_calls_chunks[idx]["function"]["arguments"] += tc.function.arguments

            # 获取 usage（最后一个 chunk）
            if chunk.usage:
                usage = chunk.usage

        if not saw_structured_reasoning:
            think_part, text_part = think_splitter.finish()
            if think_part:
                full_reasoning += think_part
                await emit(Event(
                    type=EventType.THINKING_DELTA,
                    data={"content": think_part},
                    context=context,
                ))
            if text_part:
                full_content += text_part
                await emit(Event(
                    type=EventType.TEXT_DELTA,
                    data={"content": text_part},
                    context=context,
                ))

        if not full_content and full_refusal:
            full_content = full_refusal
            await emit(Event(
                type=EventType.TEXT_DELTA,
                data={"content": full_refusal},
                context=context,
            ))

        # 构建完整的 message 对象
        message = self._build_message(full_content, full_reasoning, tool_calls_chunks)
        if saw_structured_reasoning or full_reasoning:
            object.__setattr__(message, 'reasoning_content', full_reasoning)
        if reasoning_details:
            object.__setattr__(message, 'reasoning_details', reasoning_details)
        return AdapterResult(message=message, usage=self._convert_usage(usage), response_model=response_model)

    @staticmethod
    def _convert_usage(usage) -> NormalizedUsage | None:
        """
        Chat Completions usage（SDK 对象或 SimpleNamespace）-> NormalizedUsage

        兼容形态：
        - DeepSeek: prompt_cache_hit_tokens（缓存命中）
        - OpenAI: prompt_tokens_details.cached_tokens +
                  completion_tokens_details.reasoning_tokens（思考 token）
        - Anthropic 预留: cache_creation_input_tokens -> cache_write_tokens
        """
        if usage is None:
            return None
        prompt = getattr(usage, "prompt_tokens", 0) or 0
        completion = getattr(usage, "completion_tokens", 0) or 0
        total = getattr(usage, "total_tokens", None)
        if total is None:
            total = prompt + completion

        cached = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
        if not cached:
            p_details = getattr(usage, "prompt_tokens_details", None)
            if p_details is not None:
                cached = getattr(p_details, "cached_tokens", 0) or 0

        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0

        reasoning = 0
        c_details = getattr(usage, "completion_tokens_details", None)
        if c_details is not None:
            reasoning = getattr(c_details, "reasoning_tokens", 0) or 0

        return NormalizedUsage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=total,
            cached_tokens=cached,
            cache_write_tokens=cache_write,
            reasoning_tokens=reasoning,
        )
