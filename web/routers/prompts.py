"""系统提示词文件查看/编辑与区块排序路由。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from agent.prompt import DEFAULT_SECTION_ORDER, EDITABLE_SECTIONS, SystemPromptBuilder
from web.deps import AppContext
from web.schemas import (
    PromptOrderUpdateBody,
    PromptOrderUpdateResponse,
    PromptPreviewResponse,
    PromptSectionDto,
    PromptSectionUpdateBody,
    PromptSectionUpdateResponse,
    PromptsStateResponse,
)


def _resolve_builder(ctx: AppContext) -> SystemPromptBuilder:
    builder = getattr(ctx.agent_session, "_system_prompt_builder", None)
    if isinstance(builder, SystemPromptBuilder):
        return builder
    return SystemPromptBuilder()


def _section_dto(builder: SystemPromptBuilder, section_id: str) -> PromptSectionDto:
    for item in builder.describe_sections():
        if item["id"] == section_id:
            return PromptSectionDto(**item)
    raise HTTPException(status_code=404, detail=f"未找到提示词区块: {section_id}")


def prompts_router(ctx: AppContext, auth_dep) -> APIRouter:
    router = APIRouter(prefix="/api/prompts", dependencies=[auth_dep], tags=["prompts"])

    @router.get("", response_model=PromptsStateResponse)
    async def get_prompts_state():
        builder = _resolve_builder(ctx)
        sections = builder.describe_sections()
        return PromptsStateResponse(
            order=builder.get_section_order(),
            default_order=list(DEFAULT_SECTION_ORDER),
            sections=[PromptSectionDto(**s) for s in sections],
        )

    @router.put("/sections/{section_id}", response_model=PromptSectionUpdateResponse)
    async def update_prompt_section(section_id: str, body: PromptSectionUpdateBody):
        if section_id not in EDITABLE_SECTIONS:
            raise HTTPException(status_code=400, detail=f"区块 {section_id} 不可编辑或不存在")
        builder = _resolve_builder(ctx)
        try:
            backup_note = builder.write_section_file(section_id, body.content, backup=True)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"写入提示词文件失败: {exc}") from None

        dto = _section_dto(builder, section_id)
        return PromptSectionUpdateResponse(
            ok=True,
            section=dto,
            backup_note=backup_note,
        )

    @router.put("/order", response_model=PromptOrderUpdateResponse)
    async def update_prompt_order(body: PromptOrderUpdateBody):
        builder = _resolve_builder(ctx)
        try:
            saved = builder.set_section_order(body.order)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"保存区块顺序失败: {exc}") from None

        return PromptOrderUpdateResponse(ok=True, order=saved)

    @router.get("/preview", response_model=PromptPreviewResponse)
    async def preview_system_prompt():
        builder = _resolve_builder(ctx)
        rendered = builder.preview()
        return PromptPreviewResponse(content=rendered, char_count=len(rendered))

    return router
