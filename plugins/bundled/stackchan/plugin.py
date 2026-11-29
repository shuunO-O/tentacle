"""内置 StackChan 桌面机器人插件：注册 6 个控制与视觉工具、思考态联动 Hook、REST 管理路由与硬件 WebSocket 端点。"""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import json
import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, Field

from .service import (
    PROTOCOL_VERSION,
    StackChanService,
    VALID_HEAD_PRESETS,
    VALID_MOODS,
    VALID_PHOTO_RESOLUTIONS,
)

logger = logging.getLogger(__name__)

_ACTIVE_SERVICE: StackChanService | None = None


class CreateDeviceBody(BaseModel):
    name: str = Field(default="StackChan", min_length=1, max_length=64)


class MoveHeadBody(BaseModel):
    pan: float | None = None
    tilt: float | None = None
    preset: str | None = None
    speed: float = 0.5
    release_after: bool = True
    device_id: str | None = None


class ExpressionBody(BaseModel):
    mood: str
    gaze_x: float | None = None
    gaze_y: float | None = None
    duration_ms: int = 0
    device_id: str | None = None


class ShowTextBody(BaseModel):
    text: str = ""
    duration_ms: int = 8000
    clear: bool = False
    device_id: str | None = None


class CreateLedScriptBody(BaseModel):
    name: str
    description: str = ""
    steps: list[dict[str, Any]]
    brightness: int = 40
    loop: int = 0


class RunLedScriptBody(BaseModel):
    name: str
    brightness: int | None = None
    loop: int | None = None
    duration_ms: int = 0
    device_id: str | None = None


class TakePhotoBody(BaseModel):
    resolution: str = "vga"
    quality: int = 75
    device_id: str | None = None


