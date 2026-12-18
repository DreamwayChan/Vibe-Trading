"""Point-in-time A-share popularity leaderboard (``hot_rank``) lake schema & readers.

Persists daily post-close Top-100 retail popularity rankings (Eastmoney GuBa
popularity board + Akshare quote enrichment) keyed on ``(symbol, date)`` so the
platform accumulates a survivorship-free, point-in-time retail attention series
without lookahead.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Iterable, Mapping, Sequence

import pandas as pd

from src.data.dragon_tiger import normalize_symbol
from src.data.registry import spec

DATASET = "hot_rank"


def classify_heat_tier(rank: int) -> str:
    """Bucket a 1-based popularity rank into 3 crowd-attention tiers."""
    rk = int(rank)
    if rk <= 10:
        return "top10_mania"
    if rk <= 30:
        return "top30_crowded"
    return "top100_active"


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int_or_zero(val: Any) -> int:
    if val is None:
        return 0
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return 0


def empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=list(spec(DATASET).column_names))


def build_hot_rank_frame(
    rows: Sequence[Mapping[str, Any]],
    *,
    trade_date: str,
    source: str = "eastmoney",
) -> pd.DataFrame:
    """Normalize raw popularity rank records into the ``hot_rank`` registry schema."""
    date_iso = str(trade_date).strip()[:10]
    vintage_ts = pd.Timestamp(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))

    by_sym: dict[str, dict[str, Any]] = {}
    for raw in rows or ():
        sym = normalize_symbol(
            raw.get("symbol") or raw.get("sc") or raw.get("代码") or raw.get("code")
        )
        if not sym:
            continue
        rk = _int_or_zero(raw.get("rank", raw.get("rk", raw.get("当前排名"))))
        if rk < 1:
            continue
        rc = _int_or_zero(raw.get("rank_change", raw.get("hisRc", raw.get("rc", 0))))
        name = str(raw.get("name") or raw.get("股票名称") or "").strip()
        close_px = _opt_float(raw.get("close", raw.get("最新价")))
        pct = _opt_float(raw.get("pct_chg", raw.get("涨跌幅")))

        prev = by_sym.get(sym)
        if prev is None or rk < int(prev["rank"]):
            by_sym[sym] = {
                "symbol": sym,
                "date": date_iso,
                "rank": int(rk),
                "rank_change": int(rc),
                "name": name or (prev["name"] if prev else ""),
                "close": close_px if close_px is not None else (prev["close"] if prev else None),
                "pct_chg": pct if pct is not None else (prev["pct_chg"] if prev else None),
                "heat_tier": classify_heat_tier(rk),
                "source": str(source or "eastmoney"),
                "vintage": vintage_ts,
            }

    if not by_sym:
        return empty_frame()

    cols = list(spec(DATASET).column_names)
    df = pd.DataFrame(list(by_sym.values()))
    df = df[cols].sort_values(["date", "rank", "symbol"], kind="stable").reset_index(drop=True)
    return df


def save_hot_rank(frame: pd.DataFrame) -> int:
    """Idempotently upsert ``hot_rank`` rows partitioned by ``year``."""
    if frame is None or frame.empty:
        return 0
    from src.data.lake import write_dataset

    work = frame.copy()
    work["date"] = work["date"].astype(str)
    cols = list(spec(DATASET).column_names)
    work = work[cols]
    return write_dataset(
        work,
        DATASET,
        partition_by="year",
        key=("symbol", "date"),
        sort_by=("date", "symbol"),
    )


def load_hot_rank_from_lake(
    *,
    symbols: Iterable[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    """Offline lake reader for ``hot_rank`` (zero network calls)."""
    from src.data.lake import dataset_exists, read_dataset

    if not dataset_exists(DATASET):
        return empty_frame()

    filters: dict[str, Any] | None = None
    if start and end:
        try:
            y0, y1 = int(str(start)[:4]), int(str(end)[:4])
            if y0 <= y1:
                filters = {"year": list(range(y0, y1 + 1))}
        except ValueError:
            filters = None

    frame = read_dataset(DATASET, filters=filters)
    if frame is None or frame.empty:
        return empty_frame()

    if "date" in frame.columns:
        frame["date"] = frame["date"].astype(str).str.slice(0, 10)
        if start:
            frame = frame[frame["date"] >= str(start)[:10]]
        if end:
            frame = frame[frame["date"] <= str(end)[:10]]
    if symbols is not None and "symbol" in frame.columns:
        wanted = {normalize_symbol(s) for s in symbols if str(s or "").strip()}
        wanted.discard("")
        frame = frame[frame["symbol"].isin(wanted)]

    if frame.empty:
        return empty_frame()
    return frame.sort_values(["date", "rank", "symbol"], kind="stable").reset_index(drop=True)


def latest_symbol_hot_ranks(
    symbols: Sequence[str],
    *,
    as_of: str,
    lookback_days: int = 3,
) -> dict[str, dict[str, Any]]:
    """Return the most recent settled ``hot_rank`` record per symbol up to ``as_of``."""
    if not symbols:
        return {}
    end_date = dt.date.fromisoformat(str(as_of)[:10])
    start_iso = (end_date - dt.timedelta(days=max(int(lookback_days) * 2 + 3, 5))).isoformat()
    df = load_hot_rank_from_lake(symbols=symbols, start=start_iso, end=end_date.isoformat())
    if df.empty:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for rec in df.sort_values("date", kind="stable").to_dict(orient="records"):
        sym = str(rec.get("symbol") or "")
        if sym:
            out[sym] = rec
    return out
