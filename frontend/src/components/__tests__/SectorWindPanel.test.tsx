import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SectorWindPanel } from "@/components/SectorWindPanel";

vi.mock("@/lib/api", () => ({
  api: {
    getSectorWindCards: vi.fn(),
    listSectorWindHistory: vi.fn(),
    getSectorWindHistoryDay: vi.fn(),
  },
}));

import { api } from "@/lib/api";

describe("SectorWindPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(api.listSectorWindHistory).mockResolvedValue([]);
    vi.mocked(api.getSectorWindHistoryDay).mockResolvedValue({
      as_of: "",
      sectors: [],
      history: [],
    });
  });

  it("renders wind state and factor cards after a scan", async () => {
    vi.mocked(api.getSectorWindCards).mockResolvedValue({
      sectors: [
        {
          sector: "robot",
          wind: {
            state: "main",
            score: 1.23,
            actionable: true,
            validation: { n: 100, ic: 0.08, top_mean: 0.01, top_hit: 0.6, passed: true },
            spatial_leader: { symbol: "002747.SZ", max_streak: 4, anchor_state: "strong_leader" },
            leader_hierarchy: { core_army: [{ symbol: "300124.SZ", role: "core_army" }] },
          },
          cards: [
            {
              sector: "robot",
              factor: "gtja191_124",
              entry: "",
              horizon_days: 5,
              shrunk_ic: 0.05,
              ic_in: 0.06,
              ic_out: 0.04,
              t_out: 2.1,
              applies_when: { wind_states: ["launch", "main"] },
              retire_when: { rolling_ic_window: 20, rolling_ic_below: 0, wind_states: ["fade", "dormant"] },
            },
          ],
        },
        { sector: "copper", status: "no_data", cards: [] },
      ],
    });
    render(<SectorWindPanel keys={["robot", "copper"]} />);
    await userEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(screen.getByText("gtja191_124")).toBeInTheDocument());
    expect(api.getSectorWindCards).toHaveBeenCalledWith(["robot", "copper"]);
    expect(screen.getByText("robot")).toBeInTheDocument();
    expect(screen.getByText("no_data")).toBeInTheDocument();
    expect(screen.getByText("Research only")).toBeInTheDocument();
    expect(screen.getByText("Not tradable")).toBeInTheDocument();
    expect(screen.getByText(/空间龙领涨锚 002747\.SZ \(4板\)/)).toBeInTheDocument();
    expect(screen.getByText(/容量中军 300124\.SZ/)).toBeInTheDocument();
  });

  it("supports historical wind time-travel and renders 20-day wind timeline & 5d delta", async () => {
    vi.mocked(api.getSectorWindCards).mockResolvedValue({
      as_of: "2026-12-04",
      sectors: [
        {
          sector: "litho",
          sector_name: "光刻机",
          wind: {
            as_of: "2026-12-04",
            state: "launch",
            score: 0.76,
            transitions: {
              prev_5d: { date: "2026-11-27", state: "dormant", score: 0.21, score_delta: 0.55 },
            },
            timeline: [
              { date: "2026-11-27", state: "dormant", score: 0.21, ret_1d: -0.005 },
              { date: "2026-12-04", state: "launch", score: 0.76, ret_1d: 0.031 },
            ],
          },
          cards: [],
        },
      ],
      history: [
        { as_of: "2026-12-17", sector_count: 18, main_count: 2, launch_count: 1, fade_count: 3, top_sector: "硬核国产替代80" },
        { as_of: "2026-12-04", sector_count: 18, main_count: 1, launch_count: 2, fade_count: 2, top_sector: "光刻机" },
      ],
    });
    render(<SectorWindPanel keys={["litho"]} />);
    const dateInput = screen.getByLabelText("风向回溯日期");
    await userEvent.type(dateInput, "2026-12-04");
    await userEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(screen.getByText("光刻机")).toBeInTheDocument());
    expect(api.getSectorWindCards).toHaveBeenCalledWith(["litho"], "2026-12-04");
    expect(screen.getByText("截面 2026-12-04")).toBeInTheDocument();
    expect(screen.getByTestId("wind-timeline-litho")).toBeInTheDocument();
    expect(screen.getByTestId("wind-history-bar")).toBeInTheDocument();
    expect(screen.getByText(/\+0\.55/)).toBeInTheDocument();
  });

  it("shows the error when the request fails", async () => {
    vi.mocked(api.getSectorWindCards).mockRejectedValue(new Error("boom"));
    render(<SectorWindPanel />);
    await userEvent.click(screen.getByRole("button"));
    await waitFor(() => expect(screen.getByText("boom")).toBeInTheDocument());
  });

  it("hydrates latest snapshot on mount and switches snapshots without triggering a live scan", async () => {
    const historyRows = [
      { as_of: "2026-12-17", sector_count: 2, main_count: 1, launch_count: 0, fade_count: 0, top_sector: "炼焦煤" },
      { as_of: "2026-12-11", sector_count: 2, main_count: 0, launch_count: 1, fade_count: 0, top_sector: "食品饮料" },
    ];
    vi.mocked(api.getSectorWindHistoryDay).mockImplementation(async (asOf: string) => {
      if (asOf === "latest" || asOf === "2026-12-17") {
        return {
          as_of: "2026-12-17",
          cached: true,
          sectors: [
            {
              sector: "coking",
              sector_name: "炼焦煤",
              wind: { as_of: "2026-12-17", state: "main", score: 1.29 },
              cards: [],
            },
          ],
          history: historyRows,
        };
      }
      return {
        as_of: "2026-12-11",
        cached: true,
        sectors: [
          {
            sector: "food",
            sector_name: "食品饮料",
            wind: { as_of: "2026-12-11", state: "launch", score: 0.88 },
            cards: [],
          },
        ],
        history: historyRows,
      };
    });

    render(<SectorWindPanel keys={["coking", "food"]} />);

    // Mount automatically renders the latest persisted snapshot (surviving page refresh)
    await waitFor(() => expect(screen.getByText("炼焦煤")).toBeInTheDocument());
    expect(screen.getByText("截面 2026-12-17")).toBeInTheDocument();

    const latestBtn = screen.getByRole("button", { name: "最新截面" });
    const dec17Btn = screen.getByRole("button", { name: /2026-12-17/ });
    const dec11Btn = screen.getByRole("button", { name: /2026-12-11/ });

    // Only "最新截面" is highlighted, NOT "2026-12-17" at the same time
    expect(latestBtn.className).toContain("border-primary");
    expect(dec17Btn.className).not.toContain("border-primary");

    // Switch to 2026-12-11 historical snapshot
    await userEvent.click(dec11Btn);
    await waitFor(() => expect(screen.getByText("食品饮料")).toBeInTheDocument());
    expect(screen.getByText("截面 2026-12-11")).toBeInTheDocument();
    expect(dec11Btn.className).toContain("border-primary");
    expect(latestBtn.className).not.toContain("border-primary");

    // Switch to 2026-12-17 historical snapshot
    await userEvent.click(dec17Btn);
    await waitFor(() => expect(screen.getByText("炼焦煤")).toBeInTheDocument());
    expect(dec17Btn.className).toContain("border-primary");
    expect(latestBtn.className).not.toContain("border-primary");

    // Switch from 2026-12-17 back to "最新截面": NO live wind scan should be triggered!
    await userEvent.click(latestBtn);
    expect(latestBtn.className).toContain("border-primary");
    expect(dec17Btn.className).not.toContain("border-primary");
    expect(screen.getByText("炼焦煤")).toBeInTheDocument();
    expect(api.getSectorWindCards).not.toHaveBeenCalled();
  });
});