def _build_http_router(service: StackChanService) -> APIRouter:
    router = APIRouter()

    @router.get("/status")
    async def status(event_limit: int = 20):
        return service.get_status(
            include_events=True,
            event_limit=max(1, min(event_limit, 50)),
            include_script_steps=True,
        )

    @router.get("/devices")
    async def list_devices():
        return {"devices": service.list_devices(include_revoked=False)}

    @router.post("/devices")
    async def create_device(body: CreateDeviceBody):
        return service.create_device(body.name)

    @router.delete("/devices/{device_id}")
    async def revoke_device(device_id: str):
        ok = await service.revoke_device(device_id)
        if not ok:
            raise HTTPException(404, "设备不存在或已吊销")
        return {"ok": True, "device_id": device_id}

    @router.post("/control/move-head")
    async def control_move_head(body: MoveHeadBody):
        try:
            return await service.move_head(
                pan=body.pan,
                tilt=body.tilt,
                preset=body.preset,
                speed=body.speed,
                release_after=body.release_after,
                device_id=body.device_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.post("/control/expression")
    async def control_expression(body: ExpressionBody):
        try:
            return await service.set_expression(
                mood=body.mood,
                gaze_x=body.gaze_x,
                gaze_y=body.gaze_y,
                duration_ms=body.duration_ms,
                device_id=body.device_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.post("/control/text")
    async def control_text(body: ShowTextBody):
        try:
            return await service.show_text(
                text=body.text,
                duration_ms=body.duration_ms,
                clear=body.clear,
                device_id=body.device_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.get("/led-scripts")
    async def list_led_scripts():
        return {"scripts": service.list_led_scripts(include_steps=True)}

    @router.post("/led-scripts")
    async def save_led_script(body: CreateLedScriptBody):
        try:
            saved = service.save_led_script(
                name=body.name,
                steps=body.steps,
                description=body.description,
                brightness=body.brightness,
                loop=body.loop,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        await service._push_ui("led_scripts_updated", {"name": saved["name"]})
        return saved

    @router.delete("/led-scripts/{name}")
    async def delete_led_script(name: str):
        try:
            deleted = service.delete_led_script(name)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if not deleted:
            raise HTTPException(404, "LED 脚本不存在")
        await service._push_ui("led_scripts_updated", {"deleted": name})
        return {"ok": True, "name": name}

    @router.post("/control/led/run")
    async def control_run_led(body: RunLedScriptBody):
        try:
            return await service.run_led_script(
                name=body.name,
                brightness=body.brightness,
                loop=body.loop,
                duration_ms=body.duration_ms,
                device_id=body.device_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @router.post("/control/take-photo")
    async def control_take_photo(body: TakePhotoBody):
        try:
            res, jpg_bytes = await service.take_photo(
                resolution=body.resolution,
                quality=body.quality,
                device_id=body.device_id,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if jpg_bytes is not None:
            res = {
                **res,
                "data_url": "data:image/jpeg;base64," + base64.b64encode(jpg_bytes).decode("ascii"),
            }
        return res

    @router.get("/photo/latest")
    async def get_latest_photo():
        return service.get_latest_photo()

    @router.get("/events")
    async def list_events(limit: int = 30, device_id: str | None = None):
        return {"events": service.list_events(limit=limit, device_id=device_id)}

    @router.delete("/events")
    async def clear_events():
        cleared = service.clear_events()
        return {"ok": True, "cleared": cleared}

    return router


def _build_ws_router(
    service: StackChanService,
    *,
    device_ok_fn,
    heartbeat_timeout: float,
) -> APIRouter:
    router = APIRouter()

    @router.websocket("/ws")
    async def device_ws(websocket: WebSocket):
        if not device_ok_fn(websocket):
            await websocket.close(code=4401, reason="设备门禁未通过")
            return

        device_id = websocket.headers.get("x-tentacle-device", "").strip()
        secret = websocket.headers.get("x-tentacle-device-secret", "").strip()
        device = service.verify_device(device_id, secret)
        if device is None:
            logger.warning("[stackchan] 拒绝 WS 连接: 硬件设备凭证无效")
            await websocket.close(code=4401, reason="StackChan 设备凭证无效")
            return

        await websocket.accept()
        conn = await service.attach_connection(device["device_id"], websocket)
        try:
            await conn.send_json({
                "type": "welcome",
                "protocol": PROTOCOL_VERSION,
                "server_time": int(time.time()),
                "device_id": device["device_id"],
                "name": device["name"],
                "heartbeat_interval_s": 25,
            })
            while True:
                if not device_ok_fn(websocket) or not service.is_device_active(device["device_id"]):
                    await websocket.close(code=4401, reason="设备授权已失效")
                    break
                if time.time() - conn.last_activity > heartbeat_timeout:
                    logger.info("[stackchan] 设备心跳超时断开: %s", device["device_id"])
                    await websocket.close(code=4008, reason="心跳超时")
                    break
                try:
                    raw_text = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
                except TimeoutError:
                    continue
                await service.handle_ws_message(conn, raw_text)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.debug("[stackchan] WS 连接异常 (%s): %s", device["device_id"], exc)
        finally:
            await service.detach_connection(device["device_id"], conn)

    return router


def setup(ctx) -> None:
    global _ACTIVE_SERVICE

    cfg = ctx.config
    command_timeout = float(cfg.get("command_timeout_seconds", 5) or 5)
    sync_thinking = bool(cfg.get("sync_thinking_state", True))
    max_events = int(cfg.get("max_event_history", 200) or 200)
    heartbeat_timeout = float(cfg.get("heartbeat_timeout_seconds", 75) or 75)

    service = StackChanService(
        ctx.data_path("stackchan.db"),
        emit_ui_event=ctx.web.emit_ui_event,
        command_timeout=command_timeout,
        max_event_history=max_events,
    )
    _ACTIVE_SERVICE = service

    async def move_head_tool(args: dict[str, Any]) -> str:
        try:
            res = await service.move_head(
                pan=args.get("pan"),
                tilt=args.get("tilt"),
                preset=args.get("preset"),
                speed=args.get("speed", 0.5),
                release_after=args.get("release_after", True),
            )
            return json.dumps(res, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)

    async def set_expression_tool(args: dict[str, Any]) -> str:
        try:
            res = await service.set_expression(
                mood=str(args.get("mood") or ""),
                gaze_x=args.get("gaze_x"),
                gaze_y=args.get("gaze_y"),
                duration_ms=args.get("duration_ms", 0),
            )
            return json.dumps(res, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)

    async def led_tool(args: dict[str, Any]) -> str:
        action = str(args.get("action") or "").strip().lower()
        try:
            if action == "create":
                saved = service.save_led_script(
                    name=str(args.get("name") or ""),
                    steps=args.get("steps"),
                    description=args.get("description", ""),
                    brightness=args.get("brightness", 40),
                    loop=args.get("loop", 0),
                )
                await service._push_ui("led_scripts_updated", {"name": saved["name"]})
                return json.dumps({"status": "saved", "script": saved}, ensure_ascii=False)
            if action == "run":
                res = await service.run_led_script(
                    name=str(args.get("name") or ""),
                    brightness=args.get("brightness"),
                    loop=args.get("loop"),
                    duration_ms=args.get("duration_ms", 0),
                )
                return json.dumps(res, ensure_ascii=False)
            return json.dumps(
                {"status": "error", "error": "action 必须为 create 或 run"},
                ensure_ascii=False,
            )
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)

    async def show_text_tool(args: dict[str, Any]) -> str:
        try:
            res = await service.show_text(
                text=str(args.get("text") or ""),
                duration_ms=args.get("duration_ms", 8000),
                clear=bool(args.get("clear", False)),
            )
            return json.dumps(res, ensure_ascii=False)
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)

    async def get_status_tool(args: dict[str, Any]) -> str:
        include_events = bool(args.get("include_events", True))
        raw_limit = args.get("event_limit", 5)
        try:
            limit = max(1, min(int(raw_limit), 20))
        except (TypeError, ValueError):
            limit = 5
        return json.dumps(
            service.get_status(include_events=include_events, event_limit=limit),
            ensure_ascii=False,
        )

    async def take_photo_tool(args: dict[str, Any]) -> str | list[dict[str, Any]]:
        try:
            res, jpg_bytes = await service.take_photo(
                resolution=str(args.get("resolution") or "vga"),
                quality=args.get("quality", 75),
            )
        except ValueError as exc:
            return json.dumps({"status": "error", "error": str(exc)}, ensure_ascii=False)
        if jpg_bytes is None:
            return json.dumps(res, ensure_ascii=False)
        try:
            uploaded = await ctx.files.upload_image(
                jpg_bytes,
                filename=f"stackchan_{int(time.time())}.jpg",
            )
        except Exception as exc:
            logger.warning("[stackchan] 保存拍照附件失败: %s", exc)
            return json.dumps(
                {**res, "warning": f"照片已拍摄，但写入附件失败: {exc}"},
                ensure_ascii=False,
            )
        image_block: dict[str, Any] = {
            "type": "image",
            "local_id": uploaded["local_id"],
            "mime": uploaded["mime"],
        }
        if uploaded.get("file_id"):
            image_block["file_id"] = uploaded["file_id"]
        return [
            {"type": "text", "text": json.dumps(res, ensure_ascii=False)},
            image_block,
        ]

    ctx.register_tool(
        name="move_head",
        description=(
            "控制 StackChan 头部双轴舵机转动或执行预设动作。"
            "坐标系以舒适正视桌前为 (0, 0)：pan 范围 -180~180（左负右正），"
            "tilt 范围 -10~70（-10 为水平平视、0 为默认微抬头 15°、+70 为仰视 85°，固件硬限位保护）。"
            "设备离线时返回 offline，切勿虚报已执行。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "pan": {"type": "number", "minimum": -180, "maximum": 180, "description": "水平角度，-180~180"},
                "tilt": {"type": "number", "minimum": -10, "maximum": 70, "description": "俯仰角度，-10~70（对应物理 5°~85°）"},
                "preset": {
                    "type": "string",
                    "enum": sorted(VALID_HEAD_PRESETS),
                    "description": "预设复合动作（与 pan/tilt 二选一）",
                },
                "speed": {"type": "number", "minimum": 0.1, "maximum": 1.0, "description": "速度 0.1~1.0，默认 0.5"},
                "release_after": {"type": "boolean", "description": "到位后是否释放舵机供电，默认 true"},
            },
        },
        func=move_head_tool,
    )

    ctx.register_tool(
        name="set_expression",
        description="切换 StackChan 屏幕表情与视线方向。设备离线时返回 offline。",
        parameters={
            "type": "object",
            "properties": {
                "mood": {"type": "string", "enum": sorted(VALID_MOODS), "description": "情绪表情名"},
                "gaze_x": {"type": "number", "minimum": -1.0, "maximum": 1.0, "description": "视线水平偏移 -1~1"},
                "gaze_y": {"type": "number", "minimum": -1.0, "maximum": 1.0, "description": "视线垂直偏移 -1~1"},
                "duration_ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 600000,
                    "description": "保持毫秒数，0 表示保持至下次切换",
                },
            },
            "required": ["mood"],
        },
        func=set_expression_tool,
    )

    ctx.register_tool(
        name="led",
        description=(
            "创建或运行 StackChan 12 颗 WS2812C RGB 灯珠的关键帧脚本（action 仅支持 create 或 run）。"
            "create 保存/更新命名脚本（steps 含 pixels/transition/ms；pixels 支持 all/left/right/索引如 0-5 或 12 色数组）；"
            "run 运行已保存脚本或内置 off 关灯。可用脚本名可通过 get_status 查看。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["create", "run"], "description": "create 创建/更新脚本；run 运行脚本"},
                "name": {"type": "string", "description": "脚本名（小写字母开头，含字母/数字/_/-；run 支持内置 off）"},
                "description": {"type": "string", "description": "create 可选：脚本用途简介"},
                "steps": {
                    "type": "array",
                    "description": "create 必填：关键帧列表（1~32 帧），每帧含 pixels、transition(step|fade)、ms(50~60000)",
                    "items": {
                        "type": "object",
                        "properties": {
                            "pixels": {"description": "像素颜色映射对象（all/left/right/0-5/0..11 -> #RRGGBB）或 12 元素颜色数组"},
                            "transition": {"type": "string", "enum": ["step", "fade"]},
                            "ms": {"type": "integer", "minimum": 50, "maximum": 60000},
                        },
                        "required": ["pixels"],
                    },
                },
                "brightness": {"type": "integer", "minimum": 0, "maximum": 100, "description": "亮度 0~100"},
                "loop": {"type": "integer", "minimum": 0, "maximum": 1000, "description": "循环次数，0 为无限循环"},
                "duration_ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 600000,
                    "description": "run 可选：限时运行毫秒数，0 为持续运行",
                },
            },
            "required": ["action", "name"],
        },
        func=led_tool,
    )

    ctx.register_tool(
        name="show_text",
        description="在 StackChan 2.0 寸屏幕底部居中展示简短纯文字（最多 80 字）或清空文字。",
        parameters={
            "type": "object",
            "properties": {
                "text": {"type": "string", "maxLength": 80, "description": "要展示的短文字"},
                "duration_ms": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 300000,
                    "description": "自动收起毫秒数，默认 8000，0 为常驻",
                },
                "clear": {"type": "boolean", "description": "为 true 时立即清空屏幕文字"},
            },
        },
        func=show_text_tool,
    )

    ctx.register_tool(
        name="get_status",
        description="查询 StackChan 在线状态、电量/角度/环境遥测、已保存的 LED 脚本清单及最近上报的物理交互事件。",
        parameters={
            "type": "object",
            "properties": {
                "include_events": {"type": "boolean", "description": "是否返回最近事件，默认 true"},
                "event_limit": {"type": "integer", "minimum": 1, "maximum": 20, "description": "返回事件条数，默认 5"},
            },
        },
        func=get_status_tool,
    )

    ctx.register_tool(
        name="take_photo",
        description=(
            "控制 StackChan 正面 0.3MP 摄像头（GC0308）按需拍摄一张照片并返回图像供视觉查看。"
            "支持 qvga (320x240) 与 vga (640x480，默认)。设备离线或处于低电量模式时诚实返回 offline/error。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "resolution": {
                    "type": "string",
                    "enum": sorted(VALID_PHOTO_RESOLUTIONS),
                    "description": "分辨率：vga (640x480，默认) 或 qvga (320x240)",
                },
                "quality": {
                    "type": "integer",
                    "minimum": 15,
                    "maximum": 95,
                    "description": "JPEG 压缩质量 15~95，默认 75",
                },
            },
        },
        func=take_photo_tool,
    )

    if sync_thinking:
        async def _on_before_round(payload: dict[str, Any]) -> None:
            with suppress(Exception):
                await service.notify_host_state("thinking", platform=str(payload.get("platform") or ""))

        async def _on_after_round(payload: dict[str, Any]) -> None:
            with suppress(Exception):
                await service.notify_host_state("idle", platform=str(payload.get("platform") or ""))

        ctx.on("before_round", _on_before_round)
        ctx.on("after_round", _on_after_round)

    ctx.register_router(_build_http_router(service))
    ctx.register_ws_router(
        _build_ws_router(
            service,
            device_ok_fn=ctx.web.device_ok,
            heartbeat_timeout=heartbeat_timeout,
        )
    )


async def teardown(_ctx) -> None:
    global _ACTIVE_SERVICE
    if _ACTIVE_SERVICE is not None:
        await _ACTIVE_SERVICE.close_all()
        _ACTIVE_SERVICE = None
