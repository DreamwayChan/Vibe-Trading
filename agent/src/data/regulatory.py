"""A-share abnormal-fluctuation & severe-regulation distance calculator (异动与重点监管距离引擎).

Exchange monitoring rules modeled deterministically from daily bars (100% offline,
strictly causal up to session ``t``):

1. **Short-term abnormal fluctuation (短期异动龙虎榜阈值, 2- or 3-session cumulative
   return deviation vs market benchmark)**:
   - ST / *ST: ``+12%`` (``0.12``)
   - Main board (SH 60xxxx / SZ 00xxxx): ``+20%`` (``0.20``)
   - ChiNext (300/301) & STAR (688): ``+30%`` (``0.30``)
   - BSE (北交所 4/8/92): ``+40%`` (``0.40``)

2. **Severe abnormal fluctuation / key regulation window (严重异动 / 10日重点监控笼子)**:
   - 10-session cumulative return deviation ``>= +100%`` (``1.00``), OR
   - 30-session cumulative return deviation ``>= +200%`` (``2.00``), OR
   - ``>= 4`` (main board / ST) or ``>= 3`` (ChiNext / STAR / BSE) distinct
     post-reset short-term abnormal-fluctuation triggers within 10 sessions.

3. **Actionable microstructure features at session ``t``**:
   - ``room_to_abn_next``: maximum T+1 return allowed before tripping the 2/3-day
     abnormal fluctuation threshold (when ``0 < room < price_band``, hot money
     often caps intraday gains at +4%..+7% to dodge disclosure — "绕异动压盘");
   - ``room_to_severe_10d``: maximum T+1 return before tripping the 10-day +100%
     severe regulation threshold (``near_severe_regulation = True`` when one more
     limit-up would enter key regulatory monitoring);
   - ``reg_status``: ``"none"`` | ``"near_severe"`` | ``"in_regulation"`` (sessions
     1..10 after a severe trigger) | ``"post_regulation_strong"`` (sessions 11..15,
     held within -12% of trigger close & above MA10 -> potential second wave 二波) |
     ``"post_regulation_broken"`` (sessions 11..15, broke below MA10 or >-12% drop).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

from src.data.tradability import board_of, price_limit_pct

RegStatus = Literal[
    "none",
    "near_severe",
    "in_regulation",
    "post_regulation_strong",
    "post_regulation_broken",
]

REGULATION_WINDOW_DAYS = 10
POST_REG_OBSERVE_DAYS = 5


def short_abnormal_threshold(symbol: str, *, is_st: bool = False) -> float:
    """Return the exchange 2/3-session cumulative upward deviation threshold."""
    if is_st or "ST" in str(symbol).upper():
        return 0.12
    board = board_of(str(symbol))
    if board in ("chinext", "star"):
        return 0.30
    if board == "bse":
        return 0.40
    return 0.20


@dataclass(frozen=True)
class RegulatorySnapshot:
    """Per-symbol regulatory distance & post-regulation status as of ``as_of``."""

    symbol: str
    as_of: str
    board: str
    daily_band: float
    abn_threshold_3d: float
    dev_2d: float | None = None
    dev_3d: float | None = None
    dev_10d: float | None = None
    dev_30d: float | None = None
    room_to_abn_next: float | None = None
    room_to_severe_10d: float | None = None
    abn_triggers_10d: int = 0
    near_abn_dodge_zone: bool = False
    near_severe_regulation: bool = False
    reg_window_day: int = 0
    reg_status: RegStatus = "none"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _cum_ret(closes: np.ndarray, k: int) -> np.ndarray:
    """Causal k-session cumulative return ``closes[i] / closes[i - k] - 1``."""
    n = len(closes)
    out = np.full(n, np.nan, dtype=float)
    if n > k:
        base = closes[:-k]
        curr = closes[k:]
        valid = np.isfinite(base) & (base > 0) & np.isfinite(curr) & (curr > 0)
        res = np.full(n - k, np.nan, dtype=float)
        res[valid] = curr[valid] / base[valid] - 1.0
        out[k:] = res
    return out


def _forward_room(
    stock_prior_ret: float | None,
    bench_prior_ret: float | None,
    threshold: float,
) -> float | None:
    """Max T+1 stock return (assuming flat T+1 benchmark) before cumulative deviation hits *threshold*."""
    if stock_prior_ret is None or not np.isfinite(stock_prior_ret) or (1.0 + stock_prior_ret) <= 0:
        return None
    b_ret = bench_prior_ret if (bench_prior_ret is not None and np.isfinite(bench_prior_ret)) else 0.0
    # Need: (1 + R_stock_prior) * (1 + r_{t+1}) - 1 - R_bench_prior >= threshold
    required_gross = (1.0 + threshold + b_ret) / (1.0 + stock_prior_ret)
    return round(float(required_gross - 1.0), 4)


def compute_symbol_regulatory_snapshot(
    symbol: str,
    stock_frame: pd.DataFrame | None,
    *,
    as_of: str,
    benchmark_frame: pd.DataFrame | None = None,
    is_st: bool = False,
) -> RegulatorySnapshot | None:
    """Compute causal regulatory thresholds & cooldown state for one symbol at ``as_of``."""
    sym = str(symbol or "").strip().upper()
    if not sym or stock_frame is None or getattr(stock_frame, "empty", True):
        return None
    if "close" not in stock_frame.columns:
        return None

    cutoff = pd.Timestamp(as_of).normalize()
    idx = pd.to_datetime(stock_frame.index, errors="coerce").normalize()
    sub = stock_frame.loc[idx.notna() & (idx <= cutoff)].copy()
    if len(sub) < 4:
        return None
    sub.index = pd.to_datetime(sub.index).normalize()
    sub = sub[~sub.index.duplicated(keep="last")].sort_index().tail(65)

    # Use adj_factor-scaled close when present so stock splits do not trigger fake +100% regulation!
    raw_c = pd.to_numeric(sub["close"], errors="coerce")
    if "adj_factor" in sub.columns:
        adj = pd.to_numeric(sub["adj_factor"], errors="coerce").where(lambda s: s > 0).ffill().bfill().fillna(1.0)
        closes_s = raw_c * adj
    else:
        closes_s = raw_c
    closes_s = closes_s.dropna()
    if len(closes_s) < 4:
        return None

    closes = closes_s.to_numpy(dtype=float)
    dates = closes_s.index

    if benchmark_frame is not None and not getattr(benchmark_frame, "empty", True) and "close" in benchmark_frame.columns:
        b_raw = benchmark_frame.copy()
        b_raw.index = pd.to_datetime(b_raw.index, errors="coerce").normalize()
        b_raw = b_raw[b_raw.index.notna() & (~b_raw.index.duplicated(keep="last"))].sort_index()
        b_series = pd.to_numeric(b_raw["close"], errors="coerce").reindex(dates).ffill().bfill()
        bench = b_series.to_numpy(dtype=float)
        if not np.isfinite(bench).any():
            bench = np.ones_like(closes)
    else:
        bench = np.ones_like(closes)

    st_flag = bool(is_st or ("ST" in sym))
    board = board_of(sym)
    band = price_limit_pct(sym, is_st=st_flag)
    thr_3d = short_abnormal_threshold(sym, is_st=st_flag)

    r1_s, r1_b = _cum_ret(closes, 1), _cum_ret(bench, 1)
    r2_s, r2_b = _cum_ret(closes, 2), _cum_ret(bench, 2)
    r3_s, r3_b = _cum_ret(closes, 3), _cum_ret(bench, 3)
    r9_s, r9_b = _cum_ret(closes, 9), _cum_ret(bench, 9)
    r10_s, r10_b = _cum_ret(closes, 10), _cum_ret(bench, 10)
    r30_s, r30_b = _cum_ret(closes, 30), _cum_ret(bench, 30)

    dev2 = r2_s - np.where(np.isfinite(r2_b), r2_b, 0.0)
    dev3 = r3_s - np.where(np.isfinite(r3_b), r3_b, 0.0)
    dev10 = r10_s - np.where(np.isfinite(r10_b), r10_b, 0.0)
    dev30 = r30_s - np.where(np.isfinite(r30_b), r30_b, 0.0)

    # Walk session-by-session to track non-overlapping post-reset 2/3d abnormal triggers & severe regulation windows.
    # SHSE/SZSE 2023 rule: 4 same-direction abnormal triggers in 10 sessions on Main/ST (4*20%=80%),
    # or 3 triggers in 10 sessions on ChiNext/STAR/BSE (3*30%=90%).
    sev_abn_count_thr = 3 if board in ("chinext", "star", "bse") else 4
    n = len(closes)
    abn_fired = np.zeros(n, dtype=bool)
    last_abn_idx = -10
    severe_trigger_idx = -999
    severe_trigger_px = np.nan

    for i in range(2, n):
        gap = i - last_abn_idx
        hit_2 = gap >= 2 and np.isfinite(dev2[i]) and dev2[i] >= thr_3d
        hit_3 = gap >= 3 and np.isfinite(dev3[i]) and dev3[i] >= thr_3d
        # Exchange resets the 2/3-day cumulative deviation counter once an abnormal disclosure fires
        if hit_2 or hit_3:
            abn_fired[i] = True
            last_abn_idx = i

        win10_abn = int(np.sum(abn_fired[max(0, i - 9) : i + 1]))
        hit_sev10 = np.isfinite(dev10[i]) and dev10[i] >= 1.00
        hit_sev30 = np.isfinite(dev30[i]) and dev30[i] >= 2.00
        if (
            hit_sev10 or hit_sev30 or win10_abn >= sev_abn_count_thr
        ) and (i - severe_trigger_idx > REGULATION_WINDOW_DAYS):
            severe_trigger_idx = i
            severe_trigger_px = closes[i]

    last_i = n - 1
    abn_cnt_10d = int(np.sum(abn_fired[max(0, last_i - 9) : last_i + 1]))

    # Forward room on T+1:
    # For 2-day rule tomorrow: prior 1-day move is r1_s[-1]; for 3-day rule tomorrow: prior 2-day move is r2_s[-1].
    # If an abnormal disclosure JUST fired today (last_abn_idx == last_i), the exchange counter resets!
    if last_abn_idx == last_i:
        room_abn = round(thr_3d, 4)
    elif last_abn_idx == last_i - 1:
        # Counter reset yesterday -> tomorrow only has 1 prior session (today's 1-day move) toward a 2-day trigger
        room_abn = _forward_room(
            float(r1_s[-1]) if np.isfinite(r1_s[-1]) else None,
            float(r1_b[-1]) if np.isfinite(r1_b[-1]) else None,
            thr_3d,
        )
    else:
        rm2 = _forward_room(
            float(r1_s[-1]) if np.isfinite(r1_s[-1]) else None,
            float(r1_b[-1]) if np.isfinite(r1_b[-1]) else None,
            thr_3d,
        )
        rm3 = _forward_room(
            float(r2_s[-1]) if np.isfinite(r2_s[-1]) else None,
            float(r2_b[-1]) if np.isfinite(r2_b[-1]) else None,
            thr_3d,
        )
        valid_rms = [x for x in (rm2, rm3) if x is not None]
        room_abn = min(valid_rms) if valid_rms else None

    room_sev10 = _forward_room(
        float(r9_s[-1]) if np.isfinite(r9_s[-1]) else None,
        float(r9_b[-1]) if np.isfinite(r9_b[-1]) else None,
        1.00,
    )

    near_dodge = bool(room_abn is not None and 0.0 < room_abn < band)
    near_severe = bool(
        (room_sev10 is not None and room_sev10 <= band + 0.02)
        or (abn_cnt_10d >= sev_abn_count_thr - 1 and room_abn is not None and room_abn <= band)
    )

    # Determine regulation / post-regulation lifecycle status at last_i
    elapsed = last_i - severe_trigger_idx
    reg_day = 0
    ma10_now = float(np.mean(closes[-min(10, n) :]))
    reg_status: RegStatus = "none"
    note = ""

    if 0 <= elapsed < REGULATION_WINDOW_DAYS:
        reg_day = elapsed + 1
        reg_status = "in_regulation"
        dd_from_trig = (closes[-1] / severe_trigger_px - 1.0) if severe_trigger_px > 0 else 0.0
        note = (
            f"处于严重异动重点监控期（第 {reg_day}/{REGULATION_WINDOW_DAYS} 交易日，"
            f"较触发日 {dd_from_trig * 100:+.1f}%）"
        )
    elif REGULATION_WINDOW_DAYS <= elapsed < REGULATION_WINDOW_DAYS + POST_REG_OBSERVE_DAYS:
        post_d = elapsed - REGULATION_WINDOW_DAYS + 1
        win_slice = closes[severe_trigger_idx : last_i + 1]
        max_dd_in_reg = (
            float(np.min(win_slice) / severe_trigger_px - 1.0)
            if severe_trigger_px > 0 and len(win_slice) > 0
            else -1.0
        )
        if max_dd_in_reg >= -0.12 and closes[-1] >= ma10_now:
            reg_status = "post_regulation_strong"
            note = (
                f"重点监管期结束第 {post_d} 日强势承接（监管期最大回撤仅 {max_dd_in_reg * 100:.1f}% 且站稳MA10，具备二波观察特征）"
            )
        else:
            reg_status = "post_regulation_broken"
            note = (
                f"重点监管期结束第 {post_d} 日走弱回落（监管期回撤 {max_dd_in_reg * 100:.1f}% 或跌破MA10，谨防退潮补跌）"
            )
    elif near_severe:
        reg_status = "near_severe"
        rem_txt = f"{room_sev10 * 100:+.1f}%" if room_sev10 is not None else "1板以内"
        note = f"逼近10日100%严重异动重点监管红线（明日距触发仅剩 {rem_txt}，警惕资金畏惧进监管压盘分歧）"
    elif near_dodge:
        note = f"明日再涨 {room_abn * 100:+.1f}% 即触发{int(thr_3d * 100)}%异动龙虎榜（游资常见绕异动控盘区间）"

    return RegulatorySnapshot(
        symbol=sym,
        as_of=dates[-1].strftime("%Y-%m-%d"),
        board=board,
        daily_band=round(band, 4),
        abn_threshold_3d=round(thr_3d, 4),
        dev_2d=round(float(dev2[-1]), 4) if np.isfinite(dev2[-1]) else None,
        dev_3d=round(float(dev3[-1]), 4) if np.isfinite(dev3[-1]) else None,
        dev_10d=round(float(dev10[-1]), 4) if np.isfinite(dev10[-1]) else None,
        dev_30d=round(float(dev30[-1]), 4) if np.isfinite(dev30[-1]) else None,
        room_to_abn_next=room_abn,
        room_to_severe_10d=room_sev10,
        abn_triggers_10d=abn_cnt_10d,
        near_abn_dodge_zone=near_dodge,
        near_severe_regulation=near_severe,
        reg_window_day=reg_day,
        reg_status=reg_status,
        note=note,
    )


def assess_batch_regulatory(
    symbols: Sequence[str],
    data_map: Mapping[str, pd.DataFrame] | None,
    *,
    as_of: str,
    benchmark_symbol: str = "000300.SH",
) -> dict[str, RegulatorySnapshot]:
    """Batch regulatory assessment for a list of symbols from an in-memory ``data_map``."""
    if not data_map or not symbols:
        return {}
    bench_df = data_map.get(benchmark_symbol)
    out: dict[str, RegulatorySnapshot] = {}
    for raw_sym in symbols:
        sym = str(raw_sym or "").strip().upper()
        if not sym or sym == benchmark_symbol:
            continue
        snap = compute_symbol_regulatory_snapshot(
            sym,
            data_map.get(sym),
            as_of=as_of,
            benchmark_frame=bench_df,
        )
        if snap is not None:
            out[sym] = snap
    return out
