"""StackChan 设备凭证、WebSocket 连接会话、指令回执与事件存储服务。"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from contextlib import suppress
from copy import deepcopy
import hashlib
import hmac
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any, Awaitable, Callable

from .led_scripts import (
    BUILTIN_OFF_NAME,
    BUILTIN_OFF_SCRIPT,
    validate_and_compile_steps,
    validate_brightness,
    validate_description,
    validate_duration_ms,
    validate_loop,
    validate_script_name,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
VALID_MOODS = frozenset({
    "neutral",
    "happy",
    "sad",
    "angry",
    "sleepy",
    "doubt",
    "surprised",
    "shy",
    "thinking",
})
VALID_HEAD_PRESETS = frozenset({"center", "nod", "shake", "tilt_head", "look_around"})
VALID_PHOTO_RESOLUTIONS = frozenset({"qvga", "vga"})
VALID_TRANSPORTS = frozenset({"wifi", "ble_relay"})
MAX_PHOTO_BYTES = 512 * 1024
MAX_PHOTO_CHUNKS = 128


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class _LiveConnection:
    def __init__(self, device_id: str, websocket: Any):
        self.device_id = device_id
        self.websocket = websocket
        self.connected_at = time.time()
        self.last_activity = self.connected_at
        self.firmware = ""
        self.board = ""
        self.transport = "wifi"
        self.capabilities: list[str] = []
        self.telemetry: dict[str, Any] = {}
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.photo_buffers: dict[str, dict[str, Any]] = {}
        self._send_lock = asyncio.Lock()

    async def send_json(self, payload: dict[str, Any]) -> None:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        async with self._send_lock:
            await self.websocket.send_text(text)

    def fail_pending(self, reason: str) -> None:
        for fut in list(self.pending.values()):
            if not fut.done():
                fut.set_result({"status": "offline", "error": reason})
        self.pending.clear()
        self.photo_buffers.clear()


class StackChanService:
    """管理 StackChan 绑定设备、LED 脚本库、传感器事件与实时 WebSocket 指令通道。"""

    def __init__(
        self,
        db_path: Path,
        *,
        emit_ui_event: Callable[[str, Any], Awaitable[None]] | None = None,
        command_timeout: float = 5.0,
        max_event_history: int = 200,
    ):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._emit_ui_event = emit_ui_event
        self.command_timeout = max(1.0, float(command_timeout))
        self.max_event_history = max(20, int(max_event_history))
        self._connections: dict[str, _LiveConnection] = {}
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=min(self.max_event_history, 200))
        self._latest_photo_bytes: bytes | None = None
        self._latest_photo_meta: dict[str, Any] | None = None
        self._init_db()
        self._load_recent_events()

    def _connect_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect_db() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    secret_hash TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_seen_at REAL,
                    revoked_at REAL,
                    firmware TEXT NOT NULL DEFAULT '',
                    board TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS led_scripts (
                    name TEXT PRIMARY KEY,
                    description TEXT NOT NULL DEFAULT '',
                    steps_json TEXT NOT NULL,
                    compiled_json TEXT NOT NULL,
                    brightness INTEGER NOT NULL DEFAULT 40,
                    loop_count INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    data_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_events_created ON events(created_at DESC);
                """
            )

    def _load_recent_events(self) -> None:
        with self._connect_db() as conn:
            rows = conn.execute(
                "SELECT id, device_id, kind, data_json, created_at FROM events ORDER BY id DESC LIMIT ?",
                (self._recent_events.maxlen or 100,),
            ).fetchall()
        for row in reversed(rows):
            try:
                data = json.loads(row["data_json"])
            except Exception:
                data = {}
            self._recent_events.append({
                "id": int(row["id"]),
                "device_id": str(row["device_id"]),
                "kind": str(row["kind"]),
                "data": data,
                "timestamp": float(row["created_at"]),
            })

    async def _push_ui(self, event: str, payload: Any) -> None:
        if self._emit_ui_event is None:
            return
        try:
            await self._emit_ui_event(event, payload)
        except Exception:
            logger.debug("推送 StackChan UI 事件失败: %s", event, exc_info=True)

    # ── 设备绑定与鉴权 ──────────────────────────────────────────────

    def create_device(self, name: str = "StackChan") -> dict[str, Any]:
        clean_name = str(name or "").strip()[:64] or "StackChan"
        device_id = f"sc_{secrets.token_hex(8)}"
        secret = secrets.token_urlsafe(32)
        now = time.time()
        with self._connect_db() as conn:
            conn.execute(
                """
                INSERT INTO devices (id, name, secret_hash, created_at, last_seen_at, revoked_at, firmware, board)
                VALUES (?, ?, ?, ?, NULL, NULL, '', '')
                """,
                (device_id, clean_name, _hash_secret(secret), now),
            )
        return {
            "device_id": device_id,
            "name": clean_name,
            "secret": secret,
            "created_at": now,
            "ws_path": "/api/plugins/ext/stackchan/ws",
        }

    def list_devices(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        query = "SELECT id, name, created_at, last_seen_at, revoked_at, firmware, board FROM devices"
        if not include_revoked:
            query += " WHERE revoked_at IS NULL"
        query += " ORDER BY created_at DESC"
        with self._connect_db() as conn:
            rows = conn.execute(query).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            did = str(row["id"])
            live = self._connections.get(did)
            items.append({
                "device_id": did,
                "name": str(row["name"]),
                "online": live is not None,
                "created_at": float(row["created_at"]),
                "last_seen_at": live.last_activity if live is not None else row["last_seen_at"],
                "revoked_at": row["revoked_at"],
                "firmware": (live.firmware if live and live.firmware else str(row["firmware"] or "")),
                "board": (live.board if live and live.board else str(row["board"] or "")),
                "transport": (live.transport if live is not None else ""),
                "capabilities": list(live.capabilities) if live is not None else [],
                "telemetry": deepcopy(live.telemetry) if live is not None else {},
            })
        return items

    def verify_device(self, device_id: str, secret: str) -> dict[str, Any] | None:
        did = str(device_id or "").strip()
        sec = str(secret or "").strip()
        if not did or not sec:
            return None
        with self._connect_db() as conn:
            row = conn.execute(
                "SELECT id, name, secret_hash, revoked_at FROM devices WHERE id = ?",
                (did,),
            ).fetchone()
        if row is None or row["revoked_at"] is not None:
            return None
        expected = str(row["secret_hash"])
        if not hmac.compare_digest(_hash_secret(sec), expected):
            return None
        return {"device_id": str(row["id"]), "name": str(row["name"])}

    def is_device_active(self, device_id: str) -> bool:
        with self._connect_db() as conn:
            row = conn.execute(
                "SELECT revoked_at FROM devices WHERE id = ?",
                (device_id,),
            ).fetchone()
        return row is not None and row["revoked_at"] is None

    async def revoke_device(self, device_id: str) -> bool:
        now = time.time()
        with self._connect_db() as conn:
            cur = conn.execute(
                "UPDATE devices SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, device_id),
            )
            changed = cur.rowcount > 0
        live = self._connections.pop(device_id, None)
        if live is not None:
            live.fail_pending("设备密钥已吊销")
            with suppress(Exception):
                await live.websocket.close(code=4401, reason="设备密钥已吊销")
            await self._push_ui("device_status", {"device_id": device_id, "online": False, "revoked": True})
        return changed

    def _touch_device(self, device_id: str, *, firmware: str | None = None, board: str | None = None) -> None:
        now = time.time()
        with self._connect_db() as conn:
            if firmware is not None or board is not None:
                conn.execute(
                    "UPDATE devices SET last_seen_at = ?, firmware = COALESCE(?, firmware), board = COALESCE(?, board) WHERE id = ?",
                    (now, firmware, board, device_id),
                )
            else:
                conn.execute("UPDATE devices SET last_seen_at = ? WHERE id = ?", (now, device_id))

    # ── WebSocket 生命周期与消息处理 ────────────────────────────────

    async def attach_connection(self, device_id: str, websocket: Any) -> _LiveConnection:
        old = self._connections.pop(device_id, None)
        if old is not None:
            old.fail_pending("设备重新连接，旧会话已替换")
            with suppress(Exception):
                await old.websocket.close(code=4000, reason="新连接已取代旧连接")
        conn = _LiveConnection(device_id, websocket)
        self._connections[device_id] = conn
        self._touch_device(device_id)
        await self._push_ui("device_status", {"device_id": device_id, "online": True})
        return conn

    async def detach_connection(self, device_id: str, conn: _LiveConnection) -> None:
        if self._connections.get(device_id) is conn:
            self._connections.pop(device_id, None)
            self._touch_device(device_id)
            await self._push_ui("device_status", {"device_id": device_id, "online": False})
        conn.fail_pending("设备已断开连接")

    async def close_all(self) -> None:
        items = list(self._connections.items())
        self._connections.clear()
        for _did, conn in items:
            conn.fail_pending("插件已卸载或服务正在关闭")
            with suppress(Exception):
                await conn.websocket.close(code=1001, reason="服务正在关闭")

    async def handle_ws_message(self, conn: _LiveConnection, raw_text: str) -> None:
        conn.last_activity = time.time()
        try:
            msg = json.loads(raw_text)
        except json.JSONDecodeError:
            await conn.send_json({"type": "error", "error": "invalid_json"})
            return
        if not isinstance(msg, dict):
            return
        msg_type = str(msg.get("type") or "").strip().lower()

        if msg_type == "ping":
            await conn.send_json({"type": "pong", "ts": msg.get("ts", int(time.time() * 1000))})
            return

        if msg_type == "pong":
            return

        if msg_type == "hello":
            conn.firmware = str(msg.get("firmware") or "")[:64]
            conn.board = str(msg.get("board") or "")[:64]
            raw_transport = str(msg.get("transport") or "wifi").strip().lower()
            conn.transport = raw_transport if raw_transport in VALID_TRANSPORTS else "wifi"
            raw_caps = msg.get("capabilities")
            if isinstance(raw_caps, list):
                conn.capabilities = [str(c)[:32] for c in raw_caps[:32]]
            self._touch_device(conn.device_id, firmware=conn.firmware, board=conn.board)
            await self._push_ui(
                "device_status",
                {
                    "device_id": conn.device_id,
                    "online": True,
                    "firmware": conn.firmware,
                    "board": conn.board,
                    "transport": conn.transport,
                },
            )
            return

        if msg_type == "photo_chunk":
            cmd_id = str(msg.get("id") or "")
            if not cmd_id or cmd_id not in conn.pending:
                return
            try:
                seq = int(msg.get("seq"))
                total = int(msg.get("total"))
            except (TypeError, ValueError):
                return
            if total <= 0 or total > MAX_PHOTO_CHUNKS or not (0 <= seq < total):
                return
            raw_b64 = msg.get("data")
            if not isinstance(raw_b64, str) or not raw_b64:
                return
            try:
                chunk_bytes = base64.b64decode(raw_b64, validate=True)
            except Exception:
                return
            buf = conn.photo_buffers.get(cmd_id)
            if buf is None:
                buf = {
                    "total": total,
                    "width": int(msg.get("width") or 0),
                    "height": int(msg.get("height") or 0),
                    "mime": str(msg.get("mime") or "image/jpeg")[:32],
                    "chunks": {},
                    "size": 0,
                }
                conn.photo_buffers[cmd_id] = buf
            if buf["total"] != total:
                return
            prev = buf["chunks"].get(seq)
            next_size = buf["size"] - (len(prev) if prev is not None else 0) + len(chunk_bytes)
            if next_size > MAX_PHOTO_BYTES:
                conn.photo_buffers.pop(cmd_id, None)
                return
            buf["chunks"][seq] = chunk_bytes
            buf["size"] = next_size
            return

        if msg_type == "ack":
            cmd_id = str(msg.get("id") or "")
            status = str(msg.get("status") or "executed").strip().lower()
            if status not in {"executed", "error"}:
                status = "executed"
            detail = str(msg.get("detail") or "")[:300]
            state_update = msg.get("state")
            if isinstance(state_update, dict):
                self._merge_telemetry(conn, state_update)
                await self._push_ui(
                    "telemetry",
                    {"device_id": conn.device_id, "telemetry": deepcopy(conn.telemetry)},
                )
            photo_buf = conn.photo_buffers.pop(cmd_id, None)
            fut = conn.pending.pop(cmd_id, None)
            if fut is not None and not fut.done():
                result: dict[str, Any] = {
                    "status": status,
                    "device_id": conn.device_id,
                }
                if detail:
                    result["detail"] = detail
                if isinstance(state_update, dict):
                    result["state"] = deepcopy(state_update)
                if photo_buf is not None:
                    result["_photo_buf"] = photo_buf
                fut.set_result(result)
            return

        if msg_type == "telemetry":
            payload = {k: v for k, v in msg.items() if k != "type"}
            self._merge_telemetry(conn, payload)
            self._touch_device(conn.device_id)
            await self._push_ui(
                "telemetry",
                {"device_id": conn.device_id, "telemetry": deepcopy(conn.telemetry)},
            )
            return

        if msg_type == "event":
            kind = str(msg.get("kind") or "unknown").strip().lower()[:64] or "unknown"
            data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
            record = self.record_event(conn.device_id, kind, data)
            await self._push_ui("event", record)
            return

    def _merge_telemetry(self, conn: _LiveConnection, patch: dict[str, Any]) -> None:
        allowed_keys = {
            "battery_pct",
            "charging",
            "wifi_rssi",
            "pan",
            "tilt",
            "mood",
            "led_script",
            "ambient_lux",
            "proximity",
            "uptime_s",
            "text",
            "power_mode",
        }
        for key, value in patch.items():
            if key in allowed_keys:
                conn.telemetry[key] = value
        conn.telemetry["updated_at"] = time.time()

    # ── 事件留档 ───────────────────────────────────────────────────

    def record_event(self, device_id: str, kind: str, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        serialized = json.dumps(data, ensure_ascii=False)
        with self._connect_db() as conn:
            cur = conn.execute(
                "INSERT INTO events (device_id, kind, data_json, created_at) VALUES (?, ?, ?, ?)",
                (device_id, kind, serialized, now),
            )
            event_id = int(cur.lastrowid or 0)
            conn.execute(
                """
                DELETE FROM events WHERE id NOT IN (
                    SELECT id FROM events ORDER BY id DESC LIMIT ?
                )
                """,
                (self.max_event_history,),
            )
        record = {
            "id": event_id,
            "device_id": device_id,
            "kind": kind,
            "data": deepcopy(data),
            "timestamp": now,
        }
        self._recent_events.append(record)
        return record

    def list_events(self, *, limit: int = 20, device_id: str | None = None) -> list[dict[str, Any]]:
        clamped = max(1, min(int(limit), self.max_event_history))
        with self._connect_db() as conn:
            if device_id:
                rows = conn.execute(
                    "SELECT id, device_id, kind, data_json, created_at FROM events WHERE device_id = ? ORDER BY id DESC LIMIT ?",
                    (device_id, clamped),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT id, device_id, kind, data_json, created_at FROM events ORDER BY id DESC LIMIT ?",
                    (clamped,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                data = json.loads(row["data_json"])
            except Exception:
                data = {}
            out.append({
                "id": int(row["id"]),
                "device_id": str(row["device_id"]),
                "kind": str(row["kind"]),
                "data": data,
                "timestamp": float(row["created_at"]),
            })
        return out

    def clear_events(self) -> int:
        with self._connect_db() as conn:
            cur = conn.execute("DELETE FROM events")
            count = int(cur.rowcount or 0)
        self._recent_events.clear()
        return count

    # ── LED 脚本库 ─────────────────────────────────────────────────

    def save_led_script(
        self,
        *,
        name: str,
        steps: Any,
        description: Any = "",
        brightness: Any = 40,
        loop: Any = 0,
    ) -> dict[str, Any]:
        clean_name = validate_script_name(name, allow_builtin=False)
        clean_desc = validate_description(description)
        clean_brightness = validate_brightness(brightness, default=40)
        clean_loop = validate_loop(loop, default=0)
        norm_steps, compiled_steps = validate_and_compile_steps(steps)
        now = time.time()

        with self._connect_db() as conn:
            existing = conn.execute(
                "SELECT created_at FROM led_scripts WHERE name = ?",
                (clean_name,),
            ).fetchone()
            created_at = float(existing["created_at"]) if existing is not None else now
            conn.execute(
                """
                INSERT INTO led_scripts
                    (name, description, steps_json, compiled_json, brightness, loop_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = excluded.description,
                    steps_json = excluded.steps_json,
                    compiled_json = excluded.compiled_json,
                    brightness = excluded.brightness,
                    loop_count = excluded.loop_count,
                    updated_at = excluded.updated_at
                """,
                (
                    clean_name,
                    clean_desc,
                    json.dumps(norm_steps, ensure_ascii=False),
                    json.dumps(compiled_steps, ensure_ascii=False),
                    clean_brightness,
                    clean_loop,
                    created_at,
                    now,
                ),
            )

        return {
            "name": clean_name,
            "description": clean_desc,
            "builtin": False,
            "brightness": clean_brightness,
            "loop": clean_loop,
            "steps": norm_steps,
            "step_count": len(norm_steps),
            "created_at": created_at,
            "updated_at": now,
        }

    def get_led_script(self, name: str) -> dict[str, Any] | None:
        clean_name = validate_script_name(name, allow_builtin=True)
        if clean_name == BUILTIN_OFF_NAME:
            return deepcopy(BUILTIN_OFF_SCRIPT)
        with self._connect_db() as conn:
            row = conn.execute(
                """
                SELECT name, description, steps_json, compiled_json, brightness, loop_count, created_at, updated_at
                FROM led_scripts WHERE name = ?
                """,
                (clean_name,),
            ).fetchone()
        if row is None:
            return None
        return {
            "name": str(row["name"]),
            "description": str(row["description"]),
            "builtin": False,
            "brightness": int(row["brightness"]),
            "loop": int(row["loop_count"]),
            "steps": json.loads(row["steps_json"]),
            "compiled_steps": json.loads(row["compiled_json"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
        }

    def list_led_scripts(self, *, include_steps: bool = False) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = [
            {
                "name": BUILTIN_OFF_NAME,
                "description": BUILTIN_OFF_SCRIPT["description"],
                "builtin": True,
                "brightness": 0,
                "loop": 1,
                "step_count": 1,
                **({"steps": deepcopy(BUILTIN_OFF_SCRIPT["steps"])} if include_steps else {}),
            }
        ]
        with self._connect_db() as conn:
            rows = conn.execute(
                """
                SELECT name, description, steps_json, brightness, loop_count, created_at, updated_at
                FROM led_scripts ORDER BY updated_at DESC, name ASC
                """
            ).fetchall()
        for row in rows:
            steps = json.loads(row["steps_json"])
            entry: dict[str, Any] = {
                "name": str(row["name"]),
                "description": str(row["description"]),
                "builtin": False,
                "brightness": int(row["brightness"]),
                "loop": int(row["loop_count"]),
                "step_count": len(steps),
                "created_at": float(row["created_at"]),
                "updated_at": float(row["updated_at"]),
            }
            if include_steps:
                entry["steps"] = steps
            items.append(entry)
        return items

    def delete_led_script(self, name: str) -> bool:
        clean_name = validate_script_name(name, allow_builtin=False)
        with self._connect_db() as conn:
            cur = conn.execute("DELETE FROM led_scripts WHERE name = ?", (clean_name,))
            return cur.rowcount > 0

    # ── 指令下发与状态查询 ──────────────────────────────────────────

    def _pick_connection(self, device_id: str | None = None) -> _LiveConnection | None:
        if device_id:
            return self._connections.get(device_id)
        if not self._connections:
            return None
        return max(self._connections.values(), key=lambda c: c.last_activity)

    async def send_command(
        self,
        action: str,
        params: dict[str, Any],
        *,
        device_id: str | None = None,
        wait_ack: bool = True,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        conn = self._pick_connection(device_id)
        if conn is None:
            return {
                "status": "offline",
                "error": "StackChan 当前未在线，无法执行物理指令",
            }
        cmd_id = f"cmd_{secrets.token_hex(6)}"
        envelope = {
            "type": "cmd",
            "id": cmd_id,
            "action": action,
            "params": params,
        }
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] | None = None
        if wait_ack:
            fut = loop.create_future()
            conn.pending[cmd_id] = fut
        try:
            await conn.send_json(envelope)
        except Exception as exc:
            if fut is not None:
                conn.pending.pop(cmd_id, None)
            await self.detach_connection(conn.device_id, conn)
            return {
                "status": "offline",
                "error": f"发送到 StackChan 失败，设备可能已断线: {exc}",
            }

        if not wait_ack or fut is None:
            return {"status": "sent", "device_id": conn.device_id}

        wait_sec = self.command_timeout if timeout is None else max(0.5, float(timeout))
        try:
            res = await asyncio.wait_for(fut, timeout=wait_sec)
        except TimeoutError:
            conn.pending.pop(cmd_id, None)
            conn.photo_buffers.pop(cmd_id, None)
            return {
                "status": "timeout",
                "device_id": conn.device_id,
                "error": f"已下发指令但 {wait_sec:g} 秒内未收到设备执行回执，请勿假定已成功执行",
            }
        if res.get("status") == "executed":
            await self._push_ui(
                "command_executed",
                {
                    "device_id": conn.device_id,
                    "action": action,
                    "params": deepcopy(params),
                    "state": deepcopy(res.get("state") or {}),
                },
            )
        return res

    async def move_head(
        self,
        *,
        pan: float | None = None,
        tilt: float | None = None,
        preset: str | None = None,
        speed: float = 0.5,
        release_after: bool = True,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            raise ValueError("speed 必须为 0.1~1.0 的数值")
        speed_val = float(speed)
        if not (0.1 <= speed_val <= 1.0):
            raise ValueError("speed 须在 0.1~1.0 之间")

        params: dict[str, Any] = {
            "speed": round(speed_val, 3),
            "release_after": bool(release_after),
        }
        if preset is not None and str(preset).strip():
            clean_preset = str(preset).strip().lower()
            if clean_preset not in VALID_HEAD_PRESETS:
                raise ValueError(f"不支持的 preset: {preset!r}（可选: {', '.join(sorted(VALID_HEAD_PRESETS))}）")
            params["preset"] = clean_preset
        else:
            if pan is None and tilt is None:
                raise ValueError("至少需要提供 pan、tilt 或 preset 之一")
            if pan is not None:
                if isinstance(pan, bool) or not isinstance(pan, (int, float)):
                    raise ValueError("pan 必须为数值")
                pan_val = float(pan)
                if not (-180.0 <= pan_val <= 180.0):
                    raise ValueError("pan 须在 -180 ~ 180 之间")
                params["pan"] = round(pan_val, 2)
            if tilt is not None:
                if isinstance(tilt, bool) or not isinstance(tilt, (int, float)):
                    raise ValueError("tilt 必须为数值")
                tilt_val = float(tilt)
                if not (-10.0 <= tilt_val <= 70.0):
                    raise ValueError("tilt 须在 -10 ~ 70 之间（对应安全物理俯仰角 5°~85°）")
                params["tilt"] = round(tilt_val, 2)

        return await self.send_command("move_head", params, device_id=device_id)

    async def set_expression(
        self,
        *,
        mood: str,
        gaze_x: float | None = None,
        gaze_y: float | None = None,
        duration_ms: int = 0,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        clean_mood = str(mood or "").strip().lower()
        if clean_mood not in VALID_MOODS:
            raise ValueError(f"不支持的 mood: {mood!r}（可选: {', '.join(sorted(VALID_MOODS))}）")
        dur = validate_duration_ms(duration_ms, default=0, maximum=600_000)
        params: dict[str, Any] = {
            "mood": clean_mood,
            "duration_ms": dur,
        }
        if gaze_x is not None:
            if isinstance(gaze_x, bool) or not isinstance(gaze_x, (int, float)) or not (-1.0 <= float(gaze_x) <= 1.0):
                raise ValueError("gaze_x 须在 -1.0 ~ 1.0 之间")
            params["gaze_x"] = round(float(gaze_x), 3)
        if gaze_y is not None:
            if isinstance(gaze_y, bool) or not isinstance(gaze_y, (int, float)) or not (-1.0 <= float(gaze_y) <= 1.0):
                raise ValueError("gaze_y 须在 -1.0 ~ 1.0 之间")
            params["gaze_y"] = round(float(gaze_y), 3)
        return await self.send_command("set_expression", params, device_id=device_id)

    async def show_text(
        self,
        *,
        text: str = "",
        duration_ms: int = 8000,
        clear: bool = False,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        clean_text = str(text or "").strip()
        if not clear and not clean_text:
            raise ValueError("text 不能为空（若需清空请传 clear=true）")
        if len(clean_text) > 80:
            raise ValueError("text 最多 80 个字符")
        dur = validate_duration_ms(duration_ms, default=8000, maximum=300_000)
        params = {
            "text": "" if clear else clean_text,
            "duration_ms": 0 if clear else dur,
            "clear": bool(clear),
        }
        return await self.send_command("show_text", params, device_id=device_id)

    async def run_led_script(
        self,
        *,
        name: str,
        brightness: int | None = None,
        loop: int | None = None,
        duration_ms: int = 0,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        script = self.get_led_script(name)
        if script is None:
            available = [item["name"] for item in self.list_led_scripts()]
            return {
                "status": "error",
                "error": f"未找到 LED 脚本 {name!r}",
                "available_scripts": available,
            }
        eff_brightness = validate_brightness(brightness, default=int(script["brightness"]))
        eff_loop = validate_loop(loop, default=int(script["loop"]))
        eff_duration = validate_duration_ms(duration_ms, default=0, maximum=600_000)
        params = {
            "name": script["name"],
            "brightness": eff_brightness,
            "loop": eff_loop,
            "duration_ms": eff_duration,
            "steps": script["compiled_steps"],
        }
        res = await self.send_command("run_led_script", params, device_id=device_id)
        if res.get("status") == "executed":
            res["script"] = script["name"]
        return res

    async def take_photo(
        self,
        *,
        resolution: str = "vga",
        quality: int = 75,
        device_id: str | None = None,
    ) -> tuple[dict[str, Any], bytes | None]:
        clean_res = str(resolution or "vga").strip().lower()
        if clean_res not in VALID_PHOTO_RESOLUTIONS:
            raise ValueError(f"不支持的 resolution: {resolution!r}（可选: qvga, vga）")
        if isinstance(quality, bool) or not isinstance(quality, (int, float)):
            raise ValueError("quality 必须为 15~95 的整数")
        q_val = int(round(float(quality)))
        if not (15 <= q_val <= 95):
            raise ValueError("quality 须在 15 ~ 95 之间")

        picked = self._pick_connection(device_id)
        photo_timeout = 25.0 if (picked is not None and picked.transport == "ble_relay") else 15.0
        res = await self.send_command(
            "take_photo",
            {"resolution": clean_res, "quality": q_val},
            device_id=device_id,
            timeout=max(self.command_timeout, photo_timeout),
        )
        photo_buf = res.pop("_photo_buf", None)
        if res.get("status") != "executed":
            return res, None

        if not isinstance(photo_buf, dict):
            return {
                "status": "error",
                "device_id": res.get("device_id"),
                "error": "设备返回已执行但未上传照片数据",
            }, None

        total = int(photo_buf.get("total") or 0)
        chunks = photo_buf.get("chunks") or {}
        if total <= 0 or any(i not in chunks for i in range(total)):
            return {
                "status": "error",
                "device_id": res.get("device_id"),
                "error": f"照片分片不完整（收到 {len(chunks)}/{total} 片）",
            }, None

        jpg_bytes = b"".join(chunks[i] for i in range(total))
        if len(jpg_bytes) < 4 or not jpg_bytes.startswith(b"\xff\xd8"):
            return {
                "status": "error",
                "device_id": res.get("device_id"),
                "error": "照片 JPEG 数据校验失败",
            }, None

        now = time.time()
        meta = {
            "device_id": res.get("device_id"),
            "width": int(photo_buf.get("width") or 0),
            "height": int(photo_buf.get("height") or 0),
            "mime": "image/jpeg",
            "bytes": len(jpg_bytes),
            "resolution": clean_res,
            "captured_at": now,
        }
        self._latest_photo_bytes = jpg_bytes
        self._latest_photo_meta = dict(meta)

        data_url = "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii")
        await self._push_ui("photo_captured", {**meta, "data_url": data_url})

        out = {
            "status": "executed",
            **meta,
        }
        if isinstance(res.get("state"), dict):
            out["state"] = res["state"]
        return out, jpg_bytes

    def get_latest_photo(self) -> dict[str, Any]:
        if self._latest_photo_bytes is None or self._latest_photo_meta is None:
            return {"has_photo": False}
        data_url = "data:image/jpeg;base64," + base64.b64encode(self._latest_photo_bytes).decode("ascii")
        return {
            "has_photo": True,
            **deepcopy(self._latest_photo_meta),
            "data_url": data_url,
        }

    async def notify_host_state(self, state: str, *, platform: str = "") -> None:
        await self._push_ui("host_state", {"state": state, "platform": platform})
        if not self._connections:
            return
        payload = {"state": state, "platform": platform}
        for device_id in list(self._connections):
            await self.send_command("set_host_state", payload, device_id=device_id, wait_ack=False)

    def get_status(
        self,
        *,
        include_events: bool = True,
        event_limit: int = 5,
        include_script_steps: bool = False,
    ) -> dict[str, Any]:
        devices = self.list_devices(include_revoked=False)
        online_devices = [d for d in devices if d["online"]]
        primary = online_devices[0] if online_devices else (devices[0] if devices else None)
        out: dict[str, Any] = {
            "online": bool(online_devices),
            "online_count": len(online_devices),
            "device_count": len(devices),
            "primary_device": primary,
            "devices": devices,
            "led_scripts": self.list_led_scripts(include_steps=include_script_steps),
            "latest_photo": deepcopy(self._latest_photo_meta) if self._latest_photo_meta else None,
        }
        if include_events:
            clamped = max(1, min(int(event_limit), 50))
            out["recent_events"] = self.list_events(limit=clamped)
        return out
