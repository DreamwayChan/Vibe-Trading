"""Post-close Dragon-Tiger (龙虎榜) brokerage seat structure batch ingester.

Pulls whole-session disclosures (zero per-symbol N+1 HTTP calls) from Eastmoney
datacenter (paginated ``RPT_DAILYBILLBOARD_DETAILS`` + ``RPT_BILLBOARD_TRADEDETAIL``)
with automatic seamless fallback to Tushare (``top_list`` + ``top_inst``),
deduplicates 1-day vs 3-day disclosures via :mod:`src.data.dragon_tiger`, and
idempotently upserts into the ``dragon_tiger`` lake dataset.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from typing import Any, Sequence

import pandas as pd

logger = logging.getLogger(__name__)

__all__ = ["daily", "fetch_session_raw", "fetch_range_for_symbols"]

DEFAULT_BACKFILL_SESSIONS = 20
_FULL_SESSION_MIN_ROWS = 15
_SYMBOL_CHUNK_SIZE = 20
_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_APPEARANCE_REPORT = "RPT_DAILYBILLBOARD_DETAILS"
_SEAT_BUY_REPORT = "RPT_BILLBOARD_DAILYDETAILSBUY"
_SEAT_SELL_REPORT = "RPT_BILLBOARD_DAILYDETAILSSELL"
_APPEARANCE_COLS = (
    "TRADE_DATE,TRADE_ID,SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,"
    "CLOSE_PRICE,CHANGE_RATE,ACCUM_AMOUNT,BILLBOARD_BUY_AMT,"
    "BILLBOARD_SELL_AMT,BILLBOARD_NET_AMT,EXPLANATION"
)
_SEAT_COLS = (
    "TRADE_DATE,TRADE_ID,SECUCODE,SECURITY_CODE,OPERATEDEPT_NAME,"
    "BUY,SELL,NET,EXPLANATION"
)
_PAGE_SIZE = 500
_MAX_PAGES = 20


def _as_date(value: Any) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return pd.Timestamp(value).date()


def _fetch_eastmoney_paged(
    report_name: str,
    *,
    filter_expr: str,
    sort_columns: str,
    sort_types: str = "-1",
    columns: str = "ALL",
    retries: int = 2,
) -> list[dict[str, Any]]:
    """Fetch all pages of an Eastmoney datacenter report with transient timeout retry."""
    from backtest.loaders import eastmoney_client

    rows: list[dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        payload: Any = None
        last_exc: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                payload = eastmoney_client.get_json(
                    _DATACENTER_URL,
                    params={
                        "reportName": report_name,
                        "columns": columns,
                        "filter": filter_expr,
                        "sortColumns": sort_columns,
                        "sortTypes": sort_types,
                        "pageNumber": str(page),
                        "pageSize": str(_PAGE_SIZE),
                        "source": "WEB",
                        "client": "WEB",
                    },
                )
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                eastmoney_client.reset_eastmoney_session()
                time.sleep(0.5 * (attempt + 1))
        if last_exc is not None:
            raise last_exc
        if not isinstance(payload, dict):
            break
        result = payload.get("result")
        if not isinstance(result, dict):
            break
        data = result.get("data")
        if not isinstance(data, list) or not data:
            break
        batch = [r for r in data if isinstance(r, dict)]
        rows.extend(batch)
        total_pages = result.get("pages")
        if isinstance(total_pages, int) and page >= total_pages:
            break
        if len(batch) < _PAGE_SIZE:
            break
    return rows


def _fetch_eastmoney_session(session_iso: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Batch-fetch one session's appearances and top-5 buy/sell seats from Eastmoney."""
    filt = f"(TRADE_DATE='{session_iso}')"
    appearances = _fetch_eastmoney_paged(
        _APPEARANCE_REPORT,
        filter_expr=filt,
        sort_columns="SECURITY_CODE",
        sort_types="1",
        columns=_APPEARANCE_COLS,
    )
    if not appearances:
        return [], []
    buy_seats = _fetch_eastmoney_paged(
        _SEAT_BUY_REPORT,
        filter_expr=filt,
        sort_columns="SECURITY_CODE",
        sort_types="1",
        columns=_SEAT_COLS,
    )
    for row in buy_seats:
        row.setdefault("SIDE", "BUY")
    sell_seats = _fetch_eastmoney_paged(
        _SEAT_SELL_REPORT,
        filter_expr=filt,
        sort_columns="SECURITY_CODE",
        sort_types="1",
        columns=_SEAT_COLS,
    )
    for row in sell_seats:
        row.setdefault("SIDE", "SELL")
    return appearances, (buy_seats + sell_seats)


