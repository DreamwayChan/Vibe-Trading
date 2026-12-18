"""Causal A-share retail attention crowding & volume-price exhaustion engine (散户关注度拥挤与量价背离退潮引擎).

Why a two-track design
----------------------
App popularity leaderboards (同花顺热榜 / 东财人气榜) do not offer survivorship-free
multi-year historical series, so relying solely on scraped leaderboards would
prevent rigorous causal backtesting.  Following Barber & Odean (2008, "All That
Glitters") and Liu, Stambaugh & Yuan (2019, JFE CH-4 abnormal turnover), retail
attention spikes in China A-shares leave three deterministic, 100% causal daily
OHLCV footprints:

1. **Lagged-Baseline Abnormal Turnover Surge (``abn_vol_ratio``)**:
   ``volume_t / median(volume_{t-45 .. t-6})``.  Lagging the 40-day baseline by
   5 sessions prevents a multi-day speculative frenzy from inflating its own
   denominator.
2. **Trailing 5-Session Retail FOMO Cost Basis (``vwap_5d`` & ``avg_5d_buyer_pnl``)**:
   Volume-weighted typical price across ``t-4 .. t``.  When ``abn_vol`` spiked
   over the past 5 sessions and ``close_t`` drops below ``vwap_5d``, the entire
   recent wave of retail chasers is simultaneously underwater (套牢盘踩踏区).
3. **High-Altitude Climax Stagnation / Volume-Price Divergence (``climax_exhaustion``)**:
   Price is extended above ``MA20`` (``bias_ma20 >= +12%`` or ``ret_10d >= +22%``),
   abnormal volume surges ``>= 2.5x``, yet price stalls, prints a wide bearish
   distribution bar, or leaves a ``>= 4.5%`` upper shadow — early holders
   distributing into peak retail attention without advancing price.

When live/settled ``hot_rank`` (Top-100 popularity leaderboard) or ``dragon_tiger``
(Eastmoney Lhasa retail takeover) records exist in the local lake for ``as_of``,
they cross-confirm the OHLCV signal into ``double_retail_trap = True``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

AttentionState = Literal[
    "climax_exhaustion",
    "attention_ebbing",
    "crowded_surge",
    "quiet_or_healthy",
]

ATTENTION_STATE_LABELS: dict[str, str] = {
    "climax_exhaustion": "高位爆量滞涨派发",
    "attention_ebbing": "高人气退潮套牢破位",
    "crowded_surge": "高热度加速拥挤",
    "quiet_or_healthy": "常态温和换手",
}


@dataclass(frozen=True)
class RetailAttentionSnapshot:
    """Single-symbol causal retail attention & exhaustion diagnosis as of ``as_of``."""

    symbol: str
    as_of: str
    attention_score: float
    abn_vol_ratio: float
    peak_abn_vol_5d: float
    bias_ma20: float | None
    vwap_5d: float | None
    avg_5d_buyer_pnl: float | None
    upper_wick_pct: float
    intraday_amp_pct: float
    hot_rank: int | None = None
    lhasa_buy_ratio: float | None = None
    state: AttentionState = "quiet_or_healthy"
    double_retail_trap: bool = False
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        out = asdict(self)
        out["state_label"] = ATTENTION_STATE_LABELS.get(self.state, self.state)
        return out


def _clip01(val: float) -> float:
    return float(min(1.0, max(0.0, val)))


def compute_symbol_retail_attention(
    symbol: str,
    frame: pd.DataFrame | None,
    *,
    as_of: str,
    hot_rank: int | None = None,
    dt_record: Mapping[str, Any] | None = None,
) -> RetailAttentionSnapshot | None:
    """Compute causal retail attention crowding & exhaustion state for ``symbol`` up to ``as_of``."""
    sym = str(symbol or "").strip().upper()
    if not sym or frame is None or getattr(frame, "empty", True):
        return None
    for col in ("open", "high", "low", "close", "volume"):
        if col not in frame.columns:
            return None

    cutoff = pd.Timestamp(as_of).normalize()
    idx = pd.to_datetime(frame.index, errors="coerce").normalize()
    sub = frame.loc[idx.notna() & (idx <= cutoff)].copy()
    if len(sub) < 15:
        return None
    sub.index = pd.to_datetime(sub.index).normalize()
    sub = sub[~sub.index.duplicated(keep="last")].sort_index().tail(65)

    o = pd.to_numeric(sub["open"], errors="coerce").to_numpy(dtype=float)
    h = pd.to_numeric(sub["high"], errors="coerce").to_numpy(dtype=float)
    l = pd.to_numeric(sub["low"], errors="coerce").to_numpy(dtype=float)
    c = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float)
    v = pd.to_numeric(sub["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float)

    valid = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & (c > 0) & (l > 0)
    if int(valid.sum()) < 15 or not valid[-1]:
        return None

    dates = sub.index[valid]
    o, h, l, c, v = o[valid], h[valid], l[valid], c[valid], np.maximum(v[valid], 0.0)
    n = len(c)

    # Lagged baseline volume [t-45 .. t-5) so trailing 5-day mania does not pollute denominator
    if n > 10:
        base_slice = v[max(0, n - 45) : n - 5]
        pos_base = base_slice[base_slice > 0]
    else:
        pos_base = v[v > 0]
    if len(pos_base) == 0:
        pos_base = v[v > 0]
    base_vol = float(np.median(pos_base)) if len(pos_base) > 0 else 0.0
    if base_vol <= 0:
        return None

    abn_now = float(v[-1] / base_vol)
    win5_v = v[-min(5, n) :]
    peak_abn_5d = float(np.max(win5_v) / base_vol)

    ma5 = float(np.mean(c[-min(5, n) :]))
    ma20 = float(np.mean(c[-min(20, n) :])) if n >= 10 else None
    bias20 = (float(c[-1] / ma20 - 1.0) if (ma20 is not None and ma20 > 0) else None)
    max_5d_bias20 = None
    if ma20 is not None and ma20 > 0:
        max_5d_bias20 = float(np.max(c[-min(5, n) :]) / ma20 - 1.0)

    ret_1d = float(c[-1] / c[-2] - 1.0) if n >= 2 and c[-2] > 0 else 0.0
    ret_10d = float(c[-1] / c[-11] - 1.0) if n >= 11 and c[-11] > 0 else 0.0

    # Trailing 5-session volume-weighted typical price (average cost of recent retail FOMO buyers)
    k5 = min(5, n)
    typ5 = (o[-k5:] + h[-k5:] + l[-k5:] + c[-k5:]) / 4.0
    v5_sum = float(np.sum(v[-k5:]))
    vwap_5d = float(np.sum(typ5 * v[-k5:]) / v5_sum) if v5_sum > 0 else float(np.mean(c[-k5:]))
    buyer_pnl_5d = float(c[-1] / vwap_5d - 1.0) if vwap_5d > 0 else 0.0

    pre_c = c[-2] if (n >= 2 and c[-2] > 0) else o[-1]
    amp_now = float((h[-1] - l[-1]) / pre_c) if pre_c > 0 else 0.0
    wick_now = float(max(0.0, h[-1] - max(o[-1], c[-1])) / c[-1])

    # Max 5d daily return & amplitude for salience scoring
    prev_cs = np.concatenate([[c[0]], c[:-1]])
    rets_5d = (c[-k5:] / np.where(prev_cs[-k5:] > 0, prev_cs[-k5:], c[-k5:])) - 1.0
    amps_5d = (h[-k5:] - l[-k5:]) / np.where(prev_cs[-k5:] > 0, prev_cs[-k5:], l[-k5:])

    vol_heat = _clip01((peak_abn_5d - 1.2) / 3.3)
    amp_heat = _clip01((float(np.max(amps_5d)) - 0.035) / 0.105)
    ret_heat = _clip01((float(np.max(rets_5d)) - 0.025) / 0.085)
    ohlcv_att = 0.50 * vol_heat + 0.25 * amp_heat + 0.25 * ret_heat

    if hot_rank is not None and 1 <= int(hot_rank) <= 100:
        rk_heat = _clip01(1.0 - (int(hot_rank) - 1) / 100.0)
        att_score = max(ohlcv_att, 0.65 * ohlcv_att + 0.35 * rk_heat)
    else:
        att_score = ohlcv_att

    is_elevated = bool((bias20 is not None and bias20 >= 0.12) or ret_10d >= 0.22)
    was_elevated_5d = bool((max_5d_bias20 is not None and max_5d_bias20 >= 0.10) or ret_10d >= 0.15)

    # 1. High-altitude climax exhaustion / volume-price divergence (高位爆量滞涨/放量长上影阴线)
    bearish_blowoff = (c[-1] < o[-1]) and (amp_now >= 0.075)
    long_upper_stall = (wick_now >= 0.045) and (ret_1d < 0.03)
    heavy_churn_stall = (abn_now >= 3.2) and (abs(ret_1d) <= 0.018)
    is_climax = is_elevated and (abn_now >= 2.5) and (bearish_blowoff or long_upper_stall or heavy_churn_stall)

    # 2. High-attention ebbing breakdown (高人气退潮破位：前5日爆量炒作买盘整体套牢)
    is_ebbing = (
        was_elevated_5d
        and (peak_abn_5d >= 2.8)
        and (buyer_pnl_5d <= -0.025)
        and (c[-1] < ma5 or ret_1d <= -0.04)
    )

    state: AttentionState = "quiet_or_healthy"
    if is_climax:
        state = "climax_exhaustion"
    elif is_ebbing:
        state = "attention_ebbing"
    elif is_elevated and (att_score >= 0.72 or abn_now >= 2.6) and buyer_pnl_5d > -0.025:
        state = "crowded_surge"

    lhasa_ratio: float | None = None
    dt_structure = ""
    if dt_record:
        raw_lr = dt_record.get("lhasa_buy_ratio")
        if raw_lr is not None:
            try:
                lhasa_ratio = float(raw_lr)
            except (TypeError, ValueError):
                lhasa_ratio = None
        dt_structure = str(dt_record.get("seat_structure") or "")

    has_retail_confirm = bool(
        (dt_structure == "retail_takeover")
        or (lhasa_ratio is not None and lhasa_ratio >= 0.25)
        or (hot_rank is not None and 1 <= int(hot_rank) <= 50)
    )
    double_trap = bool(state in ("climax_exhaustion", "attention_ebbing") and has_retail_confirm)

    note_bits: list[str] = []
    if hot_rank is not None and hot_rank > 0:
        note_bits.append(f"人气榜#{int(hot_rank)}")
    if state == "climax_exhaustion":
        note_bits.append(
            f"高位爆量滞涨分歧（量比基线 {abn_now:.1f}x，振幅 {amp_now * 100:.1f}%，上影 {wick_now * 100:.1f}%）"
        )
    elif state == "attention_ebbing":
        note_bits.append(
            f"高人气退潮破位（5日峰值量比 {peak_abn_5d:.1f}x，近5日追高筹码浮亏 {buyer_pnl_5d * 100:+.1f}%）"
        )
    elif state == "crowded_surge":
        note_bits.append(f"散户关注度加速拥挤（热度 {att_score:.2f}，量比 {abn_now:.1f}x，乖离MA20 {(bias20 or 0) * 100:+.1f}%）")
    if double_trap:
        note_bits.append("触发【人气过热×散户接盘】双重退潮共振")

    return RetailAttentionSnapshot(
        symbol=sym,
        as_of=dates[-1].strftime("%Y-%m-%d"),
        attention_score=round(att_score, 4),
        abn_vol_ratio=round(abn_now, 3),
        peak_abn_vol_5d=round(peak_abn_5d, 3),
        bias_ma20=round(bias20, 4) if bias20 is not None else None,
        vwap_5d=round(vwap_5d, 4),
        avg_5d_buyer_pnl=round(buyer_pnl_5d, 4),
        upper_wick_pct=round(wick_now, 4),
        intraday_amp_pct=round(amp_now, 4),
        hot_rank=int(hot_rank) if hot_rank is not None else None,
        lhasa_buy_ratio=round(lhasa_ratio, 4) if lhasa_ratio is not None else None,
        state=state,
        double_retail_trap=double_trap,
        note="；".join(note_bits),
    )


def compute_panel_retail_attention(
    close: pd.DataFrame,
    open_df: pd.DataFrame,
    high: pd.DataFrame,
    low: pd.DataFrame,
    volume: pd.DataFrame,
) -> dict[str, pd.DataFrame]:
    """Fast vectorized causal attention & exhaustion matrices across ``(dates x symbols)`` for backtests."""
    # Lagged 40-day median baseline shifted by 5 days so current 5-day mania never contaminates baseline
    base_vol = volume.shift(5).rolling(40, min_periods=10).median().replace(0.0, np.nan)
    abn_vol = volume.divide(base_vol)
    peak_abn_5d = abn_vol.rolling(5, min_periods=1).max()

    ma5 = close.rolling(5, min_periods=3).mean()
    ma20 = close.rolling(20, min_periods=10).mean()
    bias20 = close.divide(ma20) - 1.0
    max_5d_bias20 = bias20.rolling(5, min_periods=1).max()

    ret_1d = close.divide(close.shift(1)) - 1.0
    ret_10d = close.divide(close.shift(10)) - 1.0

    typ = (open_df + high + low + close) / 4.0
    vwap_5d = (typ * volume).rolling(5, min_periods=2).sum().divide(
        volume.rolling(5, min_periods=2).sum().replace(0.0, np.nan)
    )
    buyer_pnl_5d = close.divide(vwap_5d) - 1.0

    pre_c = close.shift(1).where(lambda d: d > 0, open_df)
    amp = (high - low).divide(pre_c.replace(0.0, np.nan))
    wick = (high - np.maximum(open_df, close)).clip(lower=0.0).divide(close.replace(0.0, np.nan))

    is_elevated = (bias20 >= 0.12) | (ret_10d >= 0.22)
    was_elevated_5d = (max_5d_bias20 >= 0.10) | (ret_10d >= 0.15)

    climax_exhaustion = (
        is_elevated
        & (abn_vol >= 2.5)
        & (
            ((close < open_df) & (amp >= 0.075))
            | ((wick >= 0.045) & (ret_1d < 0.03))
            | ((abn_vol >= 3.2) & (ret_1d.abs() <= 0.018))
        )
    ).fillna(False)

    attention_ebbing = (
        (~climax_exhaustion)
        & was_elevated_5d
        & (peak_abn_5d >= 2.8)
        & (buyer_pnl_5d <= -0.025)
        & ((close < ma5) | (ret_1d <= -0.04))
    ).fillna(False)

    return {
        "abn_vol": abn_vol,
        "peak_abn_5d": peak_abn_5d,
        "bias_ma20": bias20,
        "vwap_5d": vwap_5d,
        "avg_5d_buyer_pnl": buyer_pnl_5d,
        "climax_exhaustion": climax_exhaustion,
        "attention_ebbing": attention_ebbing,
    }
