"""从有序模型事件收集可见消息与工具调用，供实时展示与逐条归档共用。"""

import json

from agent.protocol import Event, EventType

MAX_TOOL_FIELD_BYTES = 16 * 1024

_WEB_SEARCH_STATUS = {
    "in_progress": "准备搜索…",
    "searching": "搜索中…",
    "completed": "搜索完成",
    "failed": "失败（页面无法访问）",
}


def truncate_tool_text(value, max_bytes: int = MAX_TOOL_FIELD_BYTES) -> str:
    """将工具参数或结果转为字符串，超过单字段字节上限时按 UTF-8 边界截断。"""
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    kept = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return f"{kept}\n…[已截断，原始长度 {len(encoded)} 字节]"


class VisibleMessages:
    def __init__(self, platform: str, *, include_tools: bool = False):
        self.platform = platform
        self.include_tools = include_tools
        self.messages: list[dict] = []
        self._stream: list[str] = []
        self._pending_sends: dict[str, dict] = {}
        self._pending_tools: list[tuple[str | None, str, dict, dict]] = []
        self._web_searches: list[tuple[str, dict, dict]] = []

    def _append(self, text: str, platform: str):
        if text.strip():
            self.messages.append({"role": "assistant", "content": text, "platform": platform})

    def _append_tool(self, payload: dict) -> dict:
        msg = {
            "role": "tool",
            "content": json.dumps(payload, ensure_ascii=False),
            "platform": self.platform,
        }
        self.messages.append(msg)
        return msg

    @staticmethod
    def _sync_tool_message(msg: dict, payload: dict):
        msg["content"] = json.dumps(payload, ensure_ascii=False)

    def _record_tool_start(self, data: dict):
        name = str(data.get("name") or "")
        if not name:
            return
        tool_call_id = data.get("tool_call_id")
        payload = {
            "name": name,
            "arguments": truncate_tool_text(data.get("arguments", "")),
            "result": None,
        }
        if tool_call_id:
            payload["tool_call_id"] = str(tool_call_id)
        msg = self._append_tool(payload)
        self._pending_tools.append((str(tool_call_id) if tool_call_id else None, name, payload, msg))

    def _record_tool_result(self, data: dict):
        name = str(data.get("name") or "")
        tool_call_id = str(data["tool_call_id"]) if data.get("tool_call_id") else None
        raw_result = data.get("result")
        result_text = truncate_tool_text(raw_result) if raw_result is not None else ""

        matched_idx = None
        if tool_call_id:
            for idx in range(len(self._pending_tools) - 1, -1, -1):
                if self._pending_tools[idx][0] == tool_call_id:
                    matched_idx = idx
                    break
        if matched_idx is None:
            for idx in range(len(self._pending_tools) - 1, -1, -1):
                if self._pending_tools[idx][1] == name:
                    matched_idx = idx
                    break

        if matched_idx is not None:
            _, _, payload, msg = self._pending_tools.pop(matched_idx)
            payload["result"] = result_text
            self._sync_tool_message(msg, payload)
        elif name:
            payload = {
                "name": name,
                "arguments": "",
                "result": result_text,
            }
            if tool_call_id:
                payload["tool_call_id"] = tool_call_id
            self._append_tool(payload)

    def _record_web_search(self, data: dict):
        query = truncate_tool_text(data.get("query", ""))
        status = str(data.get("status") or "")
        search_id = str(data.get("id") or "")

        matched = None
        if search_id:
            for sid, payload, msg in reversed(self._web_searches):
                if sid == search_id:
                    matched = (payload, msg)
                    break
        if matched is None and query:
            for _, payload, msg in reversed(self._web_searches):
                if payload.get("arguments") == query and payload.get("result") in (None, "准备搜索…", "搜索中…"):
                    matched = (payload, msg)
                    break

        if matched is not None:
            payload, msg = matched
            if query:
                payload["arguments"] = query
            if status in _WEB_SEARCH_STATUS:
                payload["result"] = _WEB_SEARCH_STATUS[status]
            self._sync_tool_message(msg, payload)
        else:
            payload = {
                "name": "联网搜索",
                "arguments": query,
                "result": _WEB_SEARCH_STATUS.get(status),
                "is_web_search": True,
            }
            if search_id:
                payload["search_id"] = search_id
            msg = self._append_tool(payload)
            self._web_searches.append((search_id, payload, msg))

    def finish(self):
        """收尾已显示的增量；没有发送结果的工具调用不生成外发记录。"""
        if self._stream:
            self._append("".join(self._stream), self.platform)
            self._stream.clear()

    def consume(self, event: Event) -> list[dict]:
        """按事件顺序返回本次闭合的消息；流式传输本身不依赖这些记录。"""
        start = len(self.messages)
        kind, data = event.type, event.data or {}
        if kind == EventType.TEXT_DELTA:
            self._stream.append(data.get("content", ""))
        elif kind == EventType.TEXT:
            self.finish()
            self._append(data.get("content", ""), self.platform)
        elif kind == EventType.TOOL_CALL_START:
            self.finish()
            if data.get("name") == "send_message":
                if data.get("tool_call_id"):
                    try:
                        args = json.loads(data.get("arguments", "{}"))
                    except (TypeError, ValueError):
                        args = {}
                    if isinstance(args, dict):
                        platform = args.get("platform", self.platform)
                        text = args.get("text", "")
                        if platform != self.platform and isinstance(text, str) and text.strip():
                            self._pending_sends[data["tool_call_id"]] = {
                                "content": text, "platform": platform,
                            }
            elif self.include_tools:
                self._record_tool_start(data)
        elif kind == EventType.TOOL_RESULT:
            if data.get("name") == "send_message":
                pending = self._pending_sends.pop(data.get("tool_call_id"), None)
                result = data.get("result")
                if pending and result is not None:
                    try:
                        result = json.loads(result)
                    except (TypeError, ValueError):
                        pass
                    if not (isinstance(result, dict) and result.get("error")):
                        self._append(pending["content"], pending["platform"])
            elif self.include_tools:
                self._record_tool_result(data)
        elif kind == EventType.WEB_SEARCH and self.include_tools:
            self.finish()
            self._record_web_search(data)
        elif kind in (EventType.FINAL_ANSWER, EventType.ERROR):
            self.finish()
            self._pending_sends.clear()
            self._pending_tools.clear()
            self._web_searches.clear()
        return self.messages[start:]
