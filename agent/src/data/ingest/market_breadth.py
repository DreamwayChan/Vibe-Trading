"""Market breadth, sentiment cycle & crowding concentration ingestion.

Derived 100% offline from ``bars_daily`` (+ optional ``tradability``) already
stored in the local data lake.  Performs **zero network calls** and refuses to
persist unsettled forming sessions (``hub.resolve_as_of()`` cut-off).
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

__all__ = ["daily"]

# ~3 trading years on initial build when no start date is specified; callers or
# CLI can pass an explicit ``start`` (e.g. ``"2020-01-01"``) for deeper history.
DEFAULT_BUILD_SESSIONS = 750
# Calendar lookback before ``start_day`` so MA20, streaks, H_{t-1}, and 60-day
# crowding percentiles are completely warmed up at ``start_day``.
_WARMUP_CALENDAR_DAYS = 145


def _as_date(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return pd.Timestamp(value).date()


def daily(
    *,
    start: str | None = None,
    end: str | None = None,
    refresh: bool = False,
    deadline_s: float = 600.0,
) -> Any:
    """Derive and upsert ``market_breadth`` rows from settled ``bars_daily``."""
    from src.data import bars as bar_store
    from src.data import breadth, calendar, hub
    from src.data.ingest import IngestReport, cancelled, note, progress
    from src.data.lake import dataset_exists, read_dataset, write_dataset

    started = time.monotonic()
    report = IngestReport(dataset=breadth.DATASET)

    watermark = bar_store.watermark("1d")
    if not watermark:
        report.notes.append("日线尚未入库，请先补 bars_daily")
        return report

    settled_as_of = _as_date(hub.resolve_as_of().date)
    wm_day = _as_date(str(watermark)[:10])
    default_end = min(settled_as_of, wm_day)
    end_day = min(_as_date(end), settled_as_of) if end else default_end

    if start:
        start_day = _as_date(start)
    elif not refresh and dataset_exists(breadth.DATASET):
        existing = read_dataset(breadth.DATASET, columns=["date"])
        if existing is not None and not existing.empty and "date" in existing.columns:
            max_existing = _as_date(str(existing["date"].max())[:10])
            # Re-derive the trailing 3 sessions idempotently plus any new sessions.
            start_day = max_existing - dt.timedelta(days=5)
        else:
            start_day = end_day - dt.timedelta(days=int(DEFAULT_BUILD_SESSIONS * 1.55))
    else:
        sessions = calendar.trading_days(
            (end_day - dt.timedelta(days=DEFAULT_BUILD_SESSIONS * 2)).isoformat(),
            end_day.isoformat(),
        )
        start_day = _as_date(sessions[-DEFAULT_BUILD_SESSIONS]) if sessions else (
            end_day - dt.timedelta(days=365)
        )

    if start_day > end_day:
        report.start = end_day.isoformat()
        report.end = end_day.isoformat()
        report.notes.append("起始日期晚于最新已结算交易日，无需更新")
        return report

    report.start = start_day.isoformat()
    report.end = end_day.isoformat()

    fetch_start = start_day - dt.timedelta(days=_WARMUP_CALENDAR_DAYS)
    years = list(range(fetch_start.year, end_day.year + 1))

    progress(0.15, f"读取本地日线（{fetch_start.isoformat()} .. {report.end}）")
    bars_df = read_dataset(
        "bars_daily",
        filters={"year": years},
        where=(
            '"date" >= ? AND "date" <= ?',
            [pd.Timestamp(fetch_start), pd.Timestamp(end_day)],
        ),
    )
    if bars_df is None or bars_df.empty:
        report.notes.append("该区间本地数据湖无日线数据")
        return report

    if cancelled() or (deadline_s > 0 and time.monotonic() - started >= deadline_s):
        report.notes.append("任务已取消或达到单次时限")
        return report

    trad_df: pd.DataFrame | None = None
    if dataset_exists("tradability"):
        progress(0.35, "关联可交易性面板（ST / 停牌 / 精确涨跌停价）")
        trad_df = read_dataset(
            "tradability",
            filters={"year": years},
            where=(
                '"date" >= ? AND "date" <= ?',
                [fetch_start.isoformat(), end_day.isoformat()],
            ),
        )

    distinct_symbols = int(bars_df["symbol"].nunique()) if "symbol" in bars_df.columns else 0
    progress(0.55, f"向量化计算情绪周期与抱团集中度（{distinct_symbols} 只股票）")
    panel = breadth.build_market_breadth_panel(bars_df, tradability_df=trad_df)
    if panel.empty:
        report.notes.append("有效交易截面为空，未生成市场指标")
        return report

    target_slice = panel.loc[
        (panel["date"] >= report.start) & (panel["date"] <= report.end)
    ].copy()
    if target_slice.empty:
        report.notes.append("目标窗口内无新增已结算交易日")
        return report

    progress(0.85, f"幂等写入 market_breadth（{len(target_slice)} 个交易日）")
    written = write_dataset(
        target_slice,
        breadth.DATASET,
        partition_by=None,
        key=("date",),
        sort_by=("date",),
    )

    report.rows = int(len(target_slice))
    report.sessions = int(target_slice["date"].nunique())
    report.symbols = distinct_symbols
    report.source = "bars_daily+tradability" if (trad_df is not None and not trad_df.empty) else "bars_daily"

    last = target_slice.iloc[-1]
    report.notes.append(
        f"最新截面 {last['date']}：周期={last['cycle_phase']}，结构={last['huddle_state']}，"
        f"样本={int(last['sample_size'])}，落盘总行数={written}"
    )
    note(f"market_breadth 更新 {report.rows} 行（至 {last['date']}）")
    progress(1.0, "全市场情绪周期与抱团度已刷新")
    return report
