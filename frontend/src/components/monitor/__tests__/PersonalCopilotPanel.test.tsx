import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { PersonalCopilotPanel } from "@/components/monitor/PersonalCopilotPanel";

vi.mock("@/lib/api", () => ({
  api: {
    getMyPortfolio: vi.fn(),
    updateMyPortfolio: vi.fn(),
    requestMonitorAdvisory: vi.fn(),
    runMonitorDailyClose: vi.fn(),
  },
}));

import { api } from "@/lib/api";

describe("PersonalCopilotPanel", () => {
  beforeEach(() => {
    vi.mocked(api.getMyPortfolio).mockResolvedValue({
      total_capital: 200000,
      available_cash: null,
      effective_cash: 170000,
      max_positions: 3,
      max_stop_loss_pct: 0.1,
      risk_per_trade_pct: 0.015,
      min_trade_amount: 10000,
      min_rebalance_delta_pct: 0.03,
      positions: [{ symbol: "000001.SZ", shares: 2000, cost_price: 15.0 }],
    });
    vi.mocked(api.requestMonitorAdvisory).mockResolvedValue({
      symbol: "300750.SZ",
      as_of: "2026-02-04",
      generated_at: "2026-02-04T16:30:00Z",
      mode: "rule_fallback",
      advisory_only: true,
      verdict: "execute_plan",
      verdict_label: "共振充分 · 可按计划限价定仓执行",
      confidence_note: "五维共振 4.3/5.0 星",
      supporting_points: ["主线板块顺风", "贴近MA20低吸买点"],
      devil_advocate_risks: ["高开超3.5%勿追"],
      tomorrow_playbook: ["早盘回踩区间挂限价单"],
      narrative: "胜率与赔率匹配，严格挂止损条件单。",
      context_digest: {},
      journal_draft: {
        symbol: "300750.SZ",
        observation: "五维共振 4.3 星",
        hypothesis: "因为主线顺风，因此波段看多",
        logic: "回踩均线低吸",
        validation_plan: "计成本回测+纸面跟踪",
        invalidation: "price < 165.00",
        thesis: "电池主线低吸",
        planned_position: "200 股",
        planned_risk: "最大亏损 ¥3,000",
        invalidation_price: 165.0,
        invalidation_side: "below",
      },
      boundary_note: "仅作交易前交叉质询参考",
    });
  });

  it("renders breadth, trade plan cards, AI copilot drawer, and fills journal draft", async () => {
    const onBoardUpdated = vi.fn();
    const onFillJournalDraft = vi.fn();
    const user = userEvent.setup();

    render(
      <PersonalCopilotPanel
        runId="run_demo"
        conviction={{
          as_of: "2026-02-04",
          max_focus: 3,
          focus_symbols: ["300750.SZ"],
          stance: "actionable",
          headline: "五维共振通过：精力聚焦 Top 1 —— 300750.SZ。",
          breadth: {
            as_of: "2026-02-04",
            sample_size: 4800,
            sufficient_sample: true,
            state: "warm",
            stance_cap: "full",
            score: 0.78,
            summary: "赚钱效应偏暖：上涨占比 64% · 涨跌停 52:2",
          },
          items: [],
        }}
        tradePlan={{
          as_of: "2026-02-04",
          exec_session: "2026-02-05",
          total_capital: 200000,
          effective_cash: 170000,
          max_positions: 3,
          held_count: 1,
          slots_available: 2,
          max_stop_loss_pct: 0.1,
          risk_per_trade_pct: 0.015,
          summary_note: "聚焦 1 只高胜率共振标的",
          position_actions: [],
          entry_plans: [
            {
              symbol: "300750.SZ",
              action: "buy_focus",
              title: "共振焦点买入 · 200 股",
              ref_close: 180.0,
              planned_shares: 200,
              planned_amount: 36000,
              capital_weight: 0.18,
              ideal_buy_low: 177.3,
              ideal_buy_high: 182.7,
              chase_stop_above: 186.3,
              stop_price: 165.0,
              stop_distance_pct: 0.0833,
              target_price: 210.0,
              reward_risk_ratio: 2.0,
              max_loss_rmb: 3000,
              max_loss_capital_pct: 0.015,
              held_shares: 0,
              sellable_shares: 0,
              stars: 4.3,
              board_name: "电池",
              broker_tip: "理想挂单区间 ¥177.30~¥182.70 买入 200 股",
              reason: "主线强顺风",
              warnings: [],
            },
          ],
        }}
        onBoardUpdated={onBoardUpdated}
        onFillJournalDraft={onFillJournalDraft}
      />,
    );

    expect(screen.getByText("赚钱效应偏暖")).toBeInTheDocument();
    expect(screen.getByText("300750.SZ")).toBeInTheDocument();
    expect(screen.getByText("共振焦点买入 · 200 股")).toBeInTheDocument();

    // Open AI Copilot drawer
    await user.click(screen.getByRole("button", { name: /AI 结合项目研判/ }));
    await waitFor(() => {
      expect(screen.getByText("共振充分 · 可按计划限价定仓执行")).toBeInTheDocument();
    });

    // Click pre-fill 5-field journal button
    await user.click(screen.getByRole("button", { name: /认可计划 → 填入下方五栏交易日志/ }));
    expect(onFillJournalDraft).toHaveBeenCalledTimes(1);
    expect(onFillJournalDraft.mock.calls[0][0].symbol).toBe("300750.SZ");
  });

  it("shows explicit column labels and empty placeholders when adding a real position row", async () => {
    vi.mocked(api.getMyPortfolio).mockResolvedValue({
      total_capital: 10000,
      available_cash: null,
      effective_cash: 10000,
      max_positions: 2,
      max_stop_loss_pct: 0.1,
      risk_per_trade_pct: 0.015,
      min_trade_amount: 1000,
      min_rebalance_delta_pct: 0.03,
      positions: [],
    });

    const user = userEvent.setup();
    render(
      <PersonalCopilotPanel
        runId="run_demo"
        onBoardUpdated={vi.fn()}
        onFillJournalDraft={vi.fn()}
      />,
    );

    await user.click(screen.getByRole("button", { name: /我的真实持仓/ }));
    await user.click(screen.getByRole("button", { name: /添加实盘持仓/ }));

    expect(screen.getAllByText("股票代码").length).toBeGreaterThan(0);
    expect(screen.getAllByText("持仓股数 (股)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("成本价 (¥)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("买入日期 (T+1)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("手工止损价 (选填)").length).toBeGreaterThan(0);

    const sharesInput = screen.getByLabelText("持仓股数") as HTMLInputElement;
    const costInput = screen.getByLabelText("成本价") as HTMLInputElement;
    expect(sharesInput.value).toBe("");
    expect(costInput.value).toBe("");
    expect(sharesInput.placeholder).toBe("持仓股数 (如 100)");
    expect(costInput.placeholder).toBe("买入成本价 (¥)");
  });

  it("renders out-of-universe held position with live price, prev close, and T+1 next-day sellable info", async () => {
    render(
      <PersonalCopilotPanel
        runId="run_litho"
        tradePlan={{
          as_of: "2026-11-30",
          exec_session: "2026-12-01",
          total_capital: 10000,
          effective_cash: 555,
          max_positions: 2,
          held_count: 2,
          slots_available: 0,
          max_stop_loss_pct: 0.1,
          risk_per_trade_pct: 0.015,
          summary_note: "现有 2 只实盘持仓均不在当前策略股票池内",
          position_actions: [
            {
              symbol: "002049.SZ",
              action: "hold_external",
              title: "池外独立持仓 · 守止损续持",
              ref_close: 49.65,
              prev_close: 49.3,
              price_source: "live",
              in_strategy_universe: false,
              planned_shares: 0,
              planned_amount: 4965,
              capital_weight: 0.4965,
              stop_price: 45.38,
              stop_distance_pct: 0.086,
              held_shares: 100,
              sellable_shares: 100,
              today_sellable_shares: 0,
              cost_price: 49.72,
              unrealized_pnl_pct: -0.0014,
              broker_tip: "预设跌破 ¥45.38 自动止损条件单",
              reason: "不在当前策略股票池（当前策略不覆盖该标的，非轮动离场信号）",
              warnings: ["今日（2026-11-30）新买仓位盘中 T+1 锁仓；目标交易日（2026-12-01）起解锁可卖"],
            },
          ],
          entry_plans: [],
        }}
        onBoardUpdated={vi.fn()}
        onFillJournalDraft={vi.fn()}
      />,
    );

    await waitFor(() => {
      expect(api.getMyPortfolio).toHaveBeenCalled();
    });
    expect(screen.getByText("池外独立持仓 · 守止损续持")).toBeInTheDocument();
    expect(screen.getByText("非当前策略池")).toBeInTheDocument();
    expect(screen.getByText(/现价 ¥49\.65 · 昨收 ¥49\.30/)).toBeInTheDocument();
    expect(screen.getByText("100 / 100 股")).toBeInTheDocument();
    expect(screen.getByText(/今日盘中T\+1锁仓 \(0可卖\)/)).toBeInTheDocument();
  });

  it("renders 4-pillar microstructure cycle/huddle pills and veto/boost radar strip", async () => {
    render(
      <PersonalCopilotPanel
        runId="run_dt1"
        conviction={{
          as_of: "2026-12-17",
          max_focus: 3,
          focus_symbols: ["688981.SH"],
          stance: "selective",
          headline: "市场分化期精选聚焦：仅关注前 1 只共振标的（688981.SH）。",
          breadth: {
            as_of: "2026-12-17",
            sample_size: 5100,
            sufficient_sample: true,
            state: "neutral",
            stance_cap: "half_watch",
            cycle_phase: "warming",
            huddle_state: "bear_huddle",
            max_streak: 5,
            crowding_pctl_60d: 0.88,
            score: 0.56,
            summary: "周期[试错回暖] · 结构[弱市防守抱团]",
          },
          items: [
            {
              symbol: "688981.SH",
              action: "buy",
              stars: 4.4,
              tier: "focus",
              is_focus: true,
              vetoed: false,
              veto_reasons: [],
              climate_score: 0.7,
              sector_score: 0.9,
              setup_score: 0.9,
              track_score: 0.9,
              safety_score: 1.0,
              evidence: ["龙虎榜机构席位净锁仓(2026-12-16, 机构净买+5336万)"],
              cautions: [],
            },
            {
              symbol: "000158.SZ",
              action: "buy",
              stars: 1.8,
              tier: "avoid",
              is_focus: false,
              vetoed: true,
              veto_reasons: ["人气过热与散户接盘退潮共振"],
              climate_score: 0.7,
              sector_score: 0.6,
              setup_score: 0.5,
              track_score: 0.5,
              safety_score: 0.0,
              evidence: [],
              cautions: [],
            },
          ],
        }}
        onBoardUpdated={vi.fn()}
        onFillJournalDraft={vi.fn()}
      />,
    );

    expect(screen.getByText("周期·试错回暖")).toBeInTheDocument();
    expect(screen.getByText("弱市防守抱团")).toBeInTheDocument();
    expect(screen.getByText("空间最高 5 连板")).toBeInTheDocument();
    expect(screen.getByText("抱团分位 88%")).toBeInTheDocument();
    expect(screen.getByTestId("microstructure-radar-strip")).toBeInTheDocument();
    expect(screen.getByText(/龙虎榜机构席位净锁仓/)).toBeInTheDocument();
    expect(screen.getByText(/人气过热与散户接盘退潮共振/)).toBeInTheDocument();
  });

  it("renders full-pool wind sentinel, 25d second-wave ambush queue, micro baseline, and climate_wait_watch anchor", async () => {
    render(
      <PersonalCopilotPanel
        runId="run_domsub80"
        conviction={{
          as_of: "2026-12-18",
          max_focus: 3,
          focus_symbols: ["600862.SH"],
          stance: "defensive",
          climate_veto: "market_bear",
          headline: "大盘中长期偏空：今日不新开仓，守住现金等右侧信号。",
          pool_microstructure: {
            as_of: "2026-12-18",
            pool_size: 80,
            pool_mood: "retreating",
            ignition_count_10d: 1,
            retreat_count_10d: 3,
            ready_ambush_count: 1,
            summary: "全池 80 股扫描（高位风向标退潮预警）：近10日点火先锋 1 只 / 高位派发退潮 3 只",
            vanguards: [
              {
                symbol: "000158.SZ",
                name: "常山北明",
                date: "2026-12-17",
                role: "retreat",
                seat_structure: "retail_takeover",
                seat_label: "拉萨散户团接盘派发",
                billboard_net: -323000000,
                inst_net: -120000000,
                lhasa_buy_ratio: 0.7,
                pct_chg: -9.86,
                hot_rank: 2,
              },
            ],
            ambush_queue: [
              {
                symbol: "300666.SZ",
                name: "江丰电子",
                anchor_date: "2026-12-08",
                seat_structure: "inst_accumulation",
                seat_label: "机构净买锁仓",
                inst_net: 251000000,
                billboard_net: 210000000,
                days_since: 8,
                vol_ratio: 0.62,
                bias_ma20: 0.015,
                ret_since_anchor: -0.032,
                stage: "ready_ambush",
                stage_label: "回踩就位 · 二波击球区",
              },
            ],
          },
          items: [
            {
              symbol: "600862.SH",
              action: "hold",
              stars: 3.7,
              tier: "focus",
              is_focus: true,
              vetoed: false,
              veto_reasons: [],
              climate_score: 0.0,
              sector_score: 1.0,
              setup_score: 0.9,
              track_score: 0.85,
              safety_score: 1.0,
              board_name: "航天航空",
              micro_baseline: "近15日无龙虎榜 · 距异动线 +20.3%(安全) · 未进人气Top100 · 量比0.46x(缩量安静)",
              evidence: ["中期向上、回踩MA20支撑带"],
              cautions: ["沪深300 中长期偏空，大盘气候否决新开仓"],
            },
          ],
        }}
        tradePlan={{
          as_of: "2026-12-18",
          exec_session: "2026-12-21",
          total_capital: 200000,
          effective_cash: 200000,
          max_positions: 3,
          held_count: 0,
          slots_available: 3,
          max_stop_loss_pct: 0.1,
          risk_per_trade_pct: 0.015,
          summary_note: "次日（2026-12-21）计划：大盘气候偏空否决新开仓，守住现金观望（仅保留 1 只右侧观察锚）。",
          position_actions: [],
          entry_plans: [
            {
              symbol: "600862.SH",
              action: "climate_wait_watch",
              title: "气候偏空暂缓新开 · 右侧观察锚",
              ref_close: 24.48,
              planned_shares: 0,
              planned_amount: 0,
              capital_weight: 0,
              ideal_buy_low: 24.11,
              ideal_buy_high: 24.85,
              chase_stop_above: 25.05,
              stop_price: 23.16,
              stop_distance_pct: 0.0539,
              held_shares: 0,
              sellable_shares: 0,
              stars: 3.7,
              board_name: "航天航空",
              broker_tip: "【2026-12-21 气候禁开纪律】沪深300中长期偏空否决新开仓，实盘严禁挂新买单（0 股）",
              reason: "中期向上、回踩MA20支撑带",
              warnings: ["沪深300 中长期偏空，大盘气候否决新开仓"],
            },
          ],
        }}
        onBoardUpdated={vi.fn()}
        onFillJournalDraft={vi.fn()}
      />,
    );

    expect(screen.getByTestId("pool-microstructure-radar")).toBeInTheDocument();
    expect(screen.getByText("高位风向标退潮预警")).toBeInTheDocument();
    expect(screen.getByText("常山北明")).toBeInTheDocument();
    expect(screen.getByText("人气#2")).toBeInTheDocument();
    expect(screen.getByText("江丰电子")).toBeInTheDocument();
    expect(screen.getByText("回踩就位 · 二波击球区")).toBeInTheDocument();
    expect(screen.getByTestId("micro-baseline-600862.SH")).toHaveTextContent("近15日无龙虎榜");
    expect(screen.getByText("气候偏空暂缓新开 · 右侧观察锚")).toBeInTheDocument();
    expect(screen.getByText("0 股 · 暂缓新开")).toBeInTheDocument();
  });
});
