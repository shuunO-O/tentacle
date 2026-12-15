"""可见消息实时/历史一致性；仅使用合成事件、假模型及临时数据库。"""

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from agent.session import AgentSession
from agent.chronicle import ChronicleManager
from agent.protocol import Event, EventType, LoopResult
from web.adapter import WebAdapter
from web.server import create_app
from web.settings import WebSettings


def event(kind, **data):
    return Event(EventType[kind], data)


def displayed_messages(payloads):
    """按现有 WS 协议模拟气泡的增量追加、工具边界与发送确认。"""
    bubbles, streaming = [], False
    for p in payloads:
        kind, data = p["type"], p.get("data", {})
        if kind == "message_delta":
            if not streaming:
                bubbles.append({"platform": data["platform"], "text": ""})
            bubbles[-1]["text"] += data["text"]
            streaming = True
        elif kind == "message":
            bubbles.append({"platform": data["platform"], "text": data["text"]})
            streaming = False
        elif kind in ("tool_call", "message_seg_end", "final", "error"):
            streaming = False
    return [(b["platform"], b["text"].strip()) for b in bubbles]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("delivery", ["success", "failure", "missing"])
async def test_live_messages_equal_saved_history(tmp_path, monkeypatch, stream, split, delivery):
    chronicle = ChronicleManager(str(tmp_path / "chronicle.db"))
    settings = WebSettings(str(tmp_path / "settings.json"))
    settings.update(split_messages=split)
    active = SimpleNamespace(session_id="synthetic", start_time=1, history=[])
    agent = AgentSession.__new__(AgentSession)
    agent._lock = asyncio.Lock()
    agent.platform, agent._system_prompt = "web", "synthetic"
    agent.chronicle = chronicle
    agent.session_manager = SimpleNamespace(
        maybe_compress_daily=AsyncMock(), get_or_create_active_session=lambda: active,
        record_input_time=Mock(), context_tokens=0, save_session=Mock(),
    )
    agent._save_rollback_state = Mock()
    payloads = []
    async def broadcast(payload):
        payloads.append(payload)
    adapter = WebAdapter(agent, SimpleNamespace(broadcast=broadcast), settings=settings)
    agent.callback = adapter._callback
    # The marker is ordinary prose, never a fabricated sent-message bubble.
    before = "我先检查一下\n\n[send_message][qq]\n只是格式示例\n[/send_message]"
    sent, after = "已通知\n\n补充通知", "检查完成\n\n第二段"

    async def run(messages, context):
        async def text(content):
            if stream:
                for delta in (content[:4], content[4:9], content[9:]):
                    await agent._loop.callback(event("TEXT_DELTA", content=delta))
            else:
                await agent._loop.callback(event("TEXT", content=content))
        await text(before)
        await agent._loop.callback(event("TOOL_CALL_START", name="send_message", tool_call_id="send-1",
                                        arguments=json.dumps({"platform": "qq", "text": sent})))
        if delivery != "missing":
            result = {"status": "sent"} if delivery == "success" else {"error": "synthetic failure"}
            await agent._loop.callback(event("TOOL_RESULT", name="send_message", tool_call_id="send-1",
                                            result=json.dumps(result)))
        await text(after)
        await agent._loop.callback(event("FINAL_ANSWER", content=after))
        return LoopResult([*messages, {"role": "assistant", "content": before},
                           {"role": "assistant", "content": after}], after, {})

    agent._loop = SimpleNamespace(run=run, callback=agent._on_event)
    monkeypatch.setattr('agent.session.FileManager', lambda: SimpleNamespace(configured=False))
    await agent.run_round("synthetic input", "harmony")
    saved = chronicle.get_recent_rounds(limit=1)
    expected = [before, sent, after] if delivery == "success" else [before, after]
    assert [m["content"] for m in saved if m["role"] == "assistant"] == expected
    assert len({m["round_id"] for m in saved}) == 1
    assert [m["id"] for m in saved] == sorted(m["id"] for m in saved)
    assert agent._visible_messages is None
    assert active.history[-2]["content"] == before

    app = create_app(None, adapter, agent, None, None, chronicle, settings, None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://synthetic") as client:
        response = await client.get("/api/chat/history?limit=1")
    assert response.status_code == 200
    history = response.json()
    assert history["has_more"] is False
    visible_history = [(m["platform"], text.strip()) for m in history["messages"] if m["role"] == "assistant"
                       for text in m["segments"]]
    assert displayed_messages(payloads) == visible_history
    assert all(isinstance(m["content"], str) for m in history["messages"])
    assert any("只是格式示例" in text and "[send_message]" in text for _, text in visible_history)


async def test_history_paginates_complete_rounds_by_id_not_clock(tmp_path):
    chronicle = ChronicleManager(str(tmp_path / "chronicle.db"))
    for number in range(4):
        chronicle.append_messages("synthetic", [
            {"role": "user", "content": f"input {number}"},
            *[{"role": "assistant", "content": f"output {number}-{part}", "platform": "web"}
              for part in range(number + 1)],
        ], round_id=f"round-{number}")
    # Identical and backwards wall-clock timestamps must not reorder messages.
    with sqlite3.connect(chronicle.db_path) as db:
        db.execute("UPDATE raw_messages SET created_time = 100 - id")
    assert len(chronicle.get_recent_rounds(limit=1)) == 5
    assert len(chronicle.get_recent_rounds(limit=2)) == 9
    settings = WebSettings(str(tmp_path / "settings.json"))
    app = create_app(None, None, None, None, None, chronicle, settings, None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://synthetic") as client:
        first = (await client.get("/api/chat/history?limit=2")).json()
        all_rounds = (await client.get("/api/chat/history?limit=4")).json()
    assert first["has_more"] is True and len(first["messages"]) == 9
    assert all_rounds["has_more"] is False and len(all_rounds["messages"]) == 14
    assert [m["id"] for m in first["messages"]] == list(range(6, 15))
    assert {m["round_id"] for m in first["messages"]} == {"round-2", "round-3"}
    assert all_rounds["messages"][-9:] == first["messages"]

    chronicle.append_messages("another-session", [{"role": "user", "content": "separate input"}],
                              round_id="another-round")
    assert [m["round_id"] for m in chronicle.get_recent_rounds("synthetic", limit=1)] == ["round-3"] * 5


async def test_stream_error_retains_only_displayed_text_and_does_not_leak_pending_sends():
    from agent.visible import VisibleMessages
    visible = VisibleMessages("web")
    visible.consume(event("TEXT_DELTA", content="partial text"))
    visible.consume(event("TOOL_CALL_START", name="send_message", tool_call_id="missing",
                          arguments='{"platform":"qq","text":"unconfirmed"}'))
    visible.consume(event("ERROR", error="synthetic failure"))
    visible.consume(event("TOOL_RESULT", name="send_message", tool_call_id="missing", result='{"status":"sent"}'))
    assert visible.messages == [{"role": "assistant", "platform": "web", "content": "partial text"}]


async def test_tool_calls_archived_in_order_with_truncation_and_scoped_queries(tmp_path, monkeypatch):
    from agent.visible import MAX_TOOL_FIELD_BYTES, truncate_tool_text

    chronicle = ChronicleManager(str(tmp_path / "chronicle.db"))
    settings = WebSettings(str(tmp_path / "settings.json"))
    active = SimpleNamespace(session_id="synthetic", start_time=1, history=[])
    agent = AgentSession.__new__(AgentSession)
    agent._lock = asyncio.Lock()
    agent.platform, agent._system_prompt = "web", "synthetic"
    agent.chronicle = chronicle
    agent.session_manager = SimpleNamespace(
        maybe_compress_daily=AsyncMock(), get_or_create_active_session=lambda: active,
        record_input_time=Mock(), context_tokens=0, save_session=Mock(),
    )
    agent._save_rollback_state = Mock()
    payloads = []

    async def broadcast(payload):
        payloads.append(payload)

    adapter = WebAdapter(agent, SimpleNamespace(broadcast=broadcast), settings=settings)
    agent.callback = adapter._callback

    oversized_result = "中" * (MAX_TOOL_FIELD_BYTES // 2)
    assert len(oversized_result.encode("utf-8")) > MAX_TOOL_FIELD_BYTES
    truncated = truncate_tool_text(oversized_result)
    assert "已截断" in truncated
    assert truncate_tool_text("short") == "short"

    async def run(messages, context):
        await agent._loop.callback(event("TEXT", content="开始检查"))
        await agent._loop.callback(event(
            "TOOL_CALL_START",
            name="read_file",
            tool_call_id="call-1",
            arguments='{"path":"demo.py"}',
        ))
        await agent._loop.callback(event(
            "TOOL_RESULT",
            name="read_file",
            tool_call_id="call-1",
            result=oversized_result,
        ))
        await agent._loop.callback(event("WEB_SEARCH", id="ws-1", query="tentacle docs", status="searching"))
        await agent._loop.callback(event("WEB_SEARCH", id="ws-1", query="tentacle docs", status="completed"))
        await agent._loop.callback(event(
            "TOOL_CALL_START",
            name="send_message",
            tool_call_id="send-1",
            arguments=json.dumps({"platform": "qq", "text": "同步到 QQ"}),
        ))
        await agent._loop.callback(event(
            "TOOL_RESULT",
            name="send_message",
            tool_call_id="send-1",
            result=json.dumps({"status": "sent"}),
        ))
        await agent._loop.callback(event("TEXT", content="检查完成"))
        await agent._loop.callback(event("FINAL_ANSWER", content="检查完成"))
        return LoopResult([*messages, {"role": "assistant", "content": "检查完成"}], "检查完成", {})

    agent._loop = SimpleNamespace(run=run, callback=agent._on_event)
    monkeypatch.setattr("agent.session.FileManager", lambda: SimpleNamespace(configured=False))
    await agent.run_round("帮我看看", "web")

    # WebAdapter 实时通道仍正常派发 tool_call / tool_result / web_search，不把工具当消息气泡广播。
    assert any(p["type"] == "tool_call" and p["data"]["name"] == "read_file" for p in payloads)
    assert any(p["type"] == "tool_result" and p["data"]["name"] == "read_file" for p in payloads)
    assert any(p["type"] == "web_search" and p["data"]["status"] == "completed" for p in payloads)

    saved = chronicle.get_recent_rounds(limit=1)
    assert [m["role"] for m in saved] == ["user", "assistant", "tool", "tool", "assistant", "assistant"]
    assert len({m["round_id"] for m in saved}) == 1
    assert all(isinstance(m["content"], str) for m in saved)

    read_tool = saved[2]["tool_call"]
    assert read_tool["name"] == "read_file"
    assert read_tool["arguments"] == '{"path":"demo.py"}'
    assert "已截断" in read_tool["result"]
    assert read_tool["tool_call_id"] == "call-1"

    ws_tool = saved[3]["tool_call"]
    assert ws_tool["name"] == "联网搜索"
    assert ws_tool["arguments"] == "tentacle docs"
    assert ws_tool["result"] == "搜索完成"
    assert ws_tool["is_web_search"] is True

    # conversation_only=True（新 session 注入）与压缩查询不包含 tool 行。
    conv_only = chronicle.get_recent_rounds(limit=1, conversation_only=True)
    assert all(m["role"] in ("user", "assistant") for m in conv_only)
    by_id = chronicle.get_messages_by_id_range(saved[0]["id"], saved[-1]["id"])
    assert all(m["role"] in ("user", "assistant") for m in by_id)
    by_time = chronicle.get_messages_by_time_range(0, saved[-1]["created_time"] + 10)
    assert all(m["role"] in ("user", "assistant") for m in by_time)

    # /api/chat/history 返回 tool 记录且按 round_id 分页计数。
    app = create_app(None, adapter, agent, None, None, chronicle, settings, None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://synthetic") as client:
        history = (await client.get("/api/chat/history?limit=1")).json()
    assert history["has_more"] is False
    assert [m["role"] for m in history["messages"]] == ["user", "assistant", "tool", "tool", "assistant", "assistant"]
    assert history["messages"][2]["tool_call"]["name"] == "read_file"
    assert "segments" not in history["messages"][2]

    # 回退整轮时连同 tool 记录一并删除。
    deleted = chronicle.rollback_round(saved[0]["round_id"], "synthetic", "synthetic", 1.0)
    assert deleted == len(saved)
    assert chronicle.get_recent_rounds(limit=1) == []


def test_unfinished_tool_call_preserved_and_marked_on_tool_only_cancel(tmp_path):
    from agent.visible import VisibleMessages

    visible = VisibleMessages("web", include_tools=True)
    visible.consume(event("TOOL_CALL_START", name="run_cmd", tool_call_id="c1", arguments='{"cmd":"sleep 9"}'))
    visible.consume(event("ERROR", error="interrupted"))
    assert len(visible.messages) == 1
    assert visible.messages[0]["role"] == "tool"
    payload = json.loads(visible.messages[0]["content"])
    assert payload == {"name": "run_cmd", "arguments": '{"cmd":"sleep 9"}', "result": None, "tool_call_id": "c1"}

    chronicle = ChronicleManager(str(tmp_path / "chronicle.db"))
    chronicle.append_messages("s1", [
        {"role": "user", "content": "run it", "platform": "web"},
        {**visible.messages[0], "interrupted": True},
    ], round_id="r-cancel")
    saved = chronicle.get_recent_rounds(limit=1)
    assert [m["role"] for m in saved] == ["user", "tool"]
    assert saved[1]["interrupted"] is True
    assert saved[1]["tool_call"]["result"] is None


@pytest.mark.asyncio
async def test_chat_history_and_sync_incremental_cursor_and_fallback(tmp_path):
    chronicle = ChronicleManager(str(tmp_path / "chronicle.db"))
    for idx in range(1, 4):
        chronicle.append_messages("s1", [
            {"role": "user", "content": f"q{idx}", "platform": "harmony"},
            {"role": "tool", "platform": "harmony", "tool_call": {"name": "read_file", "arguments": "{}", "result": f"r{idx}"}},
            {"role": "assistant", "content": f"a{idx}\n\np2", "platform": "harmony"},
        ], round_id=f"round-{idx}")

    agent = SimpleNamespace(rounds_snapshot=lambda: [])
    settings = WebSettings(str(tmp_path / "settings.json"))
    settings.update(split_messages=True)
    adapter = WebAdapter(agent, SimpleNamespace(broadcast=AsyncMock()), settings=settings)
    app = create_app(None, adapter, agent, None, None, chronicle, settings, None)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="https://synthetic") as client:
        # 1. Full initial sync (limit=2) returns rounds 2 & 3, has_more=True, and archive_sig
        initial = (await client.get("/api/chat/sync?limit=2")).json()
        assert initial["has_more"] is True
        assert [m["round_id"] for m in initial["messages"]] == ["round-2"] * 3 + ["round-3"] * 3
        sig1 = initial["archive_sig"]
        last_id1 = initial["messages"][-1]["id"]
        first_id1 = initial["messages"][0]["id"]
        assert sig1

        # 2. No changes -> incremental=True with empty messages
        noop = (await client.get(f"/api/chat/sync?limit=2&after_id={last_id1}&archive_sig={sig1}")).json()
        assert noop["incremental"] is True
        assert noop["messages"] == []
        assert noop["archive_sig"] == sig1

        # 3. Cursor pagination before_id loads ONLY round-1 without resending rounds 2 & 3
        earlier = (await client.get(f"/api/chat/history?limit=2&before_id={first_id1}")).json()
        assert earlier["has_more"] is False
        assert [m["round_id"] for m in earlier["messages"]] == ["round-1"] * 3

        # 4. Appending round-4 -> incremental sync returns ONLY round-4 rows
        chronicle.append_messages("s1", [
            {"role": "user", "content": "q4", "platform": "harmony"},
            {"role": "assistant", "content": "a4", "platform": "harmony"},
        ], round_id="round-4")
        delta = (await client.get(f"/api/chat/sync?limit=2&after_id={last_id1}&archive_sig={sig1}")).json()
        assert delta["incremental"] is True
        assert [m["round_id"] for m in delta["messages"]] == ["round-4", "round-4"]
        sig2 = delta["archive_sig"]
        last_id2 = delta["messages"][-1]["id"]
        assert sig2 != sig1

        # 5. Toggling split_messages invalidates prefix signature -> falls back to full sync
        settings.update(split_messages=False)
        split_changed = (await client.get(f"/api/chat/sync?limit=2&after_id={last_id2}&archive_sig={sig2}")).json()
        assert split_changed["incremental"] is False
        assert [m["round_id"] for m in split_changed["messages"]] == ["round-3"] * 3 + ["round-4"] * 2
        sig3 = split_changed["archive_sig"]
        last_id3 = split_changed["messages"][-1]["id"]

        # 6. Rolling back round-3 invalidates prefix signature -> falls back to full sync without ghost rows
        chronicle.rollback_round("round-3", "s1", "s1", 1.0)
        rolled = (await client.get(f"/api/chat/sync?limit=2&after_id={last_id3}&archive_sig={sig3}")).json()
        assert rolled["incremental"] is False
        assert "round-3" not in {m["round_id"] for m in rolled["messages"]}
        assert [m["round_id"] for m in rolled["messages"]] == ["round-2"] * 3 + ["round-4"] * 2
