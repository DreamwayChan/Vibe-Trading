import { beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { Home } from "@/pages/Home";
import { useDailyReviewStore } from "@/stores/dailyReview";

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    api: {
      getEtfOi: vi.fn(),
      scanMarketPick: vi.fn(),
      getSectorPick: vi.fn(),
      scanSectorPick: vi.fn(),
      getSectorWindCards: vi.fn(),
      getMonitor: vi.fn(),
      updateMonitor: vi.fn(),
      scanMonitor: vi.fn(),
      listRuns: vi.fn(),
      runMonitorDailyClose: vi.fn(),
    },
  };
});

vi.mock("@/lib/dataClient", async () => {
  const actual = await vi.importActual<typeof import("@/lib/dataClient")>("@/lib/dataClient");
  return {
    ...actual,
    dataApi: {
      getOverview: vi.fn(),
      getIngestStatus: vi.fn(),
      startIngest: vi.fn(),
      getIngestJob: vi.fn(),
      cancelIngest: vi.fn(),
    },
  };
});

import { api } from "@/lib/api";
import { dataApi, type Freshness, type IngestJob } from "@/lib/dataClient";

function makeFreshness(
  name: string,
  label: string,
  status: Freshness["status"],
  dateMax = "2026-12-18",
  symbols: number | null = 5300,
): Freshness {
  return {
    name,
    label,
    category: "bars",
    status,
    rows: status === "empty" ? 0 : 10000,
    symbols,
    date_min: "2024-01-02",
    date_max: status === "empty" ? null : dateMax,
    lag_days: status === "ok" ? 0 : 1,
    files: 1,
    bytes: 1024,
    last_write: "2026-12-18T16:00:00",
    last_source: "tushare",
    consumers: [],
    retention_days: 3650,
    sla_minutes: 60,
    dirty: false,
  };
}

function makeJob(dataset: string, status: IngestJob["status"], rows = 120, id = `job-${dataset}`): IngestJob {
  return {
    id,
    dataset,
    params: {},
    status,
    message: status === "done" ? "done" : "syncing",
    progress: status === "done" ? 1 : 0.4,
    queued_at: "2026-12-18T16:30:00",
    started_at: "2026-12-18T16:30:01",
    finished_at: status === "done" ? "2026-12-18T16:30:05" : null,
    seconds: 4,
    report: {
      dataset,
      rows,
      sessions: 1,
      symbols: 5300,
      source: "tushare",
      start: "2026-12-18",
      end: "2026-12-18",
      skipped: 0,
      notes: [],
    },
    error: null,
    cursor: null,
    rows,
    done: 1,
    total: 1,
  };
}

