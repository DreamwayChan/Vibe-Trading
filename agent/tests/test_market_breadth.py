"""Offline unit & integration tests for ``market_breadth``:
  - Exact multi-board limit-up/down, broken-board, streak, promotion & nuclear rates
  - QFQ trend vs unadjusted limit-band separation on corporate-action split days
  - Strict causality (zero lookahead across rolling 60d crowding & ex-ante H_{t-1})
  - 5-phase sentiment cycle & 4-state crowding state machine (huddle_active vs collapse)
  - Option B structured bear-market half_watch unlock & immediate collapse/ebbing shutoff
  - Lake registry, idempotent offline ingest, zero schema drift & catalog checks
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Sequence

import numpy as np
import pandas as pd
import pytest

from src.data import breadth, catalog, hub, ingest
from src.data import bars as bar_store
from src.data.registry import spec
from src.market_pick.boards import BoardUniverse
from src.market_pick.models import BoardScore
from src.market_pick.scan import run_market_pick_scan
from src.market_pick.score import assign_board_scores, build_reason
from src.monitor.conviction import build_conviction_summary
from src.monitor.models import HoldingRow, MonitorConfig, MonitorSuggestion, StrategyRef
from src.process.compose import compose


@pytest.fixture
def isolated_lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from src.config.accessor import reset_env_config

    monkeypatch.setenv("VIBE_TRADING_LAKE_ROOT", str(tmp_path))
    monkeypatch.setenv("VIBE_TRADING_CALENDAR_OFFLINE", "1")
    reset_env_config()
    from src.data import calendar

    calendar.clear_cache()
    ingest._reset_for_tests()
    yield tmp_path
    ingest._reset_for_tests()
    reset_env_config()
    calendar.clear_cache()


def _build_bar_df(
    symbol: str,
    dates: pd.DatetimeIndex,
    closes: Sequence[float] | np.ndarray,
    *,
    opens: Sequence[float] | np.ndarray | None = None,
    highs: Sequence[float] | np.ndarray | None = None,
    lows: Sequence[float] | np.ndarray | None = None,
    volumes: Sequence[float] | np.ndarray | float = 100_000.0,
    amounts: Sequence[float] | np.ndarray | float | None = None,
    pre_closes: Sequence[float] | np.ndarray | None = None,
    adj_factors: Sequence[float] | np.ndarray | None = None,
) -> pd.DataFrame:
    c = np.asarray(closes, dtype=float)
    o = np.asarray(opens, dtype=float) if opens is not None else c * 0.998
    h = np.asarray(highs, dtype=float) if highs is not None else np.maximum(o, c) * 1.005
    lo = np.asarray(lows, dtype=float) if lows is not None else np.minimum(o, c) * 0.995
    if isinstance(volumes, (int, float)):
        v = np.full(len(c), float(volumes), dtype=float)
    else:
        v = np.asarray(volumes, dtype=float)
    df = pd.DataFrame(
        {
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": v,
        },
        index=dates,
    )
    if amounts is not None:
        df["amount"] = (
            np.full(len(c), float(amounts), dtype=float)
            if isinstance(amounts, (int, float))
            else np.asarray(amounts, dtype=float)
        )
    else:
        df["amount"] = c * v * 100.0
    if pre_closes is not None:
        df["pre_close"] = np.asarray(pre_closes, dtype=float)
    if adj_factors is not None:
        df["adj_factor"] = np.asarray(adj_factors, dtype=float)
    return df


def test_multi_board_limits_broken_boards_streaks_and_nuclear_rate() -> None:
    days = pd.bdate_range("2026-03-02", periods=5)
    frames: dict[str, pd.DataFrame] = {}

    # 1. Main-board 3-board spatial leader (10%): 10.00 -> 11.00 -> 12.10 -> 13.31 -> nuclear -9% (12.11)
    c_leader = [10.00, 11.00, 12.10, 13.31, 12.11]
    o_leader = [10.00, 10.50, 11.80, 13.00, 13.50]  # opens +1.4% on day 5 then crashes!
    h_leader = [10.10, 11.00, 12.10, 13.31, 13.60]
    frames["600001.SH"] = _build_bar_df("600001.SH", days, c_leader, opens=o_leader, highs=h_leader)

    # 2. ChiNext 20% name: limit-up on day 2 (10->12) and day 3 (12->14.40), broken board on day 4 (high 17.28, close 15.00), holds on day 5
    c_chi = [10.00, 12.00, 14.40, 15.00, 15.10]
    h_chi = [10.20, 12.00, 14.40, 17.28, 15.30]
    frames["300001.SZ"] = _build_bar_df("300001.SZ", days, c_chi, highs=h_chi)

    # 3. BSE 30% name: limit-up on day 4 (10->13.00), limit-up again on day 5 (13->16.90, 1->2 promo!)
    c_bse = [10.00, 10.00, 10.00, 13.00, 16.90]
    h_bse = [10.10, 10.10, 10.10, 13.00, 16.90]
    frames["920001.BJ"] = _build_bar_df("920001.BJ", days, c_bse, highs=h_bse)

    # 4-7. Four main-board broken boards on day 4 (pre_close 10.00, high 11.00, close 10.10)
    for k in range(4):
        sym = f"60001{k}.SH"
        frames[sym] = _build_bar_df(
            sym,
            days,
            [10.00, 10.00, 10.00, 10.10, 10.05],
            highs=[10.10, 10.10, 10.10, 11.00, 10.20],
        )

    # 8-35. 28 quiet background stocks so sample_size >= 30
    for k in range(28):
        sym = f"0001{k:02d}.SZ"
        frames[sym] = _build_bar_df(sym, days, [20.0, 20.1, 20.0, 20.2, 20.1])

    long_parts = []
    for sym, df in frames.items():
        part = df.copy()
        part["symbol"] = sym
        part["date"] = part.index
        long_parts.append(part)
    panel = breadth.build_market_breadth_panel(pd.concat(long_parts, ignore_index=True))

    # Day 4 (days[3]): 600001.SH is 3-streak LU, 920001.BJ is 1-streak LU (2 LUs total);
    # 300001.SZ + four 60001x.SH touched LU & failed (5 broken boards -> touch=7, broken_rate = 5/7)
    d4 = panel.loc[panel["date"] == days[3].strftime("%Y-%m-%d")].iloc[0]
    assert int(d4["limit_up_count"]) == 2
    assert int(d4["broken_board_count"]) == 5
    assert d4["broken_board_rate"] == pytest.approx(5 / 7, abs=1e-4)
    assert int(d4["max_streak"]) == 3
    assert int(d4["streak_2plus_count"]) == 1

    # Day 5 (days[4]): yesterday had 2 LUs (600001.SH streak=3 crashed -9.02%; 920001.BJ streak=1 sealed +30%!)
    d5 = panel.loc[panel["date"] == days[4].strftime("%Y-%m-%d")].iloc[0]
    assert int(d5["prev_limit_up_count"]) == 2
    assert d5["nuclear_rate"] == pytest.approx(0.5, abs=1e-4)
    assert int(d5["max_streak"]) == 2  # 920001.BJ promoted to 2-board!


def test_ex_dividend_split_uses_qfq_for_ma20_without_false_limit_down() -> None:
    days = pd.bdate_range("2026-01-05", periods=25)
    # 1-for-1 stock split on day 25: unadjusted price halves from 20 -> 10.2 (+2% real gain!),
    # pre_close is adjusted to 10.0 by exchange, adj_factor doubles from 1.0 -> 2.0.
    closes = [20.0] * 24 + [10.2]
    pre_closes = [20.0] * 24 + [10.0]
    adj = [1.0] * 24 + [2.0]

    data_map = {
        f"6002{i:02d}.SH": _build_bar_df(
            f"6002{i:02d}.SH",
            days,
            closes,
            pre_closes=pre_closes,
            adj_factors=adj,
        )
        for i in range(32)
    }
    snap = breadth.compute_breadth_from_map(data_map, as_of=days[-1].strftime("%Y-%m-%d"))
    assert snap.limit_down_count == 0
    assert snap.adv_ratio == pytest.approx(1.0)
    assert snap.above_ma20_ratio == pytest.approx(1.0)
    assert snap.state == "warm"


def test_strict_causality_no_future_leakage() -> None:
    rng = np.random.default_rng(42)
    days = pd.bdate_range("2026-01-05", periods=75)
    parts_full: list[pd.DataFrame] = []
    parts_trunc: list[pd.DataFrame] = []

    cutoff_idx = 65
    for i in range(40):
        sym = f"6003{i:02d}.SH"
        rets = rng.normal(0.001, 0.02, size=75)
        closes = 15.0 * np.cumprod(1.0 + rets)
        vols = rng.uniform(50_000, 300_000, size=75)
        full_df = _build_bar_df(sym, days, closes, volumes=vols)
        full_df["symbol"] = sym
        full_df["date"] = days

        # Mutate future sessions (after cutoff_idx) violently with +10% limit-ups & 100x volume!
        mutated = full_df.copy()
        mutated.iloc[cutoff_idx:, mutated.columns.get_loc("close")] *= 2.5
        mutated.iloc[cutoff_idx:, mutated.columns.get_loc("amount")] *= 100.0
        parts_full.append(mutated)
        parts_trunc.append(full_df.iloc[:cutoff_idx].copy())

    panel_with_future = breadth.build_market_breadth_panel(pd.concat(parts_full, ignore_index=True))
    panel_causal = breadth.build_market_breadth_panel(pd.concat(parts_trunc, ignore_index=True))

    check_cols = [c for c in panel_causal.columns if c != "vintage"]
    aligned_future = panel_with_future.loc[
        panel_with_future["date"].isin(panel_causal["date"]), check_cols
    ].reset_index(drop=True)
    pd.testing.assert_frame_equal(
        aligned_future,
        panel_causal[check_cols].reset_index(drop=True),
    )


def test_weak_market_huddle_active_vs_huddle_collapse_and_option_b_gate() -> None:
    """Option B: weak-market active huddle unlocks bear half_watch; collapse shuts door immediately."""
    days = pd.bdate_range("2026-01-05", periods=70)
    data_map: dict[str, pd.DataFrame] = {}

    # 5 huddle core leaders (Top 5% of 100 names): rising steadily above MA20,
    # absorbing surging turnover over the last 10 sessions, +2.5% on day 69, then -5.5% collapse on day 70!
    for i in range(5):
        sym = f"6005{i:02d}.SH"
        c = [20.0 + 0.18 * d for d in range(69)]
        c.append(c[-1] * 0.945)  # Day 70: huddle collapse (-5.5%)!
        # Turnover normal for first 55 days, then surges 6x during huddle (days 55..69)
        amts = [1.0e8] * 55 + [6.5e8] * 15
        data_map[sym] = _build_bar_df(sym, days, c, amounts=amts)

    # 95 weak background stocks: drifting down below MA20 with low turnover (-0.4% on day 69, -0.2% on day 70)
    for i in range(95):
        sym = f"002{i:03d}.SZ"
        c = [15.0 - 0.03 * (d % 30) for d in range(68)]
        c.append(c[-1] * 0.995)  # Day 69: 95% of stocks fall slightly -> adv_ratio = 5%! Wait: keep adv_ratio ~0.35 so not ice_point!
        c.append(c[-1] * 0.998)  # Day 70
        amts = [2.0e7] * 70
        data_map[sym] = _build_bar_df(sym, days, c, amounts=amts)

    # Let 33 of the 95 background stocks tick up +0.2% on days 69 & 70 so adv_ratio is 0.38 (weak chop/bear, not broad panic ice_point)
    for i in range(33):
        sym = f"002{i:03d}.SZ"
        df = data_map[sym].copy()
        df.iloc[68, df.columns.get_loc("close")] = df.iloc[67]["close"] * 1.002
        df.iloc[69, df.columns.get_loc("close")] = df.iloc[68]["close"] * 1.002
        data_map[sym] = df

    # Day 69: Weak market, high Top-5% concentration (>90th pctl), core leaders +1.4% vs median -0.5% -> huddle_active!
    day_active = days[68].strftime("%Y-%m-%d")
    snap_active = breadth.compute_breadth_from_map(data_map, as_of=day_active)
    assert snap_active.sufficient_sample is True
    assert (snap_active.crowding_pctl_60d or 0) >= 0.85
    assert (snap_active.huddle_excess_ret or 0) > 0.01
    assert snap_active.huddle_state == "huddle_active"
    assert snap_active.allows_bear_huddle_watch is True
    assert snap_active.stance_cap == "half_watch"

    # Option B check on MarketPick: index bear normally returns (None, 'none'),
    # but with allow_bear_huddle=True it unlocks 'half_watch' for the counter-trend leading board!
    huddle_board = BoardScore(
        bk="BK1184",
        name="算力抱团线",
        board_type="industry",
        universe_size=20,
        classified=20,
        rs_share=0.65,
        knife_share=0.10,
        timing_mult=1.0,
    )
    w_default, s_default = assign_board_scores([huddle_board], market_regime="bear")
    assert w_default is None and s_default == "none"

    w_opt_b, s_opt_b = assign_board_scores(
        [huddle_board],
        market_regime="bear",
        allow_bear_huddle=snap_active.allows_bear_huddle_watch,
    )
    assert w_opt_b is not None and w_opt_b.bk == "BK1184"
    assert s_opt_b == "half_watch"
    reason_b = build_reason(
        w_opt_b,
        s_opt_b,
        market_regime="bear",
        breadth_summary=snap_active.summary,
    )
    assert "弱势抱团生效" in reason_b
    assert "算力抱团线" in reason_b

    # Day 70: Crowded core leaders dump -5.5% while median barely moves -> huddle_collapse!
    day_collapse = days[69].strftime("%Y-%m-%d")
    snap_collapse = breadth.compute_breadth_from_map(data_map, as_of=day_collapse)
    assert snap_collapse.huddle_state == "huddle_collapse"
    assert snap_collapse.allows_bear_huddle_watch is False
    assert snap_collapse.state == "cold"
    assert snap_collapse.stance_cap == "none"

    # Both MarketPick and Monitor Conviction immediately shut the door on huddle_collapse!
    w_col, s_col = assign_board_scores(
        [huddle_board],
        market_regime="bear",
        allow_bear_huddle=snap_collapse.allows_bear_huddle_watch,
    )
    assert w_col is None and s_col == "none"

    cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="r_huddle"),
        holdings=[HoldingRow(symbol="600500.SH", weight=0.2, action="enter", price=30.0)],
        suggestions=[
            MonitorSuggestion(
                symbol="600500.SH",
                action="buy",
                reason="r",
                as_of=day_collapse,
                price=30.0,
                tradable=True,
            )
        ],
        validation_gate={"passed": True, "reasons": []},
        tradable=True,
    )
    conv_col = build_conviction_summary(cfg, as_of=day_collapse, breadth=snap_collapse)
    assert conv_col.items[0].vetoed is True
    assert "huddle_collapse" in conv_col.items[0].veto_reasons

    dec_col = compose(
        market_regime="chop",
        f0_stance="full",
        holdings=cfg.holdings,
        as_of=day_collapse,
        breadth=snap_collapse.to_dict(),
    )
    assert "mandate:breadth_cold" in dec_col.vetoed_by


def test_realtime_industry_crowding_attached_on_market_pick_scan() -> None:
    days = pd.bdate_range("2025-06-02", periods=140)
    data_map: dict[str, pd.DataFrame] = {
        "000300.SH": _build_bar_df("000300.SH", days, [3500.0 + 2.0 * i for i in range(140)])
    }
    boards: list[BoardUniverse] = []
    # 6 industries x 8 stocks = 48 stocks; Industry 0 absorbs huge turnover & 4 limit-ups on the last day
    for b_idx in range(6):
        syms: list[str] = []
        for m_idx in range(8):
            sym = f"60{b_idx + 1}{m_idx:03d}.SH"
            syms.append(sym)
            closes = [10.0 + 0.04 * i for i in range(140)]
            if b_idx == 0 and m_idx < 4:
                closes[-1] = round(closes[-2] * 1.10 + 1e-6, 2)  # 4 limit-ups concentrated in BK0!
            amt = 5.0e8 if b_idx == 0 else 3.0e7
            data_map[sym] = _build_bar_df(sym, days, closes, amounts=amt)
        boards.append(BoardUniverse(f"BK00{b_idx}", f"行业{b_idx}", "industry", syms))

    res = run_market_pick_scan(
        as_of=days[-1].date(),
        boards=boards,
        fetch_ohlcv=lambda syms, *a: ({s: data_map[s] for s in syms if s in data_map}, {}),
    )
    assert res.breadth is not None
    ind = res.breadth.get("realtime_industry_crowding")
    assert isinstance(ind, dict)
    assert ind["scope"] == "realtime_snapshot_only"
    assert ind["industry_count"] == 6
    assert ind["top_amount_industries"][0]["bk"] == "BK000"
    assert ind["industry_limit_up_hhi"] == pytest.approx(1.0)


def test_lake_ingest_idempotence_zero_schema_drift_and_catalog_checks(
    isolated_lake: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin settled as_of to 2026-03-20 so unsettled 2026-03-23 is excluded.
    monkeypatch.setattr(
        hub,
        "resolve_as_of",
        lambda **_kw: hub.AsOf(date="2026-03-20", settled=True, reason="test_pin"),
    )
    days = pd.bdate_range("2026-01-05", "2026-03-23")
    frames = {
        f"6008{i:02d}.SH": _build_bar_df(
            f"6008{i:02d}.SH",
            days,
            [12.0 + 0.05 * (d % 15) for d in range(len(days))],
        )
        for i in range(32)
    }
    bar_store.save_bars(frames, "1d", source="tushare")

    job1 = ingest.run("market_breadth", start="2026-02-02", refresh=True)
    assert job1["status"] == "done"

    manifest = catalog.read_manifest("market_breadth")
    assert manifest is not None
    assert manifest["date_max"] == "2026-03-20"  # unsettled 2026-03-23 never persisted!
    assert manifest["schema_drift"] == {"missing": [], "extra": []}
    for chk in manifest["quality"]["checks"]:
        assert chk["violations"] == 0, f"check {chk['id']} failed: {chk}"
    assert manifest["quality"]["dup_keys"] == 0

    rows_after_1 = manifest["rows"]
    # Second incremental run must be idempotent (zero duplicate dates).
    job2 = ingest.run("market_breadth")
    assert job2["status"] == "done"
    series = breadth.load_breadth_series_from_lake()
    assert len(series) == rows_after_1
    assert series["date"].is_unique

    # Point lookup hits the persisted table directly.
    snap = breadth.load_breadth_from_lake("2026-03-20")
    assert snap is not None
    assert snap.as_of == "2026-03-20"
    assert snap.sufficient_sample is True
    assert set(spec("market_breadth").column_names).issuperset({"cycle_phase", "huddle_state"})


def test_partial_ingest_session_guard_and_high_low_rotation_distinction() -> None:
    days = pd.bdate_range("2026-04-01", periods=8)
    parts: list[pd.DataFrame] = []
    # 600 stocks for 7 full days, but on day index 5 (Friday) only 80 stocks were ingested!
    for i in range(600):
        sym = f"60{1000 + i:04d}.SH"
        closes = [10.0 + 0.05 * d for d in range(8)]
        pre_c = [10.0] + closes[:-1]
        df = _build_bar_df(sym, days, closes, pre_closes=pre_c)
        df["symbol"] = sym
        df["date"] = days
        if i >= 80:
            # Drop Friday (index 5) for 520 stocks to simulate a partial ingest day
            df = df.drop(index=days[5])
        parts.append(df)

    panel = breadth.build_market_breadth_panel(pd.concat(parts, ignore_index=True))
    friday_row = panel.loc[panel["date"] == days[5].strftime("%Y-%m-%d")].iloc[0]
    monday_row = panel.loc[panel["date"] == days[6].strftime("%Y-%m-%d")].iloc[0]
    assert int(friday_row["sample_size"]) == 80
    assert bool(friday_row["sufficient_sample"]) is False
    assert "局部补数缺口" in str(friday_row["summary"])
    assert int(monday_row["sample_size"]) == 600
    assert bool(monday_row["sufficient_sample"]) is True


def test_masked_institutional_huddle_collapse_vs_healthy_high_low_rotation() -> None:
    """When 65% of small caps rise: mild core rest (-0.4%) stays broad_rally,
    whereas severe core plunge (-4.5%) is caught as masked huddle_collapse!"""
    days = pd.bdate_range("2026-01-05", periods=65)

    def _build_scenario(final_core_mult: float) -> breadth.BreadthSnapshot:
        dmap: dict[str, pd.DataFrame] = {}
        # 5 crowded core leaders (Top 5% of 100 stocks) surging with heavy turnover
        for i in range(5):
            sym = f"6009{i:02d}.SH"
            c = [20.0 + 0.20 * d for d in range(64)]
            c.append(c[-1] * final_core_mult)
            amts = [1.0e8] * 50 + [7.0e8] * 15
            dmap[sym] = _build_bar_df(sym, days, c, amounts=amts)
        # 65 advancing small caps (+1.5% on final day) + 30 flat/slightly down (-0.3%) -> adv_ratio = 0.65
        for i in range(95):
            sym = f"0025{i:02d}.SZ"
            c = [12.0 + 0.01 * (d % 10) for d in range(64)]
            c.append(c[-1] * (1.015 if i < 65 else 0.997))
            dmap[sym] = _build_bar_df(sym, days, c, amounts=2.0e7)
        return breadth.compute_breadth_from_map(dmap, as_of=days[-1].strftime("%Y-%m-%d"))

    # Case A: Healthy high-to-low rotation (core dips -0.4% while 65% small caps rise +1.5%)
    healthy = _build_scenario(0.996)
    assert healthy.huddle_state != "huddle_collapse"
    assert healthy.stance_cap == "full"

    # Case B: Masked institutional unwind ("拉小票出抱团核心": core plunges -4.5% while 65% small caps rise!)
    masked = _build_scenario(0.955)
    assert masked.huddle_state == "huddle_collapse"
    assert masked.state == "cold"
    assert masked.stance_cap == "none"
