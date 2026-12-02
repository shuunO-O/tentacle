import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { StatusPanel } from "./StatusPanel";

const mockApiFetch = vi.fn();

vi.mock("../../api/client", () => ({
  apiFetch: (...args: unknown[]) => mockApiFetch(...args),
}));

vi.mock("../../api/ws", () => ({
  wsClient: {
    on: () => () => {},
  },
}));

describe("StatusPanel", () => {
  beforeEach(() => {
    mockApiFetch.mockReset();
    mockApiFetch.mockImplementation(async (path: string) => {
      if (path === "/api/status") {
        return {
          agent_name: "Tentacle",
          connections: 1,
          tokens: { accumulated: 12345 },
          session: { session_id: "sess-1", start_time: 1700000000 },
          usage: {
            last: {
              prompt_tokens: 37229,
              cached_tokens: 18614,
              cache_hit_rate: 50,
            },
            total: {
              prompt_tokens: 494290,
              completion_tokens: 12300,
              total_tokens: 506590,
              cached_tokens: 200000,
            },
          },
          db: { rounds: 42 },
          time: 1700000100,
        };
      }
      return { available: false };
    });
  });

  it("结构化解析并展示运行态用量摘要，不再直接输出原始 JSON", async () => {
    render(<StatusPanel />);

    await waitFor(() => {
      expect(screen.getByText("运行态用量摘要")).toBeInTheDocument();
    });

    expect(screen.getByText("最近一次请求")).toBeInTheDocument();
    expect(screen.getByText("缓存命中率 50%")).toBeInTheDocument();
    expect(screen.getByText("37,229")).toBeInTheDocument();
    expect(screen.getByText("本次启动累计")).toBeInTheDocument();
    expect(screen.getByText("总计 506,590")).toBeInTheDocument();
    expect(screen.getByText("494,290")).toBeInTheDocument();
    expect(screen.queryByText(/"prompt_tokens"/)).not.toBeInTheDocument();
  });
});
