"""Sector "wind" (market tailwind), spatial-leader anchor & capacity core-army detector.

Research-only. Turns member-level daily panels into:
1. A per-day sector wind state (``dormant / launch / main / divergence / fade``)
   and continuous wind ``score``;
2. A **Spatial Leader Anchor** (空间龙高度与断板反馈锚点: ``no_anchor / ignition /
   space_open / leader_divergence / leader_nuclear``) tracking the sector's
   highest consecutive limit-up streak, 2+ board ladder thickness, and next-day
   feedback of yesterday's spatial leader;
3. A **Watch-Leader / Trade-Core-Army** mapper (看空间龙做容量中军) that isolates
   unbuyable/high-mania limit-up pioneers as observation-only anchors while
   selecting high-liquidity, non-limit-up, controlled-bias trend core names
   executable under A-share long-only T+1 rules;
4. Historical T+1 validators checking both sector-level wind predictiveness and
   leader-to-core-army spillover excess return.

All inputs are wide DataFrames (index = trade date, columns = member codes).
Everything at date ``t`` uses data up to and including ``t`` only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from src.data.tradability import price_limit_pct

LIMIT_UP_PCT = 0.097  # legacy fallback for unnamed/synthetic columns

STATES = ("dormant", "launch", "main", "divergence", "fade")
ANCHOR_STATES = (
    "no_anchor",
    "ignition",
    "space_open",
    "leader_divergence",
    "leader_nuclear",
)


@dataclass(frozen=True)
class WindConfig:
    z_window: int = 60
    short: int = 5
    long: int = 20
    breadth_hi: float = 0.6
    breadth_lo: float = 0.4
    score_launch: float = 0.5
    score_main: float = 1.0
    # Leader-anchor & capacity core-army thresholds
    nuclear_drop: float = -0.07
    nuclear_intraday_dd: float = -0.10
    core_top_liquidity_q: float = 0.60  # top 40% 20d avg turnover
    core_min_bias_ma20: float = -0.03
    core_max_bias_ma20: float = 0.15


def _zscore(s: pd.Series, window: int) -> pd.Series:
    mean = s.rolling(window, min_periods=max(10, window // 3)).mean()
    std = s.rolling(window, min_periods=max(10, window // 3)).std()
    return (s - mean) / std.replace(0, np.nan)


def _column_limit_bands(columns: pd.Index) -> np.ndarray:
    """Per-column A-share daily limit band (10% main / 20% growth / 30% BSE)."""
    bands = np.empty(len(columns), dtype=float)
    for j, col in enumerate(columns):
        sym = str(col).strip().upper()
        # Synthetic integer/short test columns default to 10% main board.
        if len(sym) < 6:
            bands[j] = 0.10
        else:
            bands[j] = price_limit_pct(sym, is_st=("ST" in sym))
    return bands


def compute_limit_streak_matrix(
    close: pd.DataFrame,
    high: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Compute causal per-(date, symbol) limit-up mask, broken-board mask, and streak count.

    Respects 10% / 20% / 30% board bands and excludes >31% corporate-action jumps.
    """
    if close.empty:
        empty_b = pd.DataFrame(False, index=close.index, columns=close.columns)
        empty_i = pd.DataFrame(0, index=close.index, columns=close.columns, dtype=int)
        return empty_b, empty_b.copy(), empty_i

    ret = close.pct_change(fill_method=None)
    bands = _column_limit_bands(close.columns)
    tol_thresh = bands - 0.004  # e.g. 0.096 / 0.196 / 0.296

    ret_arr = ret.to_numpy(dtype=float)
    valid = np.isfinite(ret_arr) & (np.abs(ret_arr) <= 0.31)
    lu_arr = valid & (ret_arr >= tol_thresh[np.newaxis, :])

    if high is not None and not high.empty:
        high_aligned = high.reindex_like(close)
        prev_c = close.shift(1).to_numpy(dtype=float)
        h_arr = high_aligned.to_numpy(dtype=float)
        valid_h = valid & np.isfinite(h_arr) & np.isfinite(prev_c) & (prev_c > 0)
        h_ret = np.where(valid_h, h_arr / np.where(prev_c > 0, prev_c, np.nan) - 1.0, np.nan)
        brk_arr = valid_h & (h_ret >= tol_thresh[np.newaxis, :]) & (~lu_arr)
    else:
        brk_arr = np.zeros_like(lu_arr, dtype=bool)

    # Vectorized consecutive streak along axis 0 (time) for all symbols simultaneously.
    n_rows, n_cols = lu_arr.shape
    row_idx = np.arange(n_rows, dtype=np.int32)[:, np.newaxis]
    reset_idx = np.where(~lu_arr, row_idx, -1)
    last_reset = np.maximum.accumulate(reset_idx, axis=0)
    streak_arr = row_idx - last_reset

    is_lu_df = pd.DataFrame(lu_arr, index=close.index, columns=close.columns)
    is_brk_df = pd.DataFrame(brk_arr, index=close.index, columns=close.columns)
    streak_df = pd.DataFrame(streak_arr, index=close.index, columns=close.columns)
    return is_lu_df, is_brk_df, streak_df


