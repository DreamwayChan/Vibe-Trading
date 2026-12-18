"""A-share whole-market breadth, sentiment cycle & crowding concentration engine.

CSI 300 alone can stay green on megacap support while 3,500 small/mid-cap names
drop — or stay weak while active capital huddles tightly in 5% core trend leaders.
This module computes causal daily breadth, relay sentiment cycle (五态情绪周期),
and capital crowding concentration (四态抱团集中度) directly from settled
``bars_daily`` (+ optional ``tradability``) in the local data lake, or from an
in-memory ``data_map`` — requiring zero paid vendor APIs and zero network calls.

Price adjustment rule
---------------------
* **Limit-up / limit-down / broken-board / consecutive streaks** use **unadjusted**
  OHLC + ``pre_close`` and exchange tick-rounded limit prices (0.01 RMB half-up).
* **MA20 & 20-day trend momentum** (used for ``above_ma20_ratio`` and the ex-ante
  active trend core pool $H_{t-1}$) use ``adj_factor``-scaled close when present,
  preventing ex-dividend price drops from creating fake breakdowns.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass
from typing import Any, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

DATASET = "market_breadth"

BreadthState = Literal["warm", "neutral", "cold"]
StanceCap = Literal["full", "half_watch", "none"]
CyclePhase = Literal["ice_point", "warming", "climax", "divergence", "ebbing", "neutral"]
HuddleState = Literal["huddle_active", "huddle_collapse", "broad_rally", "rotation_chop"]

# Minimum cross-sectional names before breadth is allowed to tighten/unlock a stance.
# Small unit-test fixtures (1-10 tickers) stay descriptive-only.
MIN_SAMPLE_FOR_GATE = 30
# Warmup trading sessions needed before t so MA20, H_{t-1}, streaks, and 60-day
# crowding percentiles are fully warmed up on incremental runs.
WARMUP_SESSIONS = 85

_INDEX_CODES = frozenset(
    {
        "000300.SH",
        "000905.SH",
        "000852.SH",
        "399006.SZ",
        "000001.SH",
        "000016.SH",
        "000688.SH",
        "399001.SZ",
        "399106.SZ",
        "899050.BJ",
    }
)

_VALID_STATES = ("warm", "neutral", "cold")
_VALID_CAPS = ("full", "half_watch", "none")
_VALID_CYCLES = ("ice_point", "warming", "climax", "divergence", "ebbing", "neutral")
_VALID_HUDDLES = ("huddle_active", "huddle_collapse", "broad_rally", "rotation_chop")

CYCLE_LABELS_ZH: dict[str, str] = {
    "ice_point": "冰点磨底",
    "warming": "回暖发酵",
    "climax": "高潮一致",
    "divergence": "高位分歧",
    "ebbing": "退潮通杀",
    "neutral": "温和震荡",
}

HUDDLE_LABELS_ZH: dict[str, str] = {
    "huddle_active": "弱势抱团生效",
    "huddle_collapse": "抱团瓦解补跌",
    "broad_rally": "强势扩散带节奏",
    "rotation_chop": "散乱电风扇轮动",
}


def _is_index_symbol(symbol: str) -> bool:
    """True when *symbol* is an A-share market index rather than an equity."""
    sym = symbol.strip().upper()
    if not sym or sym in _INDEX_CODES:
        return True
    code, _, suffix = sym.partition(".")
    if suffix == "SH" and code.startswith("000"):
        return True
    if suffix == "SZ" and code.startswith("399"):
        return True
    if suffix == "BJ" and code.startswith("899"):
        return True
    return False


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if np.isfinite(num) else None


def _opt_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        if isinstance(value, float) and not np.isfinite(value):
            return default
        return int(value)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class BreadthSnapshot:
    """Cross-sectional breadth, sentiment cycle & crowding snapshot for one session."""

    as_of: str
    sample_size: int
    sufficient_sample: bool
    adv_ratio: float | None = None
    above_ma20_ratio: float | None = None
    limit_up_count: int = 0
    limit_down_count: int = 0
    prev_limit_up_count: int = 0
    prev_limit_up_premium: float | None = None
    volume_ma20_ratio: float | None = None
    median_return: float | None = None
    # Relay & sentiment cycle extensions
    broken_board_count: int = 0
    broken_board_rate: float | None = None
    max_streak: int = 0
    streak_2plus_count: int = 0
    promo_1to2_rate: float | None = None
    promo_2plus_rate: float | None = None
    prev_lu_open_premium: float | None = None
    prev_lu_intraday_fade: float | None = None
    nuclear_rate: float | None = None
    # Capital crowding & huddle concentration extensions
    total_amount: float | None = None
    top1pct_amount_share: float | None = None
    top5pct_amount_share: float | None = None
    crowding_pctl_60d: float | None = None
    crowding_delta_5d: float | None = None
    huddle_core_count: int = 0
    huddle_core_ret: float | None = None
    huddle_excess_ret: float | None = None
    huddle_up_ratio: float | None = None
    # Dual-track state machine + legacy compatible gates
    cycle_phase: CyclePhase = "neutral"
    huddle_state: HuddleState = "rotation_chop"
    state: BreadthState = "neutral"
    stance_cap: StanceCap = "full"
    score: float = 0.5
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def allows_bear_huddle_watch(self) -> bool:
        """Option B gate: true when weak-market huddle is genuinely active & safe."""
        return (
            self.sufficient_sample
            and self.huddle_state == "huddle_active"
            and self.cycle_phase not in ("ebbing", "ice_point")
            and self.state != "cold"
            and self.stance_cap != "none"
        )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> BreadthSnapshot | None:
        if not isinstance(raw, Mapping):
            return None
        as_of = str(raw.get("as_of") or raw.get("date") or "").strip()[:10]
        if not as_of:
            return None
        state = str(raw.get("state") or "neutral").strip().lower()
        if state not in _VALID_STATES:
            state = "neutral"
        stance_cap = str(raw.get("stance_cap") or "full").strip().lower()
        if stance_cap not in _VALID_CAPS:
            stance_cap = "full"
        cycle_phase = str(raw.get("cycle_phase") or "neutral").strip().lower()
        if cycle_phase not in _VALID_CYCLES:
            cycle_phase = "neutral"
        huddle_state = str(raw.get("huddle_state") or "rotation_chop").strip().lower()
        if huddle_state not in _VALID_HUDDLES:
            huddle_state = "rotation_chop"

        score_val = _opt_float(raw.get("score"))
        return cls(
            as_of=as_of,
            sample_size=_opt_int(raw.get("sample_size"), 0),
            sufficient_sample=bool(raw.get("sufficient_sample", False)),
            adv_ratio=_opt_float(raw.get("adv_ratio")),
            above_ma20_ratio=_opt_float(raw.get("above_ma20_ratio")),
            limit_up_count=_opt_int(raw.get("limit_up_count"), 0),
            limit_down_count=_opt_int(raw.get("limit_down_count"), 0),
            prev_limit_up_count=_opt_int(raw.get("prev_limit_up_count"), 0),
            prev_limit_up_premium=_opt_float(raw.get("prev_limit_up_premium")),
            volume_ma20_ratio=_opt_float(raw.get("volume_ma20_ratio")),
            median_return=_opt_float(raw.get("median_return")),
            broken_board_count=_opt_int(raw.get("broken_board_count"), 0),
            broken_board_rate=_opt_float(raw.get("broken_board_rate")),
            max_streak=_opt_int(raw.get("max_streak"), 0),
            streak_2plus_count=_opt_int(raw.get("streak_2plus_count"), 0),
            promo_1to2_rate=_opt_float(raw.get("promo_1to2_rate")),
            promo_2plus_rate=_opt_float(raw.get("promo_2plus_rate")),
            prev_lu_open_premium=_opt_float(raw.get("prev_lu_open_premium")),
            prev_lu_intraday_fade=_opt_float(raw.get("prev_lu_intraday_fade")),
            nuclear_rate=_opt_float(raw.get("nuclear_rate")),
            total_amount=_opt_float(raw.get("total_amount")),
            top1pct_amount_share=_opt_float(raw.get("top1pct_amount_share")),
            top5pct_amount_share=_opt_float(raw.get("top5pct_amount_share")),
            crowding_pctl_60d=_opt_float(raw.get("crowding_pctl_60d")),
            crowding_delta_5d=_opt_float(raw.get("crowding_delta_5d")),
            huddle_core_count=_opt_int(raw.get("huddle_core_count"), 0),
            huddle_core_ret=_opt_float(raw.get("huddle_core_ret")),
            huddle_excess_ret=_opt_float(raw.get("huddle_excess_ret")),
            huddle_up_ratio=_opt_float(raw.get("huddle_up_ratio")),
            cycle_phase=cycle_phase,  # type: ignore[arg-type]
            huddle_state=huddle_state,  # type: ignore[arg-type]
            state=state,  # type: ignore[arg-type]
            stance_cap=stance_cap,  # type: ignore[arg-type]
            score=float(score_val if score_val is not None else 0.5),
            summary=str(raw.get("summary") or ""),
        )


def _vectorized_price_band(symbols: pd.Series, is_st: np.ndarray) -> np.ndarray:
    """Vectorized daily price band (0.05 / 0.10 / 0.20 / 0.30) matching ``tradability``."""
    s = symbols.astype(str).str.strip().str.upper()
    parts = s.str.partition(".")
    code = parts[0]
    suffix = parts[2]

    is_bse = (suffix == "BJ") | (
        (code.str.len() == 6) & code.str.startswith(("8", "4", "92"))
    )
    is_growth = code.str.startswith(("300", "301", "688"))

    band = np.full(len(s), 0.10, dtype=float)
    band = np.where(is_growth.to_numpy(dtype=bool), 0.20, band)
    band = np.where(is_bse.to_numpy(dtype=bool), 0.30, band)
    band = np.where(is_st, 0.05, band)
    return band


def _round_cent_vec(values: np.ndarray) -> np.ndarray:
    """Vectorized half-up rounding to 0.01 RMB ticks for positive price arrays."""
    out = np.full_like(values, np.nan, dtype=float)
    valid = np.isfinite(values) & (values > 0)
    out[valid] = np.floor(values[valid] * 100.0 + 0.5 + 1e-9) / 100.0
    return out


def build_market_breadth_panel(
    bars_df: pd.DataFrame,
    tradability_df: pd.DataFrame | None = None,
    *,
    min_sample: int = MIN_SAMPLE_FOR_GATE,
    prior_top5_shares: Sequence[float] | None = None,
) -> pd.DataFrame:
    """Vectorized derivation of daily ``market_breadth`` rows from long-format bars.

    Args:
        bars_df: Long-format daily bars with ``symbol, date, close`` and optional
            ``open, high, low, volume, amount, pre_close, adj_factor``.
        tradability_df: Optional ``tradability`` rows (``symbol, date, is_suspended,
            is_st, pre_close, limit_up, limit_down, band_mismatch``).
        min_sample: Cross-sectional minimum symbols before ``sufficient_sample`` is True.
        prior_top5_shares: Optional trailing ``top5pct_amount_share`` values from
            earlier settled sessions so a short in-memory ``data_map`` still gets
            a calibrated 60-day crowding percentile.

    Returns:
        DataFrame matching ``REGISTRY["market_breadth"].column_names`` sorted by ``date``.
    """
    from src.data.registry import spec as get_spec

    target_cols = list(get_spec(DATASET).column_names)
    if bars_df is None or bars_df.empty or "symbol" not in bars_df.columns or "close" not in bars_df.columns:
        return pd.DataFrame(columns=target_cols)

    work = bars_df.copy()
    work["symbol"] = work["symbol"].astype(str).str.strip().str.upper()
    # Filter out market indices so index notional never distorts stock concentration.
    idx_mask = work["symbol"].map(_is_index_symbol).to_numpy(dtype=bool)
    work = work.loc[~idx_mask]
    if work.empty:
        return pd.DataFrame(columns=target_cols)

    parsed_dates = pd.to_datetime(work["date"], errors="coerce")
    work = work.loc[parsed_dates.notna()].copy()
    if work.empty:
        return pd.DataFrame(columns=target_cols)
    work["date"] = parsed_dates.loc[work.index].dt.strftime("%Y-%m-%d")

    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    work = work.loc[np.isfinite(work["close"]) & (work["close"] > 0)].copy()
    if work.empty:
        return pd.DataFrame(columns=target_cols)

    has_volume_col = "volume" in work.columns
    if has_volume_col:
        work["volume"] = pd.to_numeric(work["volume"], errors="coerce")
        # Exclude halted/zero-volume rows when volume is supplied.
        has_any_vol = work["volume"].notna().any()
        if has_any_vol:
            work = work.loc[np.isfinite(work["volume"]) & (work["volume"] > 0)].copy()
    else:
        work["volume"] = np.nan

    if work.empty:
        return pd.DataFrame(columns=target_cols)

    for opt_col in ("open", "high", "low", "amount", "pre_close", "adj_factor"):
        if opt_col in work.columns:
            work[opt_col] = pd.to_numeric(work[opt_col], errors="coerce")
        else:
            work[opt_col] = np.nan

    work = work.sort_values(["symbol", "date"], kind="mergesort").drop_duplicates(
        subset=["symbol", "date"], keep="last"
    )

    if tradability_df is not None and not tradability_df.empty:
        tdf = tradability_df.copy()
        tdf["symbol"] = tdf["symbol"].astype(str).str.strip().str.upper()
        t_dates = pd.to_datetime(tdf["date"], errors="coerce")
        tdf = tdf.loc[t_dates.notna()].copy()
        tdf["date"] = t_dates.loc[tdf.index].dt.strftime("%Y-%m-%d")
        keep_t = ["symbol", "date"]
        rename_t: dict[str, str] = {}
        for col, alias in (
            ("is_suspended", "_t_susp"),
            ("is_st", "_t_st"),
            ("pre_close", "_t_pre_close"),
            ("limit_up", "_t_lu"),
            ("limit_down", "_t_ld"),
            ("band_mismatch", "_t_mismatch"),
        ):
            if col in tdf.columns:
                keep_t.append(col)
                rename_t[col] = alias
        tdf = (
            tdf[keep_t]
            .drop_duplicates(subset=["symbol", "date"], keep="last")
            .rename(columns=rename_t)
        )
        work = work.merge(tdf, on=["symbol", "date"], how="left")
        if "_t_susp" in work.columns:
            susp = work["_t_susp"].eq(True).to_numpy(dtype=bool)
            work = work.loc[~susp].copy()

    if work.empty:
        return pd.DataFrame(columns=target_cols)

    work = work.reset_index(drop=True)
    m = len(work)
    idx_arr = np.arange(m, dtype=np.int64)
    sym_arr = work["symbol"].to_numpy()
    same_sym = np.zeros(m, dtype=bool)
    if m > 1:
        same_sym[1:] = sym_arr[1:] == sym_arr[:-1]

    sym_start = np.maximum.accumulate(np.where(~same_sym, idx_arr, 0))
    sym_pos = idx_arr - sym_start

    close_arr = work["close"].to_numpy(dtype=float)
    open_arr = work["open"].to_numpy(dtype=float)
    high_arr = work["high"].to_numpy(dtype=float)
    vol_arr = work["volume"].to_numpy(dtype=float)
    amt_raw = work["amount"].to_numpy(dtype=float)

    # Forward/backward fill adj_factor within each symbol for QFQ trend checks.
    adj_series = work["adj_factor"].where(work["adj_factor"] > 0)
    if adj_series.notna().any():
        adj_filled = (
            adj_series.groupby(work["symbol"], sort=False)
            .ffill()
            .groupby(work["symbol"], sort=False)
            .bfill()
            .fillna(1.0)
            .to_numpy(dtype=float)
        )
    else:
        adj_filled = np.ones(m, dtype=float)
    qfq_close = close_arr * adj_filled

    prev_close_lag = np.where(same_sym, np.roll(close_arr, 1), np.nan)
    prev_adj_lag = np.where(same_sym, np.roll(adj_filled, 1), np.nan)
    raw_pre = work["pre_close"].to_numpy(dtype=float)
    if "_t_pre_close" in work.columns and "_t_mismatch" in work.columns:
        t_pre = pd.to_numeric(work["_t_pre_close"], errors="coerce").to_numpy(dtype=float)
        t_mis = work["_t_mismatch"].eq(True).to_numpy(dtype=bool)
        valid_t_pre = np.isfinite(t_pre) & (t_pre > 0) & (~t_mis)
        raw_pre = np.where(np.isfinite(raw_pre) & (raw_pre > 0), raw_pre, np.where(valid_t_pre, t_pre, np.nan))

    has_explicit_pre = np.isfinite(raw_pre) & (raw_pre > 0)
    eff_pre_close = np.where(has_explicit_pre, raw_pre, prev_close_lag)

    # True when the previous stored row for this symbol is genuinely T-1 (guards
    # against partial-ingest gaps where a missing Friday would link Thursday -> Monday).
    adj_unchanged = np.isfinite(prev_adj_lag) & (np.abs(adj_filled - prev_adj_lag) <= 1e-6 * np.maximum(adj_filled, 1.0))
    pre_matches_lag = (
        (~has_explicit_pre)
        | (~adj_unchanged)
        | (
            np.isfinite(prev_close_lag)
            & (np.abs(prev_close_lag - raw_pre) <= np.maximum(0.02, raw_pre * 0.005))
        )
    )
    contiguous_prev = same_sym & pre_matches_lag

    valid_ret = np.isfinite(eff_pre_close) & (eff_pre_close > 0)
    ret_arr = np.where(valid_ret, close_arr / eff_pre_close - 1.0, np.nan)
    open_valid = valid_ret & np.isfinite(open_arr) & (open_arr > 0)
    open_ret_arr = np.where(open_valid, open_arr / eff_pre_close - 1.0, np.nan)

    # Guard against unadjusted corporate-action jumps or unbanded IPO day-1 moves.
    unbanded_outlier = valid_ret & (np.abs(ret_arr) > 0.31)

    is_st = (
        work["_t_st"].eq(True).to_numpy(dtype=bool)
        if "_t_st" in work.columns
        else np.zeros(m, dtype=bool)
    )
    band = _vectorized_price_band(work["symbol"], is_st)
    lu_price = _round_cent_vec(eff_pre_close * (1.0 + band))
    ld_price = _round_cent_vec(eff_pre_close * (1.0 - band))

    if "_t_lu" in work.columns and "_t_ld" in work.columns:
        t_lu = pd.to_numeric(work["_t_lu"], errors="coerce").to_numpy(dtype=float)
        t_ld = pd.to_numeric(work["_t_ld"], errors="coerce").to_numpy(dtype=float)
        t_mis = (
            work["_t_mismatch"].eq(True).to_numpy(dtype=bool)
            if "_t_mismatch" in work.columns
            else np.zeros(m, dtype=bool)
        )
        use_panel_band = np.isfinite(t_lu) & (t_lu > 0) & np.isfinite(t_ld) & (t_ld > 0) & (~t_mis)
        lu_price = np.where(use_panel_band, t_lu, lu_price)
        ld_price = np.where(use_panel_band, t_ld, ld_price)

    lu_tol = np.maximum(0.005, lu_price * 0.0005)
    ld_tol = np.maximum(0.005, ld_price * 0.0005)
    band_ok = valid_ret & (~unbanded_outlier) & np.isfinite(lu_price) & np.isfinite(ld_price)

    is_lu = band_ok & (close_arr >= lu_price - lu_tol)
    is_ld = band_ok & (close_arr <= ld_price + ld_tol)
    has_high = np.isfinite(high_arr) & (high_arr > 0)
    is_broken = band_ok & has_high & (high_arr >= lu_price - lu_tol) & (~is_lu)

    # Vectorized consecutive limit-up streak per symbol (resets on missing session gaps too).
    anchor = np.where(~is_lu, idx_arr, np.where(~contiguous_prev, idx_arr - 1, -2))
    last_anchor = np.maximum.accumulate(anchor)
    streak = (idx_arr - last_anchor).astype(np.int32)
    prev_streak = np.where(contiguous_prev, np.roll(streak, 1), 0)
    prev_is_st = np.where(contiguous_prev, np.roll(is_st, 1), False)

    # Vectorized 20-bar QFQ MA20 and 20-bar volume MA20.
    lag19_idx = np.maximum(idx_arr - 19, 0)
    lag20_idx = np.maximum(idx_arr - 20, 0)
    qfq_csum = np.cumsum(np.insert(qfq_close, 0, 0.0))
    ma20_qfq = np.where(
        sym_pos >= 19,
        (qfq_csum[idx_arr + 1] - qfq_csum[lag19_idx]) / 20.0,
        np.nan,
    )
    above_ma20 = np.where(np.isfinite(ma20_qfq), (qfq_close >= ma20_qfq).astype(float), np.nan)

    vol_clean = np.where(np.isfinite(vol_arr) & (vol_arr > 0), vol_arr, 0.0)
    vol_valid_cnt = np.cumsum(np.insert((np.isfinite(vol_arr) & (vol_arr > 0)).astype(np.int32), 0, 0))
    vol_csum = np.cumsum(np.insert(vol_clean, 0, 0.0))
    v_cnt_20 = np.where(sym_pos >= 19, vol_valid_cnt[idx_arr + 1] - vol_valid_cnt[lag19_idx], 0)
    vol_ma20 = np.where(
        (sym_pos >= 19) & (v_cnt_20 >= 10),
        (vol_csum[idx_arr + 1] - vol_csum[lag19_idx]) / np.maximum(v_cnt_20, 1),
        np.nan,
    )

    # Per-row effective turnover amount: prefer explicit amount (RMB), fallback to close * volume * 100.
    amt_explicit_ok = np.isfinite(amt_raw) & (amt_raw > 0)
    amt_fallback = np.where(
        np.isfinite(vol_arr) & (vol_arr > 0),
        close_arr * vol_arr * 100.0,
        np.nan,
    )
    row_amt_est = np.where(amt_explicit_ok, amt_raw, amt_fallback)
    amt_est_clean = np.where(np.isfinite(row_amt_est) & (row_amt_est > 0), row_amt_est, 0.0)
    amt_est_valid = np.cumsum(np.insert((np.isfinite(row_amt_est) & (row_amt_est > 0)).astype(np.int32), 0, 0))
    amt_csum = np.cumsum(np.insert(amt_est_clean, 0, 0.0))

    # Ex-ante (T-1) 20-day average amount & T-1 trend status (strictly causal: uses [i-20 .. i-1] only!).
    prev_amt_cnt = np.where(sym_pos >= 20, amt_est_valid[idx_arr] - amt_est_valid[lag20_idx], 0)
    prev_amt_ma20 = np.where(
        (sym_pos >= 20) & (prev_amt_cnt >= 10),
        (amt_csum[idx_arr] - amt_csum[lag20_idx]) / np.maximum(prev_amt_cnt, 1),
        np.nan,
    )
    prev_qfq = np.where(same_sym, np.roll(qfq_close, 1), np.nan)
    prev_ma20_qfq = np.where(same_sym, np.roll(ma20_qfq, 1), np.nan)
    lag20_qfq = np.where(sym_pos >= 20, qfq_close[np.maximum(idx_arr - 20, 0)], np.nan)
    ex_ante_trend_up = (
        (sym_pos >= 20)
        & np.isfinite(prev_qfq)
        & np.isfinite(prev_ma20_qfq)
        & np.isfinite(lag20_qfq)
        & (prev_qfq >= prev_ma20_qfq)
        & (prev_qfq > lag20_qfq)
    )

    work["_ret"] = ret_arr
    work["_open_ret"] = open_ret_arr
    work["_unbanded"] = unbanded_outlier
    work["_is_st"] = is_st
    work["_prev_st"] = prev_is_st
    work["_is_lu"] = is_lu
    work["_is_ld"] = is_ld
    work["_is_broken"] = is_broken
    work["_streak"] = streak
    work["_prev_streak"] = prev_streak
    work["_above_ma20"] = above_ma20
    work["_vol"] = vol_arr
    work["_vol_ma20"] = vol_ma20
    work["_amt_raw"] = amt_raw
    work["_amt_fb"] = amt_fallback
    work["_prev_amt_ma20"] = prev_amt_ma20
    work["_ex_ante_trend"] = ex_ante_trend_up
    work["_intraday_dd"] = np.where(has_high, close_arr / high_arr - 1.0, np.nan)

    # Group by session date and compute cross-sectional indicators in chronological order.
    vintage_ts = pd.Timestamp(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    top5_history: list[float] = [
        float(x) for x in (prior_top5_shares or []) if x is not None and np.isfinite(x)
    ]
    pctl_history: list[float | None] = []
    recent_full_sizes: list[int] = []
    out_rows: list[dict[str, Any]] = []

    for session_date, grp in work.groupby("date", sort=True):
        rets_all = grp["_ret"].to_numpy(dtype=float)
        unbanded_g = grp["_unbanded"].to_numpy(dtype=bool)
        valid_r_mask = np.isfinite(rets_all) & (~unbanded_g)
        rets = rets_all[valid_r_mask]
        n = int(len(rets))
        if n == 0:
            continue

        # Detect partial-ingest days in the lake (e.g. 150 watchlist names on a day
        # when the trailing universe is ~5,500 names) so incomplete cross-sections
        # neither trigger false market vetoes nor corrupt 60-day crowding percentiles.
        partial_coverage = False
        median_baseline = 0
        if len(recent_full_sizes) >= 3:
            median_baseline = int(np.median(recent_full_sizes[-10:]))
            if median_baseline >= 500 and n < int(median_baseline * 0.50):
                partial_coverage = True

        sufficient = (n >= max(1, int(min_sample))) and (not partial_coverage)
        if not partial_coverage and n >= max(1, int(min_sample)):
            recent_full_sizes.append(n)

        adv_ratio = round(float(np.mean(rets > 0.0)), 4)
        median_ret = round(float(np.median(rets)), 4)

        ma_vals = grp["_above_ma20"].to_numpy(dtype=float)
        ma_valid = ma_vals[np.isfinite(ma_vals)]
        above_ma20_ratio = round(float(np.mean(ma_valid)), 4) if len(ma_valid) > 0 else None

        v_now = grp["_vol"].to_numpy(dtype=float)
        v_ma = grp["_vol_ma20"].to_numpy(dtype=float)
        v_pair = np.isfinite(v_now) & (v_now > 0) & np.isfinite(v_ma) & (v_ma > 0)
        vol_ratio = (
            round(float(np.sum(v_now[v_pair]) / np.sum(v_ma[v_pair])), 4)
            if np.any(v_pair)
            else None
        )

        is_lu_g = grp["_is_lu"].to_numpy(dtype=bool)
        is_ld_g = grp["_is_ld"].to_numpy(dtype=bool)
        is_brk_g = grp["_is_broken"].to_numpy(dtype=bool)
        is_st_g = grp["_is_st"].to_numpy(dtype=bool)
        streak_g = grp["_streak"].to_numpy(dtype=np.int32)
        prev_streak_g = grp["_prev_streak"].to_numpy(dtype=np.int32)
        prev_st_g = grp["_prev_st"].to_numpy(dtype=bool)

        lu_cnt = int(np.sum(is_lu_g))
        ld_cnt = int(np.sum(is_ld_g))
        brk_cnt = int(np.sum(is_brk_g))
        touch_cnt = lu_cnt + brk_cnt
        brk_rate = round(brk_cnt / touch_cnt, 4) if touch_cnt >= 5 else None

        non_st_streaks = streak_g[~is_st_g]
        max_streak = int(np.max(non_st_streaks)) if len(non_st_streaks) > 0 else 0
        streak_2plus_cnt = int(np.sum(non_st_streaks >= 2))

        # Relay promotions (non-ST) & yesterday limit-up follow-through.
        prev_1_mask = (prev_streak_g == 1) & (~prev_st_g) & valid_r_mask
        prev_2p_mask = (prev_streak_g >= 2) & (~prev_st_g) & valid_r_mask
        promo_1to2 = (
            round(float(np.mean(is_lu_g[prev_1_mask])), 4)
            if np.sum(prev_1_mask) >= 3
            else None
        )
        promo_2plus = (
            round(float(np.mean(is_lu_g[prev_2p_mask])), 4)
            if np.sum(prev_2p_mask) >= 2
            else None
        )

        prev_lu_mask = (prev_streak_g >= 1) & valid_r_mask
        prev_lu_cnt = int(np.sum(prev_lu_mask))
        prev_lu_close_prem: float | None = None
        prev_lu_open_prem: float | None = None
        prev_lu_fade: float | None = None
        nuclear_rate: float | None = None
        if prev_lu_cnt > 0:
            f_rets = rets_all[prev_lu_mask]
            prev_lu_close_prem = round(float(np.mean(f_rets)), 4)
            open_rets_sub = grp["_open_ret"].to_numpy(dtype=float)[prev_lu_mask]
            open_rets_valid = open_rets_sub[np.isfinite(open_rets_sub)]
            if len(open_rets_valid) > 0:
                prev_lu_open_prem = round(float(np.mean(open_rets_valid)), 4)
                prev_lu_fade = round(prev_lu_close_prem - prev_lu_open_prem, 4)
            dd_sub = grp["_intraday_dd"].to_numpy(dtype=float)[prev_lu_mask]
            nuke_hits = (f_rets <= -0.07) | (np.isfinite(dd_sub) & (dd_sub <= -0.10))
            nuclear_rate = round(float(np.mean(nuke_hits)), 4)

        # Capital concentration: enforce single-unit consistency across the session.
        a_raw = grp["_amt_raw"].to_numpy(dtype=float)
        a_fb = grp["_amt_fb"].to_numpy(dtype=float)
        raw_cov = float(np.mean(np.isfinite(a_raw) & (a_raw > 0)))
        session_amt = a_raw if raw_cov >= 0.85 else a_fb
        valid_amt = session_amt[np.isfinite(session_amt) & (session_amt > 0)]

        total_amount: float | None = None
        top1_share: float | None = None
        top5_share: float | None = None
        crowding_pctl: float | None = None
        crowding_delta: float | None = None

        if len(valid_amt) >= max(10, min(20, n)):
            tot = float(np.sum(valid_amt))
            if tot > 0:
                total_amount = round(tot, 2)
                sorted_amt = np.sort(valid_amt)[::-1]
                k1 = max(1, int(np.ceil(len(sorted_amt) * 0.01)))
                k5 = max(1, int(np.ceil(len(sorted_amt) * 0.05)))
                top1_share = round(float(np.sum(sorted_amt[:k1]) / tot), 4)
                top5_share = round(float(np.sum(sorted_amt[:k5]) / tot), 4)

                if not partial_coverage:
                    top5_history.append(top5_share)
                    win60 = top5_history[-60:]
                    if len(win60) >= 15:
                        arr60 = np.asarray(win60, dtype=float)
                        crowding_pctl = round(float(np.mean(arr60 <= top5_share)), 4)
                    if len(top5_history) >= 6:
                        crowding_delta = round(top5_share - top5_history[-6], 4)

        if not partial_coverage:
            pctl_history.append(crowding_pctl)

        # Ex-ante active trend core pool H_{t-1} excess performance on T.
        p_amt20 = grp["_prev_amt_ma20"].to_numpy(dtype=float)
        ex_trend = grp["_ex_ante_trend"].to_numpy(dtype=bool)
        elig_liq = valid_r_mask & np.isfinite(p_amt20) & (p_amt20 > 0)

        huddle_cnt = 0
        huddle_ret: float | None = None
        huddle_excess: float | None = None
        huddle_up: float | None = None
        if int(np.sum(elig_liq)) >= 15:
            liq_vals = p_amt20[elig_liq]
            k_core = max(5, int(np.ceil(len(liq_vals) * 0.05)))
            thresh = float(np.partition(liq_vals, -min(k_core, len(liq_vals)))[-min(k_core, len(liq_vals))])
            core_mask = elig_liq & (p_amt20 >= thresh) & ex_trend
            huddle_cnt = int(np.sum(core_mask))
            if huddle_cnt >= 3:
                core_rets = rets_all[core_mask]
                huddle_ret = round(float(np.median(core_rets)), 4)
                huddle_excess = round(huddle_ret - median_ret, 4)
                huddle_up = round(float(np.mean(core_rets > 0.0)), 4)

        recent_high_crowding = any(
            p is not None and p >= 0.75 for p in pctl_history[-5:]
        )

        cycle_phase, huddle_state, state, stance_cap, score = _classify_regime_and_huddle(
            sufficient=sufficient,
            sample_size=n,
            adv_ratio=adv_ratio,
            above_ma20_ratio=above_ma20_ratio,
            limit_up_count=lu_cnt,
            limit_down_count=ld_cnt,
            broken_board_rate=brk_rate,
            max_streak=max_streak,
            prev_lu_open_premium=prev_lu_open_prem,
            prev_lu_close_premium=prev_lu_close_prem,
            prev_lu_intraday_fade=prev_lu_fade,
            nuclear_rate=nuclear_rate,
            vol_ratio=vol_ratio,
            crowding_pctl_60d=crowding_pctl,
            crowding_delta_5d=crowding_delta,
            recent_high_crowding=recent_high_crowding,
            huddle_core_count=huddle_cnt,
            huddle_core_ret=huddle_ret,
            huddle_excess_ret=huddle_excess,
            huddle_up_ratio=huddle_up,
        )
        summary = _build_summary(
            state=state,
            cycle_phase=cycle_phase,
            huddle_state=huddle_state,
            sufficient=sufficient,
            partial_coverage=partial_coverage,
            median_baseline=median_baseline,
            sample_size=n,
            adv_ratio=adv_ratio,
            above_ma20_ratio=above_ma20_ratio,
            limit_up_count=lu_cnt,
            limit_down_count=ld_cnt,
            broken_board_rate=brk_rate,
            max_streak=max_streak,
            prev_lu_premium=prev_lu_close_prem,
            nuclear_rate=nuclear_rate,
            vol_ratio=vol_ratio,
            top5_share=top5_share,
            crowding_pctl_60d=crowding_pctl,
            huddle_excess_ret=huddle_excess,
        )

        out_rows.append(
            {
                "date": str(session_date),
                "sample_size": n,
                "sufficient_sample": sufficient,
                "adv_ratio": adv_ratio,
                "above_ma20_ratio": above_ma20_ratio,
                "median_return": median_ret,
                "volume_ma20_ratio": vol_ratio,
                "limit_up_count": lu_cnt,
                "limit_down_count": ld_cnt,
                "broken_board_count": brk_cnt,
                "broken_board_rate": brk_rate,
                "max_streak": max_streak,
                "streak_2plus_count": streak_2plus_cnt,
                "promo_1to2_rate": promo_1to2,
                "promo_2plus_rate": promo_2plus,
                "prev_limit_up_count": prev_lu_cnt,
                "prev_lu_open_premium": prev_lu_open_prem,
                "prev_limit_up_premium": prev_lu_close_prem,
                "prev_lu_intraday_fade": prev_lu_fade,
                "nuclear_rate": nuclear_rate,
                "total_amount": total_amount,
                "top1pct_amount_share": top1_share,
                "top5pct_amount_share": top5_share,
                "crowding_pctl_60d": crowding_pctl,
                "crowding_delta_5d": crowding_delta,
                "huddle_core_count": huddle_cnt,
                "huddle_core_ret": huddle_ret,
                "huddle_excess_ret": huddle_excess,
                "huddle_up_ratio": huddle_up,
                "cycle_phase": cycle_phase,
                "huddle_state": huddle_state,
                "state": state,
                "stance_cap": stance_cap,
                "score": round(score, 4),
                "summary": summary,
                "vintage": vintage_ts,
            }
        )

    if not out_rows:
        return pd.DataFrame(columns=target_cols)
    return pd.DataFrame(out_rows)[target_cols]


def snapshot_from_panel_row(row: Mapping[str, Any]) -> BreadthSnapshot:
    """Convert one ``market_breadth`` table row into a :class:`BreadthSnapshot`."""
    payload = dict(row)
    payload.setdefault("as_of", payload.get("date"))
    snap = BreadthSnapshot.from_dict(payload)
    if snap is None:
        raise ValueError(f"invalid market_breadth row: {row!r}")
    return snap


def compute_breadth_from_map(
    data_map: Mapping[str, pd.DataFrame] | None,
    *,
    as_of: str,
    min_sample: int = MIN_SAMPLE_FOR_GATE,
    prior_top5_shares: Sequence[float] | None = None,
) -> BreadthSnapshot:
    """Compute cross-sectional breadth, cycle & huddle snapshot on or before ``as_of``."""
    if not data_map:
        return BreadthSnapshot(
            as_of=as_of,
            sample_size=0,
            sufficient_sample=False,
            summary="尚无截面行情样本，赚钱效应按中性处理。",
        )

    cutoff = pd.Timestamp(as_of).normalize()
    # Retain up to 90 sessions up to cutoff per symbol so 60-day crowding percentile
    # and 20-day ex-ante core huddle pool are computed causally in one vectorized pass.
    parts: list[pd.DataFrame] = []
    wanted = ["open", "high", "low", "close", "volume", "amount", "pre_close", "adj_factor"]

    for raw_symbol, frame in data_map.items():
        symbol = str(raw_symbol or "").strip().upper()
        if not symbol or _is_index_symbol(symbol) or frame is None or getattr(frame, "empty", True):
            continue
        if "close" not in frame.columns:
            continue
        idx = pd.to_datetime(frame.index, errors="coerce").normalize()
        valid_idx = idx.notna() & (idx <= cutoff)
        if int(np.sum(valid_idx)) < 2:
            continue
        sub = frame.loc[valid_idx].tail(95).copy()
        sub_dates = idx[valid_idx][-len(sub) :]
        present = [c for c in wanted if c in sub.columns]
        slim = sub[present].copy()
        slim["symbol"] = symbol
        slim["date"] = sub_dates
        parts.append(slim)

    if not parts:
        return BreadthSnapshot(
            as_of=as_of,
            sample_size=0,
            sufficient_sample=False,
            summary="无有效交易截面样本，赚钱效应按中性处理。",
        )

    long_bars = pd.concat(parts, ignore_index=True)
    panel = build_market_breadth_panel(
        long_bars,
        min_sample=min_sample,
        prior_top5_shares=prior_top5_shares,
    )
    if panel.empty:
        return BreadthSnapshot(
            as_of=as_of,
            sample_size=0,
            sufficient_sample=False,
            summary="无有效交易截面样本，赚钱效应按中性处理。",
        )

    last_row = panel.iloc[-1].to_dict()
    last_row["as_of"] = as_of
    return snapshot_from_panel_row(last_row)


def load_breadth_from_lake(
    as_of: str,
    *,
    min_sample: int = MIN_SAMPLE_FOR_GATE,
) -> BreadthSnapshot | None:
    """Read ``market_breadth`` from the local lake, falling back to ``bars_daily`` derivation.

    Never touches the network; returns ``None`` when the lake has insufficient coverage.
    """
    clean_date = str(as_of or "").strip()[:10]
    if not clean_date:
        return None
    try:
        from src.data.lake import dataset_exists, read_dataset

        if dataset_exists(DATASET):
            cached = read_dataset(
                DATASET,
                where=('"date" <= ?', [clean_date]),
            )
            if cached is not None and not cached.empty and "date" in cached.columns:
                cached = cached.sort_values("date")
                row = cached.iloc[-1].to_dict()
                snap = snapshot_from_panel_row(row)
                # Use stored row directly when it matches clean_date (or is within 5 days
                # and bars_daily has no newer session).
                if snap.sufficient_sample and str(row.get("date")) == clean_date:
                    return snap

        if not dataset_exists("bars_daily"):
            return None
        end_ts = pd.Timestamp(clean_date).normalize()
        start_ts = end_ts - pd.Timedelta(days=140)
        years = sorted({start_ts.year, end_ts.year})
        frame = read_dataset(
            "bars_daily",
            filters={"year": years},
            where=('"date" >= ? AND "date" <= ?', [start_ts, end_ts]),
        )
        trad_df: pd.DataFrame | None = None
        if dataset_exists("tradability"):
            trad_df = read_dataset(
                "tradability",
                filters={"year": years},
                where=('"date" >= ? AND "date" <= ?', [start_ts.strftime("%Y-%m-%d"), clean_date]),
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("lake breadth read skipped: %s", exc)
        return None

    if frame is None or frame.empty or "symbol" not in frame.columns:
        return None

    panel = build_market_breadth_panel(frame, tradability_df=trad_df, min_sample=min_sample)
    if panel.empty:
        return None
    snap = snapshot_from_panel_row(panel.iloc[-1].to_dict())
    return snap if snap.sufficient_sample else None


def load_breadth_series_from_lake(
    *,
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    """Load the persisted ``market_breadth`` daily time series for research/backtests."""
    from src.data.lake import dataset_exists, read_dataset

    if not dataset_exists(DATASET):
        return pd.DataFrame()
    clauses: list[str] = []
    params: list[object] = []
    if start:
        clauses.append('"date" >= ?')
        params.append(str(start)[:10])
    if end:
        clauses.append('"date" <= ?')
        params.append(str(end)[:10])
    where = (" AND ".join(clauses), params) if clauses else None
    df = read_dataset(DATASET, where=where)
    if df is None or df.empty:
        return pd.DataFrame()
    return df.sort_values("date").reset_index(drop=True)


def _classify_regime_and_huddle(
    *,
    sufficient: bool,
    sample_size: int,
    adv_ratio: float,
    above_ma20_ratio: float | None,
    limit_up_count: int,
    limit_down_count: int,
    broken_board_rate: float | None,
    max_streak: int,
    prev_lu_open_premium: float | None,
    prev_lu_close_premium: float | None,
    prev_lu_intraday_fade: float | None,
    nuclear_rate: float | None,
    vol_ratio: float | None,
    crowding_pctl_60d: float | None,
    crowding_delta_5d: float | None,
    recent_high_crowding: bool,
    huddle_core_count: int,
    huddle_core_ret: float | None,
    huddle_excess_ret: float | None,
    huddle_up_ratio: float | None,
) -> tuple[CyclePhase, HuddleState, BreadthState, StanceCap, float]:
    """Deterministic dual-track classifier: 5-phase sentiment cycle & 4-state crowding."""
    ma20 = above_ma20_ratio if above_ma20_ratio is not None else adv_ratio
    lu_total = limit_up_count + limit_down_count
    lu_share = (limit_up_count / lu_total) if lu_total > 0 else 0.5
    prem_score = 0.5
    if prev_lu_close_premium is not None:
        prem_score = float(np.clip(0.5 + prev_lu_close_premium * 10.0, 0.0, 1.0))

    raw_score = 0.38 * adv_ratio + 0.28 * ma20 + 0.16 * lu_share + 0.18 * prem_score
    if nuclear_rate is not None and nuclear_rate >= 0.20:
        raw_score -= 0.12 * min(1.0, nuclear_rate / 0.40)
    if broken_board_rate is not None and broken_board_rate >= 0.40:
        raw_score -= 0.06
    score = float(np.clip(raw_score, 0.0, 1.0))

    if not sufficient:
        return "neutral", "rotation_chop", "neutral", "full", 0.5

    # --- Track 1: 5-phase relay sentiment cycle ---
    limit_down_wave = (
        limit_down_count >= max(15, int(sample_size * 0.015))
        and limit_down_count > limit_up_count
    )
    nuclear_relay = (
        (prev_lu_close_premium is not None and prev_lu_close_premium <= -0.022 and adv_ratio < 0.40)
        or (nuclear_rate is not None and nuclear_rate >= 0.28 and (prev_lu_close_premium or 0.0) < 0.0)
        or (
            prev_lu_close_premium is not None
            and prev_lu_close_premium <= -0.018
            and broken_board_rate is not None
            and broken_board_rate >= 0.42
        )
    )

    if limit_down_wave or nuclear_relay:
        cycle_phase: CyclePhase = "ebbing"
    elif (
        adv_ratio < 0.24
        or (adv_ratio < 0.30 and ma20 < 0.25)
        or (
            adv_ratio < 0.33
            and limit_up_count < max(15, int(sample_size * 0.004))
            and (vol_ratio is None or vol_ratio < 0.85)
        )
    ):
        cycle_phase = "ice_point"
    elif (
        adv_ratio >= 0.68
        and limit_up_count >= max(25 if sample_size < 500 else 60, int(sample_size * 0.015))
        and (prev_lu_open_premium is not None and prev_lu_open_premium >= 0.028)
    ):
        cycle_phase = "climax"
    elif (
        (ma20 >= 0.42 or max_streak >= 4 or adv_ratio >= 0.45)
        and (
            (broken_board_rate is not None and broken_board_rate >= 0.38)
            or (prev_lu_intraday_fade is not None and prev_lu_intraday_fade <= -0.018)
        )
    ):
        cycle_phase = "divergence"
    elif (
        adv_ratio >= 0.52
        and ma20 >= 0.45
        and not (limit_down_count > limit_up_count and limit_down_count >= 10)
        and (prev_lu_close_premium is None or prev_lu_close_premium >= -0.005)
    ):
        cycle_phase = "warming"
    else:
        cycle_phase = "neutral"

    # --- Track 2: 4-state crowding & huddle structure ---
    high_crowding_now = crowding_pctl_60d is not None and crowding_pctl_60d >= 0.65
    extreme_crowding_recent = recent_high_crowding or (
        crowding_pctl_60d is not None and crowding_pctl_60d >= 0.75
    )
    # Distinguish genuine huddle collapse from mild high-to-low rotation:
    # 1) Normal collapse: non-broad-rally tape (adv < 0.58) with core pool down <= -1.8%
    #    and lagging median by <= -1.2%.
    # 2) Masked institutional unwind ("拉小票掩护出抱团大票"): even when broad adv >= 0.58,
    #    if the crowded core pool itself plunges <= -2.2% with >68% of core leaders down
    #    and lags median by <= -2.5%, active capital is aggressively exiting core leaders.
    normal_collapse = (
        adv_ratio < 0.58
        and huddle_core_ret is not None
        and huddle_core_ret <= -0.018
        and huddle_excess_ret is not None
        and huddle_excess_ret <= -0.012
    )
    masked_collapse = (
        huddle_core_ret is not None
        and huddle_core_ret <= -0.022
        and huddle_excess_ret is not None
        and huddle_excess_ret <= -0.025
    )
    if (
        extreme_crowding_recent
        and huddle_core_count >= 3
        and (normal_collapse or masked_collapse)
        and (huddle_up_ratio is None or huddle_up_ratio < 0.32)
    ):
        huddle_state: HuddleState = "huddle_collapse"
    elif (
        adv_ratio < 0.52
        and high_crowding_now
        and (crowding_delta_5d is None or crowding_delta_5d >= -0.008)
        and huddle_core_count >= 3
        and (huddle_core_ret is None or huddle_core_ret > 0.002)
        and huddle_excess_ret is not None
        and huddle_excess_ret >= 0.005
        and huddle_up_ratio is not None
        and huddle_up_ratio >= 0.50
    ):
        huddle_state = "huddle_active"
    elif (
        adv_ratio >= 0.55
        and ma20 >= 0.48
        and (nuclear_rate is None or nuclear_rate < 0.15)
        and cycle_phase != "ebbing"
    ):
        huddle_state = "broad_rally"
    else:
        huddle_state = "rotation_chop"

    # --- Combine into legacy-compatible BreadthState & StanceCap ---
    if cycle_phase in ("ebbing", "ice_point"):
        return cycle_phase, huddle_state, "cold", "none", min(score, 0.25)

    if huddle_state == "huddle_collapse":
        # Option B explicit rule: immediate door shut on huddle unwind!
        return cycle_phase, huddle_state, "cold", "none", min(score, 0.28)

    if cycle_phase == "warming":
        return cycle_phase, huddle_state, "warm", "full", max(score, 0.68)

    if cycle_phase == "climax":
        # Overheated consensus climax -> warm state, but cap new chasing to half_watch.
        return cycle_phase, huddle_state, "warm", "half_watch", max(score, 0.72)

    if cycle_phase == "divergence":
        return cycle_phase, huddle_state, "neutral", "half_watch", score

    if huddle_state == "huddle_active":
        return cycle_phase, huddle_state, "neutral", "half_watch", max(score, 0.52)

    if adv_ratio < 0.38 or (prev_lu_close_premium is not None and prev_lu_close_premium < -0.012):
        return cycle_phase, huddle_state, "neutral", "half_watch", score

    return cycle_phase, huddle_state, "neutral", "full", score


def _build_summary(
    *,
    state: BreadthState,
    cycle_phase: CyclePhase,
    huddle_state: HuddleState,
    sufficient: bool,
    partial_coverage: bool = False,
    median_baseline: int = 0,
    sample_size: int,
    adv_ratio: float,
    above_ma20_ratio: float | None,
    limit_up_count: int,
    limit_down_count: int,
    broken_board_rate: float | None,
    max_streak: int,
    prev_lu_premium: float | None,
    nuclear_rate: float | None,
    vol_ratio: float | None,
    top5_share: float | None,
    crowding_pctl_60d: float | None,
    huddle_excess_ret: float | None,
) -> str:
    if not sufficient:
        if partial_coverage and median_baseline > 0:
            return (
                f"当日截面仅 {sample_size} 只（不足近期常态样本 {median_baseline} 只的 50%，"
                "属局部补数缺口），仅供展示、不触发门禁与抱团分位更新。"
            )
        return f"截面样本仅 {sample_size} 只（不足 {MIN_SAMPLE_FOR_GATE} 只），赚钱效应仅供展示、不额外限仓。"

    head = {
        "warm": "赚钱效应偏暖（顺风可出手）",
        "neutral": "赚钱效应分化（控制仓位精选）",
        "cold": "亏钱效应预警（退潮冰点，暂停新开仓）",
    }[state]
    cycle_lbl = CYCLE_LABELS_ZH.get(cycle_phase, cycle_phase)
    huddle_lbl = HUDDLE_LABELS_ZH.get(huddle_state, huddle_state)

    bits = [
        f"周期[{cycle_lbl}]",
        f"结构[{huddle_lbl}]",
        f"上涨占比 {adv_ratio * 100:.0f}%",
    ]
    if above_ma20_ratio is not None:
        bits.append(f"站上MA20占 {above_ma20_ratio * 100:.0f}%")
    bits.append(f"涨跌停 {limit_up_count}:{limit_down_count}")
    if max_streak >= 2:
        bits.append(f"最高{max_streak}连板")
    if broken_board_rate is not None:
        bits.append(f"炸板率 {broken_board_rate * 100:.0f}%")
    if prev_lu_premium is not None:
        bits.append(f"昨涨停溢价 {prev_lu_premium * 100:+.2f}%")
    if nuclear_rate is not None and nuclear_rate > 0:
        bits.append(f"大面率 {nuclear_rate * 100:.0f}%")
    if top5_share is not None:
        crowd_txt = f"前5%吸金 {top5_share * 100:.1f}%"
        if crowding_pctl_60d is not None:
            crowd_txt += f"(60日分位 {crowding_pctl_60d * 100:.0f}%)"
        bits.append(crowd_txt)
    if huddle_excess_ret is not None:
        bits.append(f"抱团核心超额 {huddle_excess_ret * 100:+.2f}%")
    if vol_ratio is not None:
        bits.append(f"量能/20日均 {vol_ratio:.2f}x")
    return f"{head}：{' · '.join(bits)}（样本 {sample_size} 只）。"
