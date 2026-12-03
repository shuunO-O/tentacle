"""StackChan 内置插件与宿主硬件 WebSocket 原语测试。"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import APIRouter
from fastapi.testclient import TestClient
import pytest

from agent.commands import CommandRegistry
from plugins.bundled.stackchan.led_scripts import (
    LED_COUNT,
    compile_pixels,
    validate_and_compile_steps,
    validate_script_name,
)
from plugins.context import PluginContext
from plugins.hooks import HookBus
from plugins.manager import PluginManager
from plugins.manifest import bundled_plugins_dir, parse_manifest
from plugins.permissions import PermissionDeniedError
from plugins.ui_bundle import build_plugin_ui_document
from runtime.tool_registry import ToolRegistry
from scripts.deploy import managed as deploy_managed
from web.adapter import ConnectionManager
from web.server import create_app
from web.settings import DEVICE_COOKIE, WebSettings


def _fresh_registry() -> ToolRegistry:
    reg = object.__new__(ToolRegistry)
    reg._tools = {}
    return reg


def test_register_ws_router_guards(tmp_path):
    pdir = tmp_path / "no_perm"
    pdir.mkdir()
    (pdir / "manifest.yaml").write_text("id: no_perm\nname: NoPerm\nversion: '1.0'\n", encoding="utf-8")
    ctx_no_perm = PluginContext(
        manifest=parse_manifest(pdir),
        plugin_dir=pdir,
        data_dir=tmp_path / "data" / "no_perm",
        config={},
        disabled_tools=set(),
        tool_registry=_fresh_registry(),
        command_registry=CommandRegistry(),
    )
    ws_router = APIRouter()

    @ws_router.websocket("/ws")
    async def _ws(websocket):
        await websocket.close()

    with pytest.raises(PermissionDeniedError, match="web:routes"):
        ctx_no_perm.register_ws_router(ws_router)

    pdir_ok = tmp_path / "ws_ok"
    pdir_ok.mkdir()
    (pdir_ok / "manifest.yaml").write_text(
        "id: ws_ok\nname: WsOk\nversion: '1.0'\npermissions:\n  - web:routes\n",
        encoding="utf-8",
    )
    recorded = []
    ctx_ok = PluginContext(
        manifest=parse_manifest(pdir_ok),
        plugin_dir=pdir_ok,
        data_dir=tmp_path / "data" / "ws_ok",
        config={},
        disabled_tools=set(),
        tool_registry=_fresh_registry(),
        command_registry=CommandRegistry(),
        on_ws_router_registered=recorded.append,
    )
    # 空路由拒绝
    with pytest.raises(ValueError, match="不能为空"):
        ctx_ok.register_ws_router(APIRouter())

    # 混入 HTTP 路由拒绝
    mixed = APIRouter()

    @mixed.get("/leak")
    async def _http():
        return {}

    with pytest.raises(ValueError, match="仅允许挂载 WebSocket"):
        ctx_ok.register_ws_router(mixed)

    # 纯 WS 路由通过
    ctx_ok.register_ws_router(ws_router)
    assert len(recorded) == 1


def test_led_script_validation_and_compilation():
    assert validate_script_name("cyan_wave") == "cyan_wave"
    assert validate_script_name("off", allow_builtin=True) == "off"
    with pytest.raises(ValueError, match="内置关灯脚本"):
        validate_script_name("off", allow_builtin=False)
    with pytest.raises(ValueError):
        validate_script_name("123bad")

    _, colors = compile_pixels({"all": "#112233", "right": "#445566", "0-1": "#FF0000", "11": "#00FF00"})
    assert len(colors) == LED_COUNT
    assert colors[0] == "#FF0000"
    assert colors[1] == "#FF0000"
    assert colors[2:6] == ["#112233"] * 4
    assert colors[6:11] == ["#445566"] * 5
    assert colors[11] == "#00FF00"

    norm, compiled = validate_and_compile_steps([
        {"pixels": {"left": "#00AAFF", "right": "#000000"}, "transition": "step", "ms": 200},
        {"pixels": {"right": "#FFAA00"}, "transition": "fade", "ms": 400},
    ])
    assert len(norm) == 2
    assert len(compiled) == 2
    # 第二帧继承上一帧未改写的左侧颜色
    assert compiled[1]["colors"][0] == "#00AAFF"
    assert compiled[1]["colors"][6] == "#FFAA00"

    with pytest.raises(ValueError, match="50~60000"):
        validate_and_compile_steps([{"pixels": {"all": "#FFFFFF"}, "ms": 10}])
    with pytest.raises(ValueError, match="越界"):
        compile_pixels({"12": "#FFFFFF"})


async def test_stackchan_tools_offline_and_led_crud(tmp_path):
    reg = _fresh_registry()
    hooks = HookBus()
    pm = PluginManager(
        plugins_dir=tmp_path / "user_plugins",
        bundled_dir=bundled_plugins_dir(),
        data_dir=tmp_path / "data",
        tool_registry=reg,
        command_registry=CommandRegistry(),
        hook_bus=hooks,
    )
    try:
        states = await pm.startup({
            "plugins": {
                "items": {
                    "stackchan": {
                        "enabled": True,
                        "trusted": True,
                        "config": {"command_timeout_seconds": 2},
                    }
                }
            }
        })
        st = states["stackchan"]
        assert st.status == "active"
        expected_tools = {
            "p_stackchan__move_head",
            "p_stackchan__set_expression",
            "p_stackchan__led",
            "p_stackchan__show_text",
            "p_stackchan__get_status",
            "p_stackchan__take_photo",
        }
        assert expected_tools.issubset(set(reg._tools))
        assert "/api/plugins/ext/stackchan/ws" in st.routes
        assert "/api/plugins/ext/stackchan/status" in st.routes

        # 离线调用必须诚实返回 offline
        move_res = json.loads(await reg.execute("p_stackchan__move_head", {"preset": "nod"}))
        assert move_res["status"] == "offline"
        expr_res = json.loads(await reg.execute("p_stackchan__set_expression", {"mood": "happy"}))
        assert expr_res["status"] == "offline"
        txt_res = json.loads(await reg.execute("p_stackchan__show_text", {"text": "你好"}))
        assert txt_res["status"] == "offline"
        photo_res = json.loads(await reg.execute("p_stackchan__take_photo", {"resolution": "qvga"}))
        assert photo_res["status"] == "offline"

        # LED 脚本创建、查询与缺失报错
        created = json.loads(await reg.execute("p_stackchan__led", {
            "action": "create",
            "name": "warm_breath",
            "description": "柔和暖光呼吸",
            "brightness": 50,
            "loop": 0,
            "steps": [
                {"pixels": {"all": "#FFB74D"}, "transition": "fade", "ms": 800},
                {"pixels": {"all": "#331D08"}, "transition": "fade", "ms": 800},
            ],
        }))
        assert created["status"] == "saved"
        assert created["script"]["name"] == "warm_breath"

        missing = json.loads(await reg.execute("p_stackchan__led", {"action": "run", "name": "nonexistent"}))
        assert missing["status"] == "error"
        assert "warm_breath" in missing["available_scripts"]
        assert "off" in missing["available_scripts"]

        status = json.loads(await reg.execute("p_stackchan__get_status", {"include_events": True, "event_limit": 5}))
        assert status["online"] is False
        names = {item["name"] for item in status["led_scripts"]}
        assert {"off", "warm_breath"}.issubset(names)
    finally:
        await pm.shutdown()


def test_stackchan_ws_end_to_end_auth_commands_hooks_and_revocation(tmp_path):
    reg = _fresh_registry()
    hooks = HookBus()
    pm = PluginManager(
        plugins_dir=tmp_path / "user_plugins",
        bundled_dir=bundled_plugins_dir(),
        data_dir=tmp_path / "data",
        tool_registry=reg,
        command_registry=CommandRegistry(),
        hook_bus=hooks,
    )
    settings = WebSettings(str(tmp_path / "web-settings.json"))
    dev_cookie = settings.create_device("stackchan-hardware")
    settings.set_device_auth(True)
    settings.set_password("super-secret-web-pw")
    web_bearer = settings.issue_token()

    asyncio.run(pm.startup({
        "plugins": {
            "items": {
                "stackchan": {
                    "enabled": True,
                    "trusted": True,
                    "config": {"command_timeout_seconds": 3, "sync_thinking_state": True},
                }
            }
        }
    }))

    fake_session = SimpleNamespace(
        role="chat",
        model_id="sample",
        chronicle=SimpleNamespace(db_path=tmp_path / "unused.db"),
        manager=SimpleNamespace(snapshot=lambda: {}, config_path=tmp_path / "config.yaml"),
    )
    fake_cfg_svc = SimpleNamespace(snapshot=lambda: {}, close=AsyncMock())
    app = create_app(
        ConnectionManager(),
        None,
        fake_session,
        SimpleNamespace(reset_timer=lambda: None),
        None,
        fake_session.chronicle,
        settings,
        None,
        configuration_service=fake_cfg_svc,
        plugin_manager=pm,
    )

    try:
        with TestClient(app) as client:
            # 1. REST 管理端点仍受双因素（Cookie + Web Bearer）保护
            assert client.get("/api/plugins/ext/stackchan/status").status_code == 401
            client.cookies.set(DEVICE_COOKIE, dev_cookie)
            assert client.get("/api/plugins/ext/stackchan/status").status_code == 401
            admin_headers = {"Authorization": f"Bearer {web_bearer}"}

            # 签发硬件独立密钥
            issued = client.post(
                "/api/plugins/ext/stackchan/devices",
                json={"name": "桌宠一号"},
                headers=admin_headers,
            )
            assert issued.status_code == 200
            cred = issued.json()
            dev_id = cred["device_id"]
            dev_secret = cred["secret"]

            # 2. 缺设备 Cookie 被宿主 ws_device_dep 拒绝
            with TestClient(app) as bare_client:
                with pytest.raises(Exception):
                    with bare_client.websocket_connect(
                        "/api/plugins/ext/stackchan/ws",
                        headers={
                            "X-Tentacle-Device": dev_id,
                            "X-Tentacle-Device-Secret": dev_secret,
                        },
                    ):
                        pass

            # 3. 错设备密钥被插件拒绝
            with pytest.raises(Exception):
                with client.websocket_connect(
                    "/api/plugins/ext/stackchan/ws",
                    headers={
                        "X-Tentacle-Device": dev_id,
                        "X-Tentacle-Device-Secret": "wrong-secret",
                    },
                ):
                    pass

            # 4. 有效设备 Cookie + 硬件密钥（无需 12h Web Bearer）连接成功！
            ws_headers = {
                "X-Tentacle-Device": dev_id,
                "X-Tentacle-Device-Secret": dev_secret,
            }
            with client.websocket_connect("/api/plugins/ext/stackchan/ws", headers=ws_headers) as ws:
                welcome = ws.receive_json()
                assert welcome["type"] == "welcome"
                assert welcome["device_id"] == dev_id

                ws.send_json({
                    "type": "hello",
                    "protocol": 1,
                    "firmware": "0.2.0",
                    "board": "m5stack-cores3-stackchan",
                    "transport": "ble_relay",
                    "capabilities": ["move_head", "set_expression", "led_script", "show_text", "camera"],
                })
                ws.send_json({"type": "ping", "ts": 12345})
                assert ws.receive_json() == {"type": "pong", "ts": 12345}

                ws.send_json({
                    "type": "telemetry",
                    "battery_pct": 88,
                    "charging": True,
                    "wifi_rssi": -52,
                    "pan": 0,
                    "tilt": 5,
                    "mood": "neutral",
                    "power_mode": "active",
                })
                ws.send_json({
                    "type": "event",
                    "kind": "touch_head",
                    "data": {"gesture": "click"},
                })

                # 后台线程模拟调用 REST 遥控，主线程扮演硬件收 cmd 并回 ack
                save_resp = client.post(
                    "/api/plugins/ext/stackchan/led-scripts",
                    json={
                        "name": "cyan_pulse",
                        "description": "青色脉动",
                        "brightness": 60,
                        "loop": 2,
                        "steps": [
                            {"pixels": {"left": "#00E5FF", "right": "#002233"}, "transition": "fade", "ms": 300},
                            {"pixels": {"left": "#002233", "right": "#00E5FF"}, "transition": "fade", "ms": 300},
                        ],
                    },
                    headers=admin_headers,
                )
                assert save_resp.status_code == 200

                results: dict[str, dict] = {}

                def _call_controls():
                    r1 = client.post(
                        "/api/plugins/ext/stackchan/control/move-head",
                        json={"pan": 25, "tilt": 10, "speed": 0.6},
                        headers=admin_headers,
                    )
                    results["move"] = r1.json()
                    r2 = client.post(
                        "/api/plugins/ext/stackchan/control/led/run",
                        json={"name": "cyan_pulse"},
                        headers=admin_headers,
                    )
                    results["led"] = r2.json()
                    r3 = client.post(
                        "/api/plugins/ext/stackchan/control/text",
                        json={"text": "早安！", "duration_ms": 5000},
                        headers=admin_headers,
                    )
                    results["text"] = r3.json()
                    r4 = client.post(
                        "/api/plugins/ext/stackchan/control/take-photo",
                        json={"resolution": "qvga", "quality": 70},
                        headers=admin_headers,
                    )
                    results["photo"] = r4.json()

                t = threading.Thread(target=_call_controls, daemon=True)
                t.start()

                cmd1 = ws.receive_json()
                assert cmd1["type"] == "cmd" and cmd1["action"] == "move_head"
                assert cmd1["params"]["pan"] == 25.0 and cmd1["params"]["tilt"] == 10.0
                ws.send_json({"type": "ack", "id": cmd1["id"], "status": "executed", "state": {"pan": 25, "tilt": 10}})

                cmd2 = ws.receive_json()
                assert cmd2["type"] == "cmd" and cmd2["action"] == "run_led_script"
                assert cmd2["params"]["name"] == "cyan_pulse"
                assert len(cmd2["params"]["steps"]) == 2
                assert len(cmd2["params"]["steps"][0]["colors"]) == LED_COUNT
                ws.send_json({"type": "ack", "id": cmd2["id"], "status": "executed", "state": {"led_script": "cyan_pulse"}})

                cmd3 = ws.receive_json()
                assert cmd3["type"] == "cmd" and cmd3["action"] == "show_text"
                assert cmd3["params"]["text"] == "早安！"
                ws.send_json({"type": "ack", "id": cmd3["id"], "status": "executed"})

                cmd4 = ws.receive_json()
                assert cmd4["type"] == "cmd" and cmd4["action"] == "take_photo"
                assert cmd4["params"]["resolution"] == "qvga"
                fake_jpg = b"\xff\xd8\xff\xe0MOCK_STACKCHAN_JPEG\xff\xd9"
                ws.send_json({
                    "type": "photo_chunk",
                    "id": cmd4["id"],
                    "seq": 0,
                    "total": 2,
                    "width": 320,
                    "height": 240,
                    "mime": "image/jpeg",
                    "data": base64.b64encode(fake_jpg[:10]).decode("ascii"),
                })
                ws.send_json({
                    "type": "photo_chunk",
                    "id": cmd4["id"],
                    "seq": 1,
                    "total": 2,
                    "width": 320,
                    "height": 240,
                    "mime": "image/jpeg",
                    "data": base64.b64encode(fake_jpg[10:]).decode("ascii"),
                })
                ws.send_json({"type": "ack", "id": cmd4["id"], "status": "executed"})

                t.join(timeout=5)
                assert results["move"]["status"] == "executed"
                assert results["led"]["status"] == "executed"
                assert results["text"]["status"] == "executed"
                assert results["photo"]["status"] == "executed"
                assert results["photo"]["width"] == 320
                assert results["photo"]["bytes"] == len(fake_jpg)
                assert results["photo"]["data_url"].startswith("data:image/jpeg;base64,")

                latest = client.get("/api/plugins/ext/stackchan/photo/latest", headers=admin_headers).json()
                assert latest["has_photo"] is True
                assert latest["bytes"] == len(fake_jpg)

                # 查询状态包含遥测、事件与脚本
                st_resp = client.get("/api/plugins/ext/stackchan/status", headers=admin_headers).json()
                assert st_resp["online"] is True
                assert st_resp["primary_device"]["transport"] == "ble_relay"
                assert st_resp["primary_device"]["telemetry"]["battery_pct"] == 88
                assert st_resp["primary_device"]["telemetry"]["power_mode"] == "active"
                assert st_resp["primary_device"]["telemetry"]["pan"] == 25
                assert any(ev["kind"] == "touch_head" for ev in st_resp["recent_events"])

                # 吊销设备密钥后立即断开
                rev = client.delete(f"/api/plugins/ext/stackchan/devices/{dev_id}", headers=admin_headers)
                assert rev.status_code == 200

            # 吊销后无法重连
            with pytest.raises(Exception):
                with client.websocket_connect("/api/plugins/ext/stackchan/ws", headers=ws_headers):
                    pass
    finally:
        asyncio.run(pm.shutdown())


def test_stackchan_ui_bundle_and_deploy_whitelist():
    plugin_root = bundled_plugins_dir() / "stackchan"
    html_doc = build_plugin_ui_document(plugin_root / "ui", "index.html")
    assert "Content-Security-Policy" in html_doc
    assert "StackChan 实时 3D 视图" in html_doc
    assert "face-canvas" in html_doc

    repo_root = Path(__file__).resolve().parents[1]
    for path in plugin_root.rglob("*"):
        if path.is_file() and "__pycache__" not in path.parts:
            rel = path.relative_to(repo_root).as_posix()
            assert deploy_managed(rel), f"发布白名单遗漏内置插件文件: {rel}"
