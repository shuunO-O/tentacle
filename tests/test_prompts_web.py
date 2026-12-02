"""系统提示词文件查看/编辑与区块顺序调整测试。"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from agent.prompt import DEFAULT_SECTION_ORDER, SystemPromptBuilder
from web.adapter import ConnectionManager
from web.server import create_app
from web.settings import WebSettings


def _make_client(tmp_path):
    prompt_dir = tmp_path / "prompt"
    skills_dir = tmp_path / "skills"
    preview_dir = tmp_path / "tmp"
    prompt_dir.mkdir(parents=True, exist_ok=True)
    skills_dir.mkdir(parents=True, exist_ok=True)
    (prompt_dir / "soul.md").write_text("我是伴侣 {{agent_name}}\n", encoding="utf-8")
    (prompt_dir / "guild.md").write_text("<examples>\n默认示例\n</examples>\n", encoding="utf-8")

    builder = SystemPromptBuilder(
        prompt_dir=str(prompt_dir),
        skills_dir=str(skills_dir),
        preview_dir=str(preview_dir),
        manager=SimpleNamespace(snapshot=lambda: {"app": {"user_name": "小王", "agent_name": "小触"}}),
    )
    settings = WebSettings(str(tmp_path / "webui_settings.json"))
    app = create_app(
        ConnectionManager(),
        SimpleNamespace(get_terminal_history=lambda since=0: [], get_usage_stats=lambda: {}, chat_state=None),
        SimpleNamespace(_system_prompt_builder=builder),
        None,
        None,
        SimpleNamespace(db_path=tmp_path / "chronicle.db", get_active_session=lambda: None, get_recent_rounds=lambda *a: []),
        settings,
        SimpleNamespace(),
    )
    return TestClient(app), builder, prompt_dir


def test_prompts_api_crud_order_and_preview(tmp_path):
    client, builder, prompt_dir = _make_client(tmp_path)

    # 1. 读取初始状态
    resp = client.get("/api/prompts")
    assert resp.status_code == 200
    data = resp.json()
    assert data["order"] == list(DEFAULT_SECTION_ORDER)
    assert len(data["sections"]) == len(DEFAULT_SECTION_ORDER)

    # 2. 修改 soul.md
    upd = client.put("/api/prompts/sections/soul", json={"content": "新灵魂 {{agent_name}}"})
    assert upd.status_code == 200
    assert (prompt_dir / "soul.md").read_text(encoding="utf-8") == "新灵魂 {{agent_name}}"

    # 只读区块拒绝编辑
    bad = client.put("/api/prompts/sections/available_skills", json={"content": "hack"})
    assert bad.status_code == 400

    # 3. 调整顺序并校验预览顺序生效
    new_order = ["guild", "soul", "master", "memory", "situation", "available_skills"]
    ord_resp = client.put("/api/prompts/order", json={"order": new_order})
    assert ord_resp.status_code == 200
    assert builder.get_section_order() == new_order

    prev = client.get("/api/prompts/preview")
    assert prev.status_code == 200
    preview_text = prev.json()["content"]
    assert preview_text.index("<guild>") < preview_text.index("<soul>")
    assert "新灵魂 小触" in preview_text

    # 非法顺序被拒绝
    bad_ord = client.put("/api/prompts/order", json={"order": ["soul", "guild"]})
    assert bad_ord.status_code == 422