def fetch_range_for_symbols(
    symbols: Sequence[str],
    *,
    start_iso: str,
    end_iso: str,
) -> dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Fast multi-year batch fetch for a target symbol list, grouped by ``YYYY-MM-DD``."""
    bare_codes = sorted(
        {
            str(s).strip().upper().split(".", 1)[0].zfill(6)
            for s in symbols
            if str(s or "").strip() and str(s).strip().upper().split(".", 1)[0].isdigit()
        }
    )
    if not bare_codes:
        return {}

    apps_by_day: dict[str, list[dict[str, Any]]] = {}
    seats_by_day: dict[str, list[dict[str, Any]]] = {}

    # Partition by year x 20-symbol chunks so every query stays well under 500-2000 rows (<0.5s)
    y0, y1 = int(start_iso[:4]), int(end_iso[:4])
    for yr in range(y0, y1 + 1):
        w_start = max(start_iso, f"{yr}-01-01")
        w_end = min(end_iso, f"{yr}-12-31")
        if w_start > w_end:
            continue
        for i in range(0, len(bare_codes), _SYMBOL_CHUNK_SIZE):
            chunk = bare_codes[i : i + _SYMBOL_CHUNK_SIZE]
            in_clause = ",".join(f'"{c}"' for c in chunk)
            filt = f"(SECURITY_CODE in ({in_clause}))(TRADE_DATE>='{w_start}')(TRADE_DATE<='{w_end}')"
            apps = _fetch_eastmoney_paged(
                _APPEARANCE_REPORT,
                filter_expr=filt,
                sort_columns="TRADE_DATE,SECURITY_CODE",
                sort_types="1,1",
                columns=_APPEARANCE_COLS,
            )
            if not apps:
                continue
            for row in apps:
                day = str(row.get("TRADE_DATE") or "")[:10]
                if day:
                    apps_by_day.setdefault(day, []).append(row)

            buy_seats = _fetch_eastmoney_paged(
                _SEAT_BUY_REPORT,
                filter_expr=filt,
                sort_columns="TRADE_DATE,SECURITY_CODE",
                sort_types="1,1",
                columns=_SEAT_COLS,
            )
            for row in buy_seats:
                row.setdefault("SIDE", "BUY")
                day = str(row.get("TRADE_DATE") or "")[:10]
                if day:
                    seats_by_day.setdefault(day, []).append(row)

            sell_seats = _fetch_eastmoney_paged(
                _SEAT_SELL_REPORT,
                filter_expr=filt,
                sort_columns="TRADE_DATE,SECURITY_CODE",
                sort_types="1,1",
                columns=_SEAT_COLS,
            )
            for row in sell_seats:
                row.setdefault("SIDE", "SELL")
                day = str(row.get("TRADE_DATE") or "")[:10]
                if day:
                    seats_by_day.setdefault(day, []).append(row)

    return {
        day: (apps_by_day[day], seats_by_day.get(day, []))
        for day in sorted(apps_by_day)
    }


def _fetch_tushare_session(session_iso: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Batch-fetch one session's appearances and seats from Tushare ``top_list`` + ``top_inst``."""
    from src.tools import tushare_fallbacks

    compact = session_iso.replace("-", "")
    pro = tushare_fallbacks._pro_api()
    appearances = tushare_fallbacks._records(pro.top_list(trade_date=compact))
    if not appearances:
        return [], []
    seats = tushare_fallbacks._records(pro.top_inst(trade_date=compact))
    return appearances, seats


