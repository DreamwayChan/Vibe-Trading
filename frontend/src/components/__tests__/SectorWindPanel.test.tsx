import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { SectorWindPanel } from "@/components/SectorWindPanel";

vi.mock("@/lib/api", () => ({
  api: { getSectorWindCards: vi.fn() },
}));

import { api } from "@/lib/api";

describe("SectorWindPanel", () => {
  beforeEach(() => vi.clearAllMocks());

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
});