def leader_anchor_features(
    close: pd.DataFrame,
    high: pd.DataFrame | None = None,
    cfg: WindConfig = WindConfig(),
) -> pd.DataFrame:
    """Derive daily spatial-leader height, ladder count, and yesterday-leader feedback."""
    is_lu, is_brk, streak = compute_limit_streak_matrix(close, high=high)
    ret = close.pct_change(fill_method=None)

    max_streak = streak.max(axis=1).fillna(0).astype(int)
    ladder_2plus = (streak >= 2).sum(axis=1).astype(int)
    lu_count = is_lu.sum(axis=1).astype(int)
    brk_count = is_brk.sum(axis=1).astype(int)

    # Effective height converts 20cm/30cm boards into 10cm-equivalent space height
    # (e.g. a 2-board 20cm ChiNext leader opens ~40% space, equivalent to ~3.5-4 main boards).
    bands = _column_limit_bands(close.columns)
    band_mult = np.clip(bands / 0.10, 1.0, 3.0)
    eff_height = (
        pd.DataFrame(
            np.rint(streak.to_numpy(dtype=float) * band_mult[np.newaxis, :]),
            index=close.index,
            columns=close.columns,
        )
        .max(axis=1)
        .fillna(0)
        .astype(int)
    )

    prev_streak = streak.shift(1).fillna(0).astype(int)
    prev_max = max_streak.shift(1).fillna(0).astype(int)

    if high is not None and not high.empty:
        high_al = high.reindex_like(close)
        intraday_dd = close / high_al.where(high_al > 0) - 1.0
    else:
        intraday_dd = pd.DataFrame(np.nan, index=close.index, columns=close.columns)

    leader_next_ret = np.full(len(close), np.nan, dtype=float)
    leader_nuclear = np.zeros(len(close), dtype=bool)
    anchor_sym: list[str | None] = []

    streak_np = streak.to_numpy(dtype=int)
    prev_streak_np = prev_streak.to_numpy(dtype=int)
    ret_np = ret.to_numpy(dtype=float)
    dd_np = intraday_dd.to_numpy(dtype=float)
    cols = [str(c) for c in close.columns]

    for i in range(len(close)):
        # Today's highest-streak symbol (tie-broken by highest daily return)
        cur_s = streak_np[i]
        if cur_s.size > 0 and cur_s.max() >= 1:
            top_m = cur_s == cur_s.max()
            cand_idx = np.where(top_m)[0]
            best_j = cand_idx[int(np.nanargmax(np.where(np.isfinite(ret_np[i, cand_idx]), ret_np[i, cand_idx], -9.0)))]
            anchor_sym.append(cols[best_j])
        else:
            anchor_sym.append(None)

        p_max = int(prev_max.iloc[i])
        if p_max >= 1:
            # Focus on yesterday's highest spatial leader(s)
            mask = prev_streak_np[i] == p_max
            r_vals = ret_np[i, mask]
            r_valid = r_vals[np.isfinite(r_vals) & (np.abs(r_vals) <= 0.31)]
            if r_valid.size > 0:
                mean_r = float(np.mean(r_valid))
                leader_next_ret[i] = mean_r
                dd_vals = dd_np[i, mask]
                severe_dd = np.any(np.isfinite(dd_vals) & (dd_vals <= cfg.nuclear_intraday_dd))
                # Nuclear breakdown triggers when a >=2-board spatial leader (or multi-LU wave)
                # crashes <= -7% or suffers <= -10% intraday waterfall from high.
                if (p_max >= 2 or int(np.sum(prev_streak_np[i] >= 1)) >= 2) and (
                    mean_r <= cfg.nuclear_drop or (severe_dd and mean_r < -0.03)
                ):
                    leader_nuclear[i] = True

    breadth_5d = (close.pct_change(cfg.short, fill_method=None) > 0).mean(axis=1)
    anchor_state = pd.Series("no_anchor", index=close.index, dtype=object)

    for i in range(len(close)):
        ms = int(max_streak.iloc[i])
        eh = int(eff_height.iloc[i])
        p_max = int(prev_max.iloc[i])
        ln_ret = leader_next_ret[i]
        b5 = float(breadth_5d.iloc[i]) if pd.notna(breadth_5d.iloc[i]) else 0.0

        if leader_nuclear[i]:
            anchor_state.iloc[i] = "leader_nuclear"
        elif (eh >= 2 or ms >= 2) and b5 >= cfg.breadth_lo:
            anchor_state.iloc[i] = "space_open"
        elif p_max >= 2 and ms < p_max and np.isfinite(ln_ret) and ln_ret > cfg.nuclear_drop and b5 >= 0.35:
            # Spatial leader broke streak without crashing (healthy handover/consolidation)
            anchor_state.iloc[i] = "leader_divergence"
        elif ms >= 1 and (int(lu_count.iloc[i]) >= 1):
            anchor_state.iloc[i] = "ignition"
        else:
            anchor_state.iloc[i] = "no_anchor"

    return pd.DataFrame(
        {
            "limit_up": lu_count,
            "broken_board": brk_count,
            "max_streak": max_streak,
            "effective_height": eff_height,
            "ladder_2plus": ladder_2plus,
            "leader_symbol": anchor_sym,
            "leader_feedback_ret": leader_next_ret,
            "leader_nuclear": leader_nuclear,
            "anchor_state": anchor_state,
        },
        index=close.index,
    )