def fetch_session_raw(
    session_iso: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """Fetch raw ``(appearances, seats, source_used)`` for ``YYYY-MM-DD`` with dual-source failover."""
    em_err: Exception | None = None
    try:
        apps, seats = _fetch_eastmoney_session(session_iso)
        if apps:
            return apps, seats, "eastmoney"
    except Exception as exc:  # noqa: BLE001
        em_err = exc
        logger.warning("Eastmoney dragon_tiger batch failed for %s: %s", session_iso, exc)

    try:
        apps, seats = _fetch_tushare_session(session_iso)
        if apps:
            return apps, seats, "tushare"
    except Exception as ts_exc:  # noqa: BLE001
        if em_err is not None:
            raise RuntimeError(
                f"dragon_tiger {session_iso} failed on both providers: "
                f"eastmoney={em_err}; tushare={ts_exc}"
            ) from ts_exc
        logger.debug("Tushare dragon_tiger empty/unavailable for %s: %s", session_iso, ts_exc)

    return [], [], ("tushare" if em_err is not None else "eastmoney")


def daily(
    *,
    start: str | None = None,
    end: str | None = None,
    symbols: Sequence[str] | None = None,
    max_sessions: int = 30,
    refresh: bool = False,
    deadline_s: float = 600.0,
) -> Any:
    """Incrementally fetch & upsert settled ``dragon_tiger`` sessions into the local lake."""
    from src.data import calendar, dragon_tiger, hub
    from src.data.ingest import IngestReport, cancelled, checkpoint, note, progress
    from src.data.lake import dataset_exists, read_dataset

    started = time.monotonic()
    report = IngestReport(dataset=dragon_tiger.DATASET)

    settled_as_of = _as_date(hub.resolve_as_of().date)
    end_day = min(_as_date(end), settled_as_of) if end else settled_as_of
    cap = max(1, int(max_sessions))

    if symbols:
        start_day = _as_date(start) if start else (end_day - dt.timedelta(days=365))
        if start_day > end_day:
            report.start = end_day.isoformat()
            report.end = end_day.isoformat()
            return report
        report.start = start_day.isoformat()
        report.end = end_day.isoformat()
        progress(0.15, f"按标的池批量回填龙虎榜（{len(symbols)} 只股票，{report.start}..{report.end}）")
        grouped = fetch_range_for_symbols(
            symbols,
            start_iso=report.start,
            end_iso=report.end,
        )
        frames: list[pd.DataFrame] = []
        for day_iso, (apps_raw, seats_raw) in grouped.items():
            df_day = dragon_tiger.aggregate_session_dragon_tiger(
                apps_raw,
                seats_raw,
                trade_date=day_iso,
                source="eastmoney",
            )
            if not df_day.empty:
                frames.append(df_day)
        if not frames:
            report.notes.append("目标标的池在指定区间内无龙虎榜上榜记录")
            return report
        merged = pd.concat(frames, ignore_index=True)
        dragon_tiger.save_dragon_tiger(merged)
        report.rows = int(len(merged))
        report.sessions = int(merged["date"].nunique())
        report.symbols = int(merged["symbol"].nunique())
        report.source = "eastmoney"
        dist_txt = ", ".join(
            f"{k}={int(v)}" for k, v in sorted(merged["seat_structure"].value_counts().items())
        )
        report.notes.append(f"席位结构分布：{dist_txt}")
        note(f"dragon_tiger 标的池回填 {report.rows} 行 / {report.sessions} 日 / {report.symbols} 股")
        progress(1.0, "标的池龙虎榜回填完成")
        return report

    existing_dates: set[str] = set()
    if dataset_exists(dragon_tiger.DATASET):
        existing_df = read_dataset(dragon_tiger.DATASET, columns=["date"])
        if existing_df is not None and not existing_df.empty and "date" in existing_df.columns:
            vc = existing_df["date"].dropna().astype(str).str.slice(0, 10).value_counts()
            # Only treat a date as fully ingested when it carries a whole-market board (>=15 rows)
            existing_dates = {str(d) for d, cnt in vc.items() if int(cnt) >= _FULL_SESSION_MIN_ROWS}

    if start:
        start_day = _as_date(start)
    elif not refresh and existing_dates:
        max_existing = _as_date(max(existing_dates))
        start_day = max_existing + dt.timedelta(days=1)
    else:
        default_n = min(cap, DEFAULT_BACKFILL_SESSIONS)
        cand_days = calendar.trading_days(
            (end_day - dt.timedelta(days=max(default_n * 3, 45))).isoformat(),
            end_day.isoformat(),
        )
        start_day = (
            _as_date(cand_days[-default_n])
            if cand_days
            else (end_day - dt.timedelta(days=30))
        )

    if start_day > end_day:
        report.start = end_day.isoformat()
        report.end = end_day.isoformat()
        report.notes.append("龙虎榜已同步至最新已结算交易日，无需增量拉取")
        return report

    all_sessions = calendar.trading_days(start_day.isoformat(), end_day.isoformat())
    if not refresh and existing_dates:
        target_sessions = [d for d in all_sessions if d not in existing_dates]
    else:
        target_sessions = list(all_sessions)

    if len(target_sessions) > cap:
        # Pull the most recent `cap` sessions when no explicit start was requested,
        # or advance forward from `start` when backfilling an explicit range.
        target_sessions = target_sessions[:cap] if start else target_sessions[-cap:]

    if not target_sessions:
        report.start = start_day.isoformat()
        report.end = end_day.isoformat()
        report.notes.append("目标区间内交易日均已入湖，无需重复拉取")
        return report

    report.start = target_sessions[0]
    report.end = target_sessions[-1]

    sources_seen: list[str] = []
    symbols_seen: set[str] = set()
    total_rows = 0
    done_sessions = 0
    structure_counts: dict[str, int] = {}

    for idx, session_iso in enumerate(target_sessions, start=1):
        if cancelled() or (deadline_s > 0 and time.monotonic() - started >= deadline_s):
            report.notes.append(f"达到单次时限或已取消，已完成 {done_sessions}/{len(target_sessions)} 个交易日")
            break

        progress(
            min(0.95, (idx - 1) / max(len(target_sessions), 1)),
            f"拉取盘后龙虎榜 {session_iso}（{idx}/{len(target_sessions)}）",
        )
        try:
            apps_raw, seats_raw, src_used = fetch_session_raw(session_iso)
        except Exception as exc:  # noqa: BLE001
            report.skipped += 1
            report.notes.append(f"{session_iso} 拉取失败：{exc}")
            continue

        if not apps_raw:
            report.skipped += 1
            report.notes.append(f"{session_iso} 暂无已发布龙虎榜记录（可能尚未披露或休市）")
            continue

        session_df = dragon_tiger.aggregate_session_dragon_tiger(
            apps_raw,
            seats_raw,
            trade_date=session_iso,
            source=src_used,
        )
        if session_df.empty:
            report.skipped += 1
            continue

        dragon_tiger.save_dragon_tiger(session_df)
        done_sessions += 1
        total_rows += int(len(session_df))
        if src_used not in sources_seen:
            sources_seen.append(src_used)
        symbols_seen.update(session_df["symbol"].astype(str).tolist())
        for st, cnt in session_df["seat_structure"].value_counts().items():
            structure_counts[str(st)] = structure_counts.get(str(st), 0) + int(cnt)

        checkpoint(
            {"session": session_iso, "done": idx, "total": len(target_sessions)},
            done=idx,
            total=len(target_sessions),
        )

    report.rows = total_rows
    report.sessions = done_sessions
    report.symbols = len(symbols_seen)
    report.source = "+".join(sources_seen) if sources_seen else ""

    if structure_counts:
        summary_bits = ", ".join(f"{k}={v}" for k, v in sorted(structure_counts.items()))
        report.notes.append(f"席位结构分布：{summary_bits}")
    note(f"dragon_tiger 入湖 {report.rows} 行 / {report.sessions} 个交易日")
    progress(1.0, "龙虎榜席位结构已同步")
    return report
