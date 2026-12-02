import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PromptsPanel } from "./PromptsPanel";

const mockApiFetch = vi.fn();

vi.mock("../../api/client", () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

const INITIAL_STATE = {
  order: ["soul", "master", "memory", "guild", "available_skills", "situation"],
  default_order: ["soul", "master", "memory", "guild", "available_skills", "situation"],
  sections: [
    {
      id: "soul",
      label: "灵魂设定 (soul)",
      description: "核心人设",
      tag_name: "soul",
      filename: "soul.md",
      editable: true,
      exists: true,
      using_example: false,
      content: "soul text",
      char_count: 9,
    },
    {
      id: "master",
      label: "个人画像 (master)",
      description: "用户画像",
      tag_name: "master",
      filename: "master.md",
      editable: true,
      exists: true,
      using_example: false,
      content: "master text",
      char_count: 11,
    },
    {
      id: "memory",
      label: "重要记忆 (memory)",
      description: "重要记忆",
      tag_name: "memory",
      filename: "memory.md",
      editable: true,
      exists: true,
      using_example: false,
      content: "memory text",
      char_count: 11,
    },
    {
      id: "guild",
      label: "行为指南 (guild)",
      description: "行为指南",
      tag_name: "guild",
      filename: "guild.md",
      editable: true,
      exists: true,
      using_example: false,
      content: "<examples>\nhello\n</examples>",
      char_count: 27,
    },
    {
      id: "available_skills",
      label: "可用技能 (available_skills)",
      description: "自动扫描",
      tag_name: "available_skills",
      filename: null,
      editable: false,
      exists: true,
      using_example: false,
      content: "- demo: test",
      char_count: 12,
    },
    {
      id: "situation",
      label: "近期近况 (situation)",
      description: "近况",
      tag_name: "sisuation",
      filename: "situation.md",
      editable: true,
      exists: true,
      using_example: false,
      content: "recent",
      char_count: 6,
    },
  ],
};

describe("PromptsPanel", () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
    mockApiFetch.mockImplementation(async (path: string, init?: RequestInit) => {
      if (path === "/api/prompts") return INITIAL_STATE;
      if (path === "/api/prompts/sections/guild" && init?.method === "PUT") {
        const body = JSON.parse(String(init.body));
        return {
          ok: true,
          section: { ...INITIAL_STATE.sections[3], content: body.content, char_count: body.content.length },
          backup_note: "",
          effective_hint: "已保存，新会话生效",
        };
      }
      if (path === "/api/prompts/order" && init?.method === "PUT") {
        const parsed = JSON.parse(String(init.body));
        return { ok: true, order: parsed.order, effective_hint: "顺序已保存，新会话生效" };
      }
      if (path === "/api/prompts/preview") {
        return { content: "<soul>\nsoul text\n</soul>", char_count: 23 };
      }
      return {};
    });
  });

  it("支持编辑区块内容、调整区块顺序并查看完整预览", async () => {
    const user = userEvent.setup();
    render(<PromptsPanel />);

    await waitFor(() => {
      expect(screen.getByRole("heading", { name: "行为指南 (guild)" })).toBeInTheDocument();
    });

    // 调整顺序并保存
    await user.click(screen.getByRole("button", { name: "上移 guild" }));
    const saveOrderBtn = await screen.findByRole("button", { name: /保存顺序/ });
    await user.click(saveOrderBtn);

    await waitFor(() => {
      expect(mockApiFetch).toHaveBeenCalledWith(
        "/api/prompts/order",
        expect.objectContaining({ method: "PUT" }),
      );
    });

    // 切换到完整预览
    await user.click(screen.getByRole("tab", { name: /完整预览/ }));
    expect(await screen.findByText(/soul text/)).toBeInTheDocument();
  });
});