describe("Home page & One-Click Daily Review", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useDailyReviewStore.getState().resetReview();
    useDailyReviewStore.setState({
      timingConfig: { networkCooldownMs: 0, pollIntervalMs: 5 },
    });
  });

  it("renders concise core workflow modules, toolbox links, and the 5-step one-click review card", () => {
    render(
      <MemoryRouter>
        <Home />
      </MemoryRouter>,
    );

    expect(screen.getByTestId("one-click-review-card")).toBeInTheDocument();
    expect(screen.getByTestId("btn-one-click-review")).toBeInTheDocument();

    // All 5 sequential review steps are displayed
    expect(screen.getByTestId("review-step-dataCenter")).toHaveAttribute("data-status", "pending");
    expect(screen.getByTestId("review-step-capitalFlow")).toHaveAttribute("data-status", "pending");
    expect(screen.getByTestId("review-step-marketPick")).toHaveAttribute("data-status", "pending");
    expect(screen.getByTestId("review-step-sectorPick")).toHaveAttribute("data-status", "pending");
    expect(screen.getByTestId("review-step-monitorBatch")).toHaveAttribute("data-status", "pending");

    // Key module navigation links exist
    const hrefs = screen.getAllByRole("link").map((el) => el.getAttribute("href"));
    expect(hrefs).toContain("/data-center");
    expect(hrefs).toContain("/capital-flow");
    expect(hrefs).toContain("/market-pick");
    expect(hrefs).toContain("/sector-pick");
    expect(hrefs).toContain("/monitor");
    expect(hrefs).toContain("/agent");
    expect(hrefs).toContain("/alpha-zoo");
    expect(hrefs).toContain("/reports");
    expect(hrefs).toContain("/tables");
    expect(hrefs).toContain("/correlation");
    expect(hrefs).toContain("/runtime");
  });

  it("executes all 5 one-click review steps sequentially with rate-limit safeguards and local market-pick scan", async () => {
    const callOrder: string[] = [];

    vi.mocked(dataApi.getOverview).mockImplementation(async () => {
      callOrder.push("1:data:overview");
      return {
        as_of: { date: "2026-12-18", settled: true, live: false, reason: "settled" },
        generated_at: "2026-12-18T16:30:00",
        strict: false,
        lake: { root: "/lake", files: 10, bytes: 102400, exists: true },
        counts: { declared: 8, with_data: 6, empty: 2, total_rows: 100000 },
        calendar: { source: "akshare", available: true },
        quota: { tokens: 1, endpoints: [], note: "" },
        freshness: [
          // calendar is already fresh -> should be skipped to save requests
          makeFreshness("calendar", "交易日历", "ok", "2026-12-31", 1),
          // bars_daily lags -> must be pulled incrementally with bounded workers
          makeFreshness("bars_daily", "日线行情", "lag", "2026-12-17", 5300),
          // tradability & market_breadth must rebuild because bars_daily updates
          makeFreshness("tradability", "可交易性面板", "ok", "2026-12-18", 5300),
          makeFreshness("market_breadth", "情绪周期", "lag", "2026-12-17", 1),
          // dragon_tiger is already ok for 2026-12-18 -> skipped!
          makeFreshness("dragon_tiger", "龙虎榜", "ok", "2026-12-18", 65),
          // hot_rank lags -> pulled
          makeFreshness("hot_rank", "人气热榜", "pending", "2026-12-17", 100),
          // intraday & tick_agg exist in registry but must NEVER be batch-pulled here
          makeFreshness("bars_intraday", "分钟线", "empty"),
          makeFreshness("tick_agg", "逐笔聚合", "empty"),
        ],
        alerts: [],
      };
    });

    vi.mocked(dataApi.getIngestStatus).mockResolvedValue({
      active: [],
      jobs: [],
      datasets: [
        { name: "calendar", label: "交易日历", category: "reference", ingest: "cal", runnable: true, reason: "", params: [], sla_minutes: 43200, sources: [] },
        { name: "bars_daily", label: "日线行情", category: "bars", ingest: "bars", runnable: true, reason: "", params: ["workers"], sla_minutes: 40, sources: [] },
        { name: "tradability", label: "可交易性面板", category: "reference", ingest: "trad", runnable: true, reason: "", params: [], sla_minutes: 60, sources: [] },
        { name: "market_breadth", label: "情绪周期", category: "market", ingest: "mb", runnable: true, reason: "", params: [], sla_minutes: 60, sources: [] },
        { name: "dragon_tiger", label: "龙虎榜", category: "capital", ingest: "dt", runnable: true, reason: "", params: [], sla_minutes: 180, sources: [] },
        { name: "hot_rank", label: "人气热榜", category: "market", ingest: "hr", runnable: true, reason: "", params: [], sla_minutes: 60, sources: [] },
        { name: "bars_intraday", label: "分钟线", category: "bars", ingest: "intra", runnable: true, reason: "", params: [], sla_minutes: 60, sources: [] },
        { name: "tick_agg", label: "逐笔聚合", category: "bars", ingest: "tick", runnable: true, reason: "", params: [], sla_minutes: 180, sources: [] },
      ],
    });

    // Simulate bars_daily returning "running" first so job polling is exercised
    vi.mocked(dataApi.startIngest).mockImplementation(async (req) => {
      callOrder.push(`1:data:ingest:${req.dataset}`);
      if (req.dataset === "bars_daily") {
        return makeJob("bars_daily", "running", 0, "job-bars");
      }
      return makeJob(req.dataset, "done", 100);
    });

    vi.mocked(dataApi.getIngestJob).mockImplementation(async (id) => {
      callOrder.push(`1:data:poll:${id}`);
      return makeJob("bars_daily", "done", 5320, id);
    });

    // Step 2: Capital Flow
    vi.mocked(api.getEtfOi).mockImplementation(async () => {
      callOrder.push("2:capital:getEtfOi");
      return {
        as_of: "2026-12-18",
        built_at: "2026-12-18T16:31:00",
        window: 120,
        points: [],
        funds: [],
        stats: {
          oi_pct: 4.12,
          oi_change_bp: 3.5,
          aum: 9500e8,
          aum_change: 42e8,
          net_flow: 38.5e8,
          flow_5d: 80e8,
          flow_20d: 150e8,
          flow_window: 300e8,
          flow_5d_bp: 5,
          flow_20d_bp: 12,
          flow_z: 1.4,
          inflow_streak: 3,
          oi_percentile: 88,
          regime: "inflow",
          score: 72,
          observed_days: 120,
          flow_days: 120,
        },
        mcap: {
          date: "2026-12-18",
          weights_date: "2026-12-01",
          index_close: 3980,
          per_point: null,
          total: 230000e8,
          mode: "circ_mv",
          total_circ_mv: 230000e8,
          total_weight_implied: null,
          constituents: 300,
          covered: 300,
        },
        methodology: {},
        warnings: [],
        provisional: false,
        universe_size: 8,
        cached: false,
        stale: false,
      };
    });

    // Step 3: Market Pick (local scan ONLY — no refresh_lists)
    vi.mocked(api.scanMarketPick).mockImplementation(async () => {
      callOrder.push("3:marketPick:scan");
      return {
        cached: false,
        result: {
          as_of: "2026-12-18",
          scanned_at: "2026-12-18T16:31:10",
          stance: "full",
          reason: "强势共振",
          recommended_bk: "BK1036",
          unique_symbols: 5100,
          ohlcv_ok: 5100,
          fetch_error_count: 0,
          bars_source: "lake",
          boards: [
            {
              bk: "BK1036",
              name: "半导体",
              board_type: "industry",
              classified: 120,
              universe_size: 125,
              rank: 1,
              rs_share: 0.62,
              knife_share: 0.05,
              ret_20d: 0.08,
            },
          ],
        },
      };
    });

    // Step 4: Sector Pick scan + Wind scan
    vi.mocked(api.getSectorPick).mockResolvedValue({
      enabled_keys: ["semi", "copper"],
      catalog: [
        {
          key: "semi",
          name: "半导体设备",
          panel: "industry",
          confirm_ids: [],
          use_max_veto: false,
          run_id: "run_semi",
          prop_file: "prop_semi.md",
          variant: "f0",
        },
        {
          key: "copper",
          name: "金属铜",
          panel: "industry",
          confirm_ids: [],
          use_max_veto: false,
          run_id: "run_copper",
          prop_file: "prop_copper.md",
          variant: "f0",
        },
      ],
      result: null,
    });

    vi.mocked(api.scanSectorPick).mockImplementation(async () => {
      callOrder.push("4a:sectorPick:scan");
      return {
        enabled_keys: ["semi", "copper"],
        catalog: [],
        result: {
          as_of: "2026-12-18",
          scanned_at: "2026-12-18T16:31:20",
          recommended_key: "semi",
          stance: "full",
          reason: "ThemeLock locked",
          sectors: [
            {
              key: "semi",
              name: "半导体设备",
              panel: "industry",
              run_id: "run_semi",
              variant: "f0",
              rank: 1,
            },
          ],
          holdings: [],
          ops: { entered: [], exited: [], held: [] },
        },
      };
    });

    vi.mocked(api.getSectorWindCards).mockImplementation(async () => {
      callOrder.push("4b:sectorPick:wind");
      return {
        as_of: "2026-12-18",
        sectors: [
          { sector: "semi", sector_name: "半导体设备", wind: { state: "main", score: 0.82 }, cards: [] },
          { sector: "copper", sector_name: "金属铜", wind: { state: "divergence", score: 0.41 }, cards: [] },
        ],
      };
    });

    // Step 5: Monitor scan all backtests + daily-close review all backtests
    vi.mocked(api.getMonitor).mockResolvedValue({
      symbols: ["688012.SH"],
      strategy: { type: "run_dir", run_id: "run_alpha_1" },
      suggestions: [],
      holdings: [],
      ops: { entered: [], exited: [], held: [] },
    });

    vi.mocked(api.listRuns).mockImplementation(async () => {
      callOrder.push("5:monitor:listRuns");
      return [
        { run_id: "run_alpha_1", title: "半导体动量策略", status: "success", has_signal_engine: true, archived: false },
        { run_id: "run_alpha_2", title: "高股息红利波段", status: "success", has_signal_engine: true, archived: false },
        { run_id: "run_archived", title: "旧归档策略", status: "success", has_signal_engine: true, archived: true },
        { run_id: "run_chat_only", title: "纯对话会话", status: "success", has_signal_engine: false, archived: false },
      ];
    });

    vi.mocked(api.runMonitorDailyClose).mockImplementation(async (body) => {
      callOrder.push(`5:monitor:dailyClose:${body?.run_id}`);
      const rid = body?.run_id || "run_alpha_1";
      const board = {
        symbols: ["688012.SH"],
        strategy: { type: "run_dir" as const, run_id: rid },
        tradable: true,
        suggestions: [],
        holdings: [{ symbol: "688012.SH", weight: 0.2, action: "enter", price: 158.0, data_as_of: "2026-12-18" }],
        ops: { entered: ["688012.SH"], exited: [], held: [] },
      };
      return {
        routine: {
          as_of: "2026-12-18",
          run_id: rid,
          steps: [],
          tradable: true,
          holdings_count: 1,
          ops: { entered: ["688012.SH"], exited: [], held: [] },
          conviction: { headline: "焦点", focus_symbols: ["688012.SH"], items: [] },
          trade_plan: {
            as_of: "2026-12-18",
            exec_session: "2026-12-21",
            total_capital: 200000,
            available_cash: 200000,
            held_count: 0,
            max_positions: 3,
            open_slots: 3,
            position_actions: [],
            entry_plans: [
              {
                symbol: "688012.SH",
                action: "buy_focus",
                title: "焦点计划买点",
                broker_tip: "分批低吸",
              },
            ],
            summary_note: "明日关注 688012.SH",
          },
          paper_book: { as_of: "2026-12-18", nav: 1025000, fill_count: 1 },
          digest_markdown: `### ${rid} 盘后复盘简报`,
        },
        board,
        scanned_board: board,
      };
    });

    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/"]}>
        <Routes>
          <Route path="/" element={<Home />} />
          <Route path="/monitor" element={<div data-testid="monitor-route">Monitor Page</div>} />
        </Routes>
      </MemoryRouter>,
    );

    await user.click(screen.getByTestId("btn-one-click-review"));

    await waitFor(() => {
      expect(screen.getByTestId("review-step-dataCenter")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-capitalFlow")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-marketPick")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-sectorPick")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-monitorBatch")).toHaveAttribute("data-status", "done");
    });

    // Verify strict step ordering and dataset filtering
    expect(callOrder).toEqual([
      "1:data:overview",
      "1:data:ingest:bars_daily",
      "1:data:poll:job-bars",
      "1:data:ingest:tradability",
      "1:data:ingest:market_breadth",
      "1:data:ingest:hot_rank",
      "2:capital:getEtfOi",
      "3:marketPick:scan",
      "4a:sectorPick:scan",
      "4b:sectorPick:wind",
      "5:monitor:listRuns",
      "5:monitor:dailyClose:run_alpha_1",
      "5:monitor:dailyClose:run_alpha_2",
    ]);

    // Step 1 rate-limit safeguard checks: bounded workers=4 on bars_daily, skipped fresh calendar & dragon_tiger, never pulled bars_intraday/tick_agg
    expect(dataApi.startIngest).toHaveBeenCalledWith({ dataset: "bars_daily", workers: 4 });
    expect(dataApi.startIngest).not.toHaveBeenCalledWith(expect.objectContaining({ dataset: "calendar" }));
    expect(dataApi.startIngest).not.toHaveBeenCalledWith(expect.objectContaining({ dataset: "dragon_tiger" }));
    expect(dataApi.startIngest).not.toHaveBeenCalledWith(expect.objectContaining({ dataset: "bars_intraday" }));
    expect(dataApi.startIngest).not.toHaveBeenCalledWith(expect.objectContaining({ dataset: "tick_agg" }));

    // Step 2: refresh=true on Capital Flow
    expect(api.getEtfOi).toHaveBeenCalledWith({
      window: 120,
      mcap_mode: "circ_mv",
      refresh: true,
    });

    // Step 3: Market Pick uses local scan ({ force: true }), NOT refresh_lists
    expect(api.scanMarketPick).toHaveBeenCalledTimes(1);
    expect(api.scanMarketPick).toHaveBeenCalledWith({ force: true });
    expect(vi.mocked(api.scanMarketPick).mock.calls[0][0]).not.toHaveProperty("refresh_lists");

    // Step 4: Both Sector Pick scan and Wind scan executed
    expect(api.scanSectorPick).toHaveBeenCalledWith({ enabled_keys: ["semi", "copper"] });
    expect(api.getSectorWindCards).toHaveBeenCalledWith(["semi", "copper"]);

    // Step 5: Only non-archived runs with signal_engine were scanned & reviewed, and BatchReviewPanel rendered
    expect(api.runMonitorDailyClose).toHaveBeenCalledTimes(2);
    expect(screen.getByTestId("batch-review-panel")).toBeInTheDocument();
    expect(screen.getByTestId("batch-review-row-run_alpha_1")).toBeInTheDocument();
    expect(screen.getByTestId("batch-review-row-run_alpha_2")).toBeInTheDocument();
  });

  it("halts downstream steps on hard failure and resumes only incomplete steps when retried", async () => {
    vi.mocked(dataApi.getOverview).mockResolvedValue({
      as_of: { date: "2026-12-18", settled: true, live: false, reason: "settled" },
      generated_at: "2026-12-18T16:30:00",
      strict: false,
      lake: { root: "/lake", files: 10, bytes: 102400, exists: true },
      counts: { declared: 6, with_data: 6, empty: 0, total_rows: 100000 },
      calendar: { source: "akshare", available: true },
      quota: { tokens: 1, endpoints: [], note: "" },
      freshness: [
        makeFreshness("calendar", "交易日历", "ok", "2026-12-31", 1),
        makeFreshness("bars_daily", "日线行情", "ok", "2026-12-18", 5300),
        makeFreshness("tradability", "可交易性面板", "ok", "2026-12-18", 5300),
        makeFreshness("market_breadth", "情绪周期", "ok", "2026-12-18", 1),
        makeFreshness("dragon_tiger", "龙虎榜", "ok", "2026-12-18", 50),
        makeFreshness("hot_rank", "人气热榜", "ok", "2026-12-18", 100),
      ],
      alerts: [],
    });
    vi.mocked(dataApi.getIngestStatus).mockResolvedValue({ active: [], jobs: [], datasets: [] });

    // First attempt: Step 2 fails
    vi.mocked(api.getEtfOi).mockRejectedValueOnce(new Error("ETF upstream timeout"));

    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <Home />
      </MemoryRouter>,
    );

    await user.click(screen.getByTestId("btn-one-click-review"));

    await waitFor(() => {
      expect(screen.getByTestId("review-step-dataCenter")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-capitalFlow")).toHaveAttribute("data-status", "error");
      expect(screen.getByTestId("review-step-marketPick")).toHaveAttribute("data-status", "pending");
    });

    // Downstream Step 3 did not run while Step 2 failed
    expect(api.scanMarketPick).not.toHaveBeenCalled();

    // Prepare remaining mocks for retry
    vi.mocked(api.getEtfOi).mockResolvedValueOnce({
      as_of: "2026-12-18",
      built_at: "2026-12-18T16:32:00",
      window: 120,
      points: [],
      funds: [],
      stats: {
        oi_pct: 4.1,
        oi_change_bp: 1,
        aum: 9000e8,
        aum_change: 10e8,
        net_flow: 12e8,
        flow_5d: 20e8,
        flow_20d: 40e8,
        flow_window: 80e8,
        flow_5d_bp: 1,
        flow_20d_bp: 2,
        flow_z: 0.5,
        inflow_streak: 1,
        oi_percentile: 60,
        regime: "inflow",
        score: 65,
        observed_days: 120,
        flow_days: 120,
      },
      mcap: {
        date: "2026-12-18",
        weights_date: "2026-12-01",
        index_close: 3980,
        per_point: null,
        total: 230000e8,
        mode: "circ_mv",
        total_circ_mv: 230000e8,
        total_weight_implied: null,
        constituents: 300,
        covered: 300,
      },
      methodology: {},
      warnings: [],
      provisional: false,
      universe_size: 8,
      cached: false,
      stale: false,
    });
    vi.mocked(api.scanMarketPick).mockResolvedValueOnce({ cached: false, result: { as_of: "2026-12-18", scanned_at: "now", stance: "none", reason: "", unique_symbols: 10, ohlcv_ok: 10, fetch_error_count: 0, boards: [] } });
    vi.mocked(api.getSectorPick).mockResolvedValueOnce({ enabled_keys: ["semi"], catalog: [], result: null });
    vi.mocked(api.scanSectorPick).mockResolvedValueOnce({ enabled_keys: ["semi"], catalog: [], result: null });
    vi.mocked(api.getSectorWindCards).mockResolvedValueOnce({ as_of: "2026-12-18", sectors: [] });
    vi.mocked(api.getMonitor).mockResolvedValueOnce({ symbols: [], strategy: { type: "run_dir", run_id: null }, suggestions: [], holdings: [], ops: { entered: [], exited: [], held: [] } });
    vi.mocked(api.listRuns).mockResolvedValueOnce([]);

    const overviewCallsBeforeRetry = vi.mocked(dataApi.getOverview).mock.calls.length;
    await user.click(screen.getByTestId("btn-one-click-review-retry"));

    await waitFor(() => {
      expect(screen.getByTestId("review-step-capitalFlow")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-marketPick")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-sectorPick")).toHaveAttribute("data-status", "done");
      expect(screen.getByTestId("review-step-monitorBatch")).toHaveAttribute("data-status", "done");
    });

    // Step 1 was already done, so resume did NOT re-run Data Center calls
    expect(vi.mocked(dataApi.getOverview).mock.calls.length).toBe(overviewCallsBeforeRetry);
  });
});