def wind_features(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    market_amount: pd.Series | None = None,
    cfg: WindConfig = WindConfig(),
    *,
    high: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Daily sector wind features, composite ``score``, and spatial-leader anchor columns."""
    ret = close.pct_change(fill_method=None)
    sector_ret = ret.mean(axis=1)
    sector_amt = amount.sum(axis=1)
    share = sector_amt / market_amount.reindex(sector_amt.index) if market_amount is not None else sector_amt

    mom_s = (1 + sector_ret).rolling(cfg.short).apply(np.prod, raw=True) - 1
    mom_l = (1 + sector_ret).rolling(cfg.long).apply(np.prod, raw=True) - 1
    breadth = (close.pct_change(cfg.short, fill_method=None) > 0).mean(axis=1)

    anchor_df = leader_anchor_features(close, high=high, cfg=cfg)
    limit_up = anchor_df["limit_up"]

    flow_z = _zscore(share.rolling(cfg.short).mean(), cfg.z_window)
    limit_z = _zscore(limit_up.rolling(cfg.short).sum().astype(float), cfg.z_window)
    mom_z = _zscore(mom_s, cfg.z_window)

    score = pd.concat([flow_z, limit_z, mom_z], axis=1).mean(axis=1)
    return pd.DataFrame(
        {
            "mom_short": mom_s,
            "mom_long": mom_l,
            "breadth": breadth,
            "limit_up": limit_up,
            "broken_board": anchor_df["broken_board"],
            "max_streak": anchor_df["max_streak"],
            "effective_height": anchor_df["effective_height"],
            "ladder_2plus": anchor_df["ladder_2plus"],
            "leader_symbol": anchor_df["leader_symbol"],
            "leader_feedback_ret": anchor_df["leader_feedback_ret"],
            "leader_nuclear": anchor_df["leader_nuclear"],
            "anchor_state": anchor_df["anchor_state"],
            "flow_z": flow_z,
            "score": score,
        },
        index=close.index,
    )


def classify_state(feat: pd.DataFrame, cfg: WindConfig = WindConfig()) -> pd.Series:
    """Map features to a state; ``leader_nuclear`` downgrades launch/main to divergence."""
    score, prev = feat["score"], feat["score"].shift(1)
    rising = score > prev
    nuclear = (
        feat["leader_nuclear"].fillna(False).astype(bool)
        if "leader_nuclear" in feat.columns
        else pd.Series(False, index=feat.index)
    )
    state = pd.Series("dormant", index=feat.index, dtype=object)

    launch = (score >= cfg.score_launch) & (score < cfg.score_main) & rising & (feat["mom_long"] > 0) & (~nuclear)
    main = (score >= cfg.score_main) & (feat["breadth"] >= cfg.breadth_hi) & rising & (~nuclear)
    diverge = (score >= cfg.score_launch) & ~main & ~launch
    fade = (score < cfg.score_launch) & (feat["mom_long"] < 0) & (prev >= cfg.score_launch)

    state[diverge] = "divergence"
    state[fade] = "fade"
    state[launch] = "launch"
    state[main] = "main"
    state[score.isna()] = "dormant"
    return state


def detect_sector_wind(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    market_amount: pd.Series | None = None,
    cfg: WindConfig = WindConfig(),
    *,
    high: pd.DataFrame | None = None,
) -> pd.DataFrame:
    feat = wind_features(close, amount, market_amount, cfg, high=high)
    feat["state"] = classify_state(feat, cfg)
    return feat


def select_leader_and_core_army(
    close: pd.DataFrame,
    amount: pd.DataFrame,
    *,
    high: pd.DataFrame | None = None,
    as_of_idx: int = -1,
    max_leaders: int = 3,
    max_core: int = 4,
    cfg: WindConfig = WindConfig(),
) -> dict[str, Any]:
    """Partition sector members at ``as_of_idx`` into observation-only Spatial Leaders
    and T+1-executable Capacity Core Army (看空间龙做容量中军).

    Strictly causal: slices ``iloc[:pos + 1]`` before any rolling statistic.
    """
    if close.empty or len(close) < 5:
        return {"leaders": [], "core_army": [], "leader_nuclear": False, "anchor_state": "no_anchor"}

    pos = len(close) + as_of_idx if as_of_idx < 0 else as_of_idx
    pos = max(0, min(pos, len(close) - 1))

    c_sub = close.iloc[: pos + 1]
    a_sub = amount.reindex_like(c_sub).iloc[: pos + 1]
    h_sub = high.reindex_like(c_sub).iloc[: pos + 1] if high is not None and not high.empty else None

    is_lu, _is_brk, streak = compute_limit_streak_matrix(c_sub, high=h_sub)
    anchor_df = leader_anchor_features(c_sub, high=h_sub, cfg=cfg)
    last_anchor = anchor_df.iloc[-1]

    last_close = c_sub.iloc[-1]
    ret_1d = c_sub.pct_change(fill_method=None).iloc[-1]
    ret_5d = c_sub.pct_change(min(5, len(c_sub) - 1), fill_method=None).iloc[-1]
    ret_20d = (
        c_sub.pct_change(20, fill_method=None).iloc[-1]
        if len(c_sub) >= 21
        else ret_5d
    )
    ma20 = c_sub.rolling(min(20, len(c_sub)), min_periods=min(5, len(c_sub))).mean().iloc[-1]
    ma60 = (
        c_sub.rolling(60, min_periods=20).mean().iloc[-1]
        if len(c_sub) >= 20
        else ma20
    )
    bias_ma20 = last_close / ma20.where(ma20 > 0) - 1.0
    vol_20d = (
        c_sub.pct_change(fill_method=None).tail(20).std().replace(0, np.nan)
        if len(c_sub) >= 10
        else pd.Series(0.02, index=c_sub.columns)
    )
    amt_ma20 = a_sub.rolling(min(20, len(a_sub)), min_periods=min(5, len(a_sub))).mean().iloc[-1]
    amt_pct = amt_ma20.rank(pct=True)

    last_streak = streak.iloc[-1]
    last_lu = is_lu.iloc[-1]

    # 1. Spatial Leaders (watch-only anchors: consecutive boards or today's limit-up pioneers)
    leaders: list[dict[str, Any]] = []
    leader_syms: set[str] = set()
    leader_pool = [
        col
        for col in c_sub.columns
        if pd.notna(last_close[col])
        and (int(last_streak[col]) >= 1 or bool(last_lu[col]))
        and "ST" not in str(col).upper()
    ]
    bands_map = dict(zip(c_sub.columns, _column_limit_bands(c_sub.columns)))
    leader_pool.sort(
        key=lambda col: (
            int(round(int(last_streak[col]) * max(1.0, bands_map[col] / 0.10))),
            int(last_streak[col]),
            float(ret_5d[col]) if pd.notna(ret_5d[col]) else -9.0,
            float(amt_pct[col]) if pd.notna(amt_pct[col]) else 0.0,
        ),
        reverse=True,
    )
    for col in leader_pool[:max_leaders]:
        sym = str(col)
        leader_syms.add(sym)
        st_cnt = int(last_streak[col])
        leaders.append(
            {
                "symbol": sym,
                "role": "spatial_leader_anchor",
                "streak": st_cnt,
                "ret_1d": round(float(ret_1d[col]), 4) if pd.notna(ret_1d[col]) else None,
                "ret_5d": round(float(ret_5d[col]), 4) if pd.notna(ret_5d[col]) else None,
                "buy_eligible": False,
                "note": (
                    f"{st_cnt}连板空间锚点（仅作风向温度计，禁打板追高）"
                    if st_cnt >= 2
                    else "首板点火先锋（观察次日溢价与晋级，不追涨停）"
                ),
            }
        )

    # 2. Capacity Core Army (T+1 executable, non-limit-up, high-capacity trend leaders)
    core_army: list[dict[str, Any]] = []
    nuclear_now = bool(last_anchor["leader_nuclear"])
    if not nuclear_now:
        liq_floor = cfg.core_top_liquidity_q if len(c_sub.columns) >= 8 else 0.40
        candidates: list[tuple[float, Any]] = []
        sharpe_proxy = (ret_20d / vol_20d.replace(0, np.nan)).rank(pct=True)

        for col in c_sub.columns:
            sym = str(col)
            if sym in leader_syms or "ST" in sym.upper():
                continue
            if bool(last_lu[col]) or int(last_streak[col]) >= 1:
                continue
            px = last_close[col]
            m20 = ma20[col]
            m60 = ma60[col]
            b20 = bias_ma20[col]
            ap = amt_pct[col]
            r20 = ret_20d[col]
            a_now = a_sub.iloc[-1][col]
            if not (pd.notna(px) and px > 0 and pd.notna(a_now) and a_now > 0):
                continue
            if not (pd.notna(ap) and float(ap) >= liq_floor):
                continue
            if not (pd.notna(m20) and float(px) >= float(m20)):
                continue
            if pd.notna(m60) and float(m20) < float(m60) * 0.985:
                continue
            if pd.notna(r20) and float(r20) <= 0.0:
                continue
            if not (pd.notna(b20) and cfg.core_min_bias_ma20 <= float(b20) <= cfg.core_max_bias_ma20):
                continue

            # Favor high capacity + steady 20d trend + healthy ~3-5% pullback bias above MA20
            sp = float(sharpe_proxy[col]) if pd.notna(sharpe_proxy[col]) else 0.5
            pullback_fit = max(0.0, 1.0 - abs(float(b20) - 0.04) / 0.12)
            core_score = 0.42 * float(ap) + 0.35 * sp + 0.23 * pullback_fit
            candidates.append((core_score, col))

        candidates.sort(key=lambda item: (-item[0], str(item[1])))
        for c_score, col in candidates[:max_core]:
            core_army.append(
                {
                    "symbol": str(col),
                    "role": "capacity_core_army",
                    "core_score": round(float(c_score), 4),
                    "amt_pct_rank": round(float(amt_pct[col]), 4),
                    "ret_20d": round(float(ret_20d[col]), 4) if pd.notna(ret_20d[col]) else None,
                    "bias_ma20": round(float(bias_ma20[col]), 4) if pd.notna(bias_ma20[col]) else None,
                    "tradable": False,
                    "note": "未涨停高容量趋势中军（研究观察候选，需经因果假设与验证门方可入池）",
                }
            )

    return {
        "as_of": str(c_sub.index[-1])[:10],
        "anchor_state": str(last_anchor["anchor_state"]),
        "max_streak": int(last_anchor["max_streak"]),
        "effective_height": int(last_anchor["effective_height"]),
        "ladder_2plus": int(last_anchor["ladder_2plus"]),
        "leader_symbol": last_anchor["leader_symbol"],
        "leader_feedback_ret": (
            None
            if pd.isna(last_anchor["leader_feedback_ret"])
            else round(float(last_anchor["leader_feedback_ret"]), 4)
        ),
        "leader_nuclear": nuclear_now,
        "leaders": leaders,
        "core_army": core_army,
    }


def validate_wind_predictiveness(
    score: pd.Series,
    sector_open: pd.Series,
    benchmark_open: pd.Series,
    horizon: int = 5,
    min_obs: int = 30,
) -> dict:
    """Does the score at close of t predict excess return from open(t+1)
    to open(t+1+horizon)? (T+1 executable, long-only.)

    Returns Spearman IC, hit rate of the top-quintile score days and the mean
    forward excess return of top-quintile vs. all days.
    """
    entry = sector_open.shift(-1)
    exit_ = sector_open.shift(-1 - horizon)
    b_entry = benchmark_open.shift(-1)
    b_exit = benchmark_open.shift(-1 - horizon)
    fwd = (exit_ / entry - 1) - (b_exit / b_entry - 1)

    df = pd.concat([score.rename("s"), fwd.rename("f")], axis=1).dropna()
    if len(df) < min_obs:
        return {
            "n": len(df),
            "ic": float("nan"),
            "top_mean": float("nan"),
            "all_mean": float("nan"),
            "top_hit": float("nan"),
            "passed": False,
        }

    ic = float(df["s"].corr(df["f"], method="spearman"))
    top = df[df["s"] >= df["s"].quantile(0.8)]
    top_mean = float(top["f"].mean())
    all_mean = float(df["f"].mean())
    top_hit = float((top["f"] > 0).mean())
    return {
        "n": int(len(df)),
        "ic": ic,
        "top_mean": top_mean,
        "all_mean": all_mean,
        "top_hit": top_hit,
        # overlapping windows inflate n, so require a clear edge, not just ic > 0
        "passed": bool(ic > 0.03 and top_mean > all_mean and top_hit > 0.5),
    }


def validate_leader_spillover(
    close: pd.DataFrame,
    open_: pd.DataFrame,
    amount: pd.DataFrame,
    benchmark_open: pd.Series,
    *,
    high: pd.DataFrame | None = None,
    wind_df: pd.DataFrame | None = None,
    horizon: int = 5,
    min_events: int = 12,
    cfg: WindConfig = WindConfig(),
) -> dict[str, Any]:
    """Test whether 'Watch Spatial Leader -> Buy Capacity Core Army at T+1 Open'
    historically generated positive excess returns vs CSI 300 and vs sector EW.

    Unbuyable T+1 limit-up opens are masked out so results are strictly executable.
    """
    if close.empty or len(close) < max(65, horizon + 25) or close.shape[1] < 4:
        return {
            "events": 0,
            "core_excess_vs_bench": None,
            "core_excess_vs_sector": None,
            "hit_rate_vs_bench": None,
            "nuclear_events": 0,
            "nuclear_sector_excess": None,
            "passed": False,
        }

    wdf = wind_df if wind_df is not None else detect_sector_wind(close, amount, cfg=cfg, high=high)
    opens = open_.reindex_like(close)
    bands = _column_limit_bands(close.columns)

    entry_px = opens.shift(-1)
    exit_px = opens.shift(-1 - horizon)
    gap_up = (entry_px.to_numpy(dtype=float) / close.to_numpy(dtype=float) - 1.0) >= (
        bands[np.newaxis, :] - 0.004
    )
    fwd_stock = (exit_px / entry_px - 1.0).mask(gap_up)

    b_al = benchmark_open.reindex(close.index)
    fwd_bench = b_al.shift(-1 - horizon) / b_al.shift(-1) - 1.0
    fwd_sector_ew = fwd_stock.mean(axis=1)

    # Precompute rolling matrices once for speed across 700-day panels
    amt_ma20 = amount.reindex_like(close).rolling(20, min_periods=5).mean()
    amt_pct = amt_ma20.rank(axis=1, pct=True)
    ma20 = close.rolling(20, min_periods=5).mean()
    ma60 = close.rolling(60, min_periods=20).mean()
    bias20 = close / ma20.where(ma20 > 0) - 1.0
    ret20 = close.pct_change(20, fill_method=None)
    is_lu, _, streak = compute_limit_streak_matrix(close, high=high)

    liq_floor = cfg.core_top_liquidity_q if close.shape[1] >= 8 else 0.40
    ex_bench_list: list[float] = []
    ex_sec_list: list[float] = []
    nuclear_ex_list: list[float] = []

    max_eval_idx = len(close) - 1 - horizon
    for i in range(25, max_eval_idx + 1):
        fb = fwd_bench.iloc[i]
        fs = fwd_sector_ew.iloc[i]
        if pd.isna(fb) or pd.isna(fs):
            continue

        row_w = wdf.iloc[i]
        if bool(row_w.get("leader_nuclear", False)):
            nuclear_ex_list.append(float(fs - fb))
            continue

        a_state = str(row_w.get("anchor_state") or "no_anchor")
        w_state = str(row_w.get("state") or "dormant")
        # Trigger: spatial leader opened height or healthy divergence while sector wind is active
        if a_state not in ("space_open", "leader_divergence", "ignition"):
            continue
        if w_state not in ("launch", "main") and a_state != "space_open":
            continue

        # Select top-3 eligible capacity core-army names at close of i (strictly causal)
        elig = (
            (~is_lu.iloc[i])
            & (streak.iloc[i] == 0)
            & (amt_pct.iloc[i] >= liq_floor)
            & (close.iloc[i] >= ma20.iloc[i])
            & (ma20.iloc[i] >= ma60.iloc[i].fillna(ma20.iloc[i]) * 0.985)
            & (ret20.iloc[i] > 0.0)
            & (bias20.iloc[i] >= cfg.core_min_bias_ma20)
            & (bias20.iloc[i] <= cfg.core_max_bias_ma20)
        )
        elig_cols = [c for c in close.columns[elig.fillna(False)] if "ST" not in str(c).upper()]
        if not elig_cols:
            continue
        # Rank eligible core army by liquidity rank + mild pullback preference
        elig_cols.sort(
            key=lambda c: (
                0.65 * float(amt_pct.iloc[i][c])
                + 0.35 * max(0.0, 1.0 - abs(float(bias20.iloc[i][c]) - 0.04) / 0.12)
            ),
            reverse=True,
        )
        picks = elig_cols[:3]
        f_vals = fwd_stock.iloc[i][picks].dropna()
        if f_vals.empty:
            continue
        core_ret = float(f_vals.mean())
        ex_bench_list.append(core_ret - float(fb))
        ex_sec_list.append(core_ret - float(fs))

    n_ev = len(ex_bench_list)
    nuc_ev = len(nuclear_ex_list)
    nuc_mean = round(float(np.mean(nuclear_ex_list)), 4) if nuc_ev > 0 else None
    if n_ev < min_events:
        return {
            "events": n_ev,
            "core_excess_vs_bench": round(float(np.mean(ex_bench_list)), 4) if n_ev > 0 else None,
            "core_excess_vs_sector": round(float(np.mean(ex_sec_list)), 4) if n_ev > 0 else None,
            "hit_rate_vs_bench": round(float(np.mean(np.asarray(ex_bench_list) > 0)), 4) if n_ev > 0 else None,
            "nuclear_events": nuc_ev,
            "nuclear_sector_excess": nuc_mean,
            "passed": False,
        }

    arr_b = np.asarray(ex_bench_list, dtype=float)
    arr_s = np.asarray(ex_sec_list, dtype=float)
    mean_b = float(np.mean(arr_b))
    mean_s = float(np.mean(arr_s))
    hit_b = float(np.mean(arr_b > 0.0))
    return {
        "events": n_ev,
        "core_excess_vs_bench": round(mean_b, 4),
        "core_excess_vs_sector": round(mean_s, 4),
        "hit_rate_vs_bench": round(hit_b, 4),
        "nuclear_events": nuc_ev,
        "nuclear_sector_excess": nuc_mean,
        "passed": bool(mean_b > 0.004 and hit_b > 0.50),
    }
