"""Deterministic A-share event & calendar risk filter (事件排雷护栏).

Swing positions held over 5-20 sessions are vulnerable to scheduled landmines
that pure OHLCV factors cannot see:
  1. Imminent earnings disclosure (预约披露日 <= 3 trading days -> veto new buy);
  2. Large lock-up share unlock (5 trading days before unlock >= 5% float -> veto new buy);
  3. Statutory danger window (late-April annual + Q1 report cluster -> caution);
  4. Extreme intraday amplitude / volume blow-off at highs (高位放量巨振预警).

All checks run 100% offline against optional local event files/lake tables plus
the bars already loaded in memory.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def event_calendar_path() -> Path:
    return Path.home() / ".vibe-trading" / "lake" / "events" / "calendar.json"


def load_local_events() -> list[dict[str, Any]]:
    """Read locally cached earnings / unlock events; empty list when absent."""
    path = event_calendar_path()
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("event calendar unreadable: %s", exc)
        return []
    if isinstance(raw, dict):
        items = raw.get("events") or []
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    return [row for row in items if isinstance(row, dict)]


def save_local_events(events: Sequence[Mapping[str, Any]]) -> Path:
    path = event_calendar_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"events": [dict(item) for item in events]}
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def assess_event_risks(
    symbols: Sequence[str],
    *,
    as_of: str,
    data_map: Mapping[str, pd.DataFrame] | None = None,
    events: Sequence[Mapping[str, Any]] | None = None,
    seat_signals: Mapping[str, Mapping[str, Any]] | None = None,
    hot_ranks: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, list[str]]:
    """Return ``symbol -> [flag, ...]`` where ``veto:...`` blocks new focus buys and ``info:...`` adds positive microstructure context."""
    as_of_iso = str(as_of)[:10]
    as_of_date = dt.date.fromisoformat(as_of_iso)
    rows = list(events) if events is not None else load_local_events()

    dt_by_sym: dict[str, Mapping[str, Any]] = {}
    if seat_signals is not None:
        dt_by_sym = {str(k).strip().upper(): v for k, v in seat_signals.items() if isinstance(v, Mapping)}
    elif events is None:
        try:
            from src.data.dragon_tiger import latest_symbol_seat_signals

            dt_by_sym = latest_symbol_seat_signals(symbols, as_of=as_of_iso, lookback_days=3)
        except Exception as exc:  # noqa: BLE001
            logger.debug("dragon_tiger lake lookup skipped: %s", exc)
            dt_by_sym = {}

    hr_by_sym: dict[str, Mapping[str, Any]] = {}
    if hot_ranks is not None:
        hr_by_sym = {str(k).strip().upper(): v for k, v in hot_ranks.items() if isinstance(v, Mapping)}
    elif events is None:
        try:
            from src.data.hot_rank import latest_symbol_hot_ranks

            hr_by_sym = latest_symbol_hot_ranks(symbols, as_of=as_of_iso, lookback_days=2)
        except Exception as exc:  # noqa: BLE001
            logger.debug("hot_rank lake lookup skipped: %s", exc)
            hr_by_sym = {}

    bench_frame = (data_map or {}).get("000300.SH")

    by_sym: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        sym = str(row.get("symbol") or "").strip().upper()
        if sym:
            by_sym.setdefault(sym, []).append(row)

    # Late-April (Apr 20 - Apr 30) and late-January (Jan 22 - Jan 31) are the
    # classic A-share earnings-shock clusters.
    in_april_cluster = as_of_date.month == 4 and as_of_date.day >= 20
    in_jan_cluster = as_of_date.month == 1 and as_of_date.day >= 22

    out: dict[str, list[str]] = {}
    for raw_sym in symbols:
        sym = str(raw_sym or "").strip().upper()
        if not sym:
            continue
        flags: list[str] = []

        for ev in by_sym.get(sym, []):
            kind = str(ev.get("type") or ev.get("kind") or "").strip().lower()
            ev_date_str = str(ev.get("date") or "").strip()[:10]
            try:
                ev_date = dt.date.fromisoformat(ev_date_str)
            except ValueError:
                continue
            days_ahead = (ev_date - as_of_date).days
            if days_ahead < 0:
                continue
            if kind in ("earnings", "disclosure", "report") and days_ahead <= 5:
                if days_ahead <= 3:
                    flags.append(f"veto:财报披露前{days_ahead}日({ev_date_str})")
                else:
                    flags.append(f"临近财报预约披露({ev_date_str})")
            elif kind in ("unlock", "lockup") and days_ahead <= 7:
                ratio = _opt_float(ev.get("float_ratio") or ev.get("ratio"))
                if ratio is None or ratio >= 0.05:
                    pct_txt = f"{ratio * 100:.1f}%" if ratio is not None else "大额"
                    flags.append(f"veto:限售股解禁({ev_date_str}, {pct_txt})")
                else:
                    flags.append(f"小额限售解禁({ev_date_str})")
            elif kind in ("reduction", "insider_sell") and days_ahead <= 10:
                flags.append(f"股东减持计划窗口({ev_date_str})")

        if in_april_cluster:
            flags.append("4月下旬年报/一季报密集披露期，严控绩差题材仓位")
        elif in_jan_cluster:
            flags.append("1月下旬年度业绩预告密集窗口，防范商誉/预亏暴雷")

        frame = (data_map or {}).get(sym)
        bar_warn = _abnormal_bar_warning(frame, as_of=as_of_iso)
        if bar_warn:
            flags.append(bar_warn)

        reg_flag = _regulatory_flag(sym, frame, as_of=as_of_iso, benchmark_frame=bench_frame)
        if reg_flag:
            flags.append(reg_flag)

        seat_flag = _dragon_tiger_flag(dt_by_sym.get(sym))
        if seat_flag:
            flags.append(seat_flag)

        att_flag = _retail_attention_flag(
            sym,
            frame,
            as_of=as_of_iso,
            hr_record=hr_by_sym.get(sym),
            dt_record=dt_by_sym.get(sym),
        )
        if att_flag:
            flags.append(att_flag)

        if flags:
            out[sym] = flags
    return out


def _regulatory_flag(
    symbol: str,
    frame: pd.DataFrame | None,
    *,
    as_of: str,
    benchmark_frame: pd.DataFrame | None = None,
) -> str | None:
    """Translate abnormal-fluctuation / severe-regulation lifecycle into risk or info flags."""
    if frame is None or getattr(frame, "empty", True):
        return None
    try:
        from src.data.regulatory import compute_symbol_regulatory_snapshot

        snap = compute_symbol_regulatory_snapshot(
            symbol,
            frame,
            as_of=as_of,
            benchmark_frame=benchmark_frame,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("regulatory snapshot skipped for %s: %s", symbol, exc)
        return None
    if snap is None:
        return None
    if snap.reg_status == "post_regulation_broken":
        return f"veto:重点监管期满走弱破位（{snap.note}）"
    if snap.reg_status in ("in_regulation", "near_severe") and snap.note:
        return snap.note
    if snap.reg_status == "post_regulation_strong" and snap.note:
        return f"info:{snap.note}"
    if (
        snap.near_abn_dodge_zone
        and snap.room_to_abn_next is not None
        and snap.room_to_abn_next <= snap.daily_band * 0.55
        and snap.note
    ):
        return f"info:{snap.note}"
    return None


def _dragon_tiger_flag(record: Mapping[str, Any] | None) -> str | None:
    """Translate recent Dragon-Tiger seat structure into veto / caution / info flags."""
    if not record:
        return None
    structure = str(record.get("seat_structure") or "").strip()
    dt_date = str(record.get("date") or "")[:10]
    lhasa_ratio = _opt_float(record.get("lhasa_buy_ratio")) or 0.0
    inst_net = _opt_float(record.get("inst_net")) or 0.0
    b_net = _opt_float(record.get("billboard_net")) or 0.0

    if structure == "retail_takeover":
        return f"veto:龙虎榜拉萨散户团接盘派发({dt_date}, 拉萨买占比{lhasa_ratio * 100:.0f}%)"
    if structure == "net_distribution":
        if inst_net <= -2.0e7:
            return f"veto:龙虎榜机构大额净卖出({dt_date}, 机构净卖{abs(inst_net) / 1e4:.0f}万)"
        return f"龙虎榜主力席位大额净流出({dt_date}, 净额{b_net / 1e4:+.0f}万)"
    if structure == "inst_accumulation":
        return f"info:龙虎榜机构席位净锁仓({dt_date}, 机构净买{inst_net / 1e4:+.0f}万)"
    if structure == "hotmoney_relay":
        return f"info:龙虎榜游资/北向合力主买({dt_date}, 净额{b_net / 1e4:+.0f}万)"
    return None


def _retail_attention_flag(
    symbol: str,
    frame: pd.DataFrame | None,
    *,
    as_of: str,
    hr_record: Mapping[str, Any] | None = None,
    dt_record: Mapping[str, Any] | None = None,
) -> str | None:
    """Translate retail attention climax stagnation / ebbing breakdown into veto or caution flags."""
    if frame is None or getattr(frame, "empty", True):
        return None
    rk_val: int | None = None
    if hr_record and hr_record.get("rank") is not None:
        try:
            rk_val = int(hr_record["rank"])
        except (TypeError, ValueError):
            rk_val = None
    try:
        from src.data.retail_attention import compute_symbol_retail_attention

        snap = compute_symbol_retail_attention(
            symbol,
            frame,
            as_of=as_of,
            hot_rank=rk_val,
            dt_record=dt_record,
        )
    except Exception as exc:  # noqa: BLE001
        logger.debug("retail_attention skipped for %s: %s", symbol, exc)
        return None
    if snap is None:
        return None
    if snap.double_retail_trap:
        return f"veto:人气过热与散户接盘退潮共振（{snap.note}）"
    if snap.state == "attention_ebbing" and (snap.avg_5d_buyer_pnl or 0.0) <= -0.055:
        return f"veto:高人气爆量后退潮深套破位（{snap.note}）"
    if snap.state in ("climax_exhaustion", "attention_ebbing") and snap.note:
        return snap.note
    return None


def _abnormal_bar_warning(frame: pd.DataFrame | None, *, as_of: str) -> str | None:
    """Detect high-altitude volume blow-off / wide-range distribution bar."""
    if frame is None or getattr(frame, "empty", True):
        return None
    for col in ("high", "low", "close", "open"):
        if col not in frame.columns:
            return None
    cutoff = pd.Timestamp(as_of).normalize()
    idx = pd.to_datetime(frame.index, errors="coerce").normalize()
    sub = frame.loc[idx <= cutoff]
    if len(sub) < 15:
        return None
    last = sub.iloc[-1]
    try:
        o = float(last["open"])
        h = float(last["high"])
        l = float(last["low"])
        c = float(last["close"])
    except (TypeError, ValueError):
        return None
    if min(o, h, l, c) <= 0:
        return None
    amp = (h - l) / l
    upper_wick = (h - max(o, c)) / c
    if amp >= 0.11 and c < o and upper_wick >= 0.04:
        return f"当日高位宽幅放量收阴（振幅 {amp * 100:.1f}%），警惕短线派发分歧"
    return None


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if np.isfinite(num) else None
