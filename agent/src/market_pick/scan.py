"""Screen Eastmoney boards with the dual-track rule; one OHLCV pull for unique names."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from functools import partial
from typing import Any

import numpy as np
import pandas as pd

from src.data.lake_fetch import FetchStats, fetch_lake_first, read_lake
from src.market_pick.boards import (
    BoardUniverse,
    load_board_universe,
    load_cached_members,
    member_coverage,
    unique_symbols,
)
from src.market_pick.models import BoardScore, MarketPickResult
from src.market_pick.score import (
    assign_board_scores,
    build_reason,
    load_catalog_gates,
    map_leader,
)
from src.monitor.scan import _apply_same_day_overlay, _fetch_universe_ohlcv
from src.monitor.trend_regime import (
    CSI300,
    TrendPlan,
    add_plan_counts,
    classify_structure,
    horizons_from_close,
    plan_from_frames,
)
from src.sector_pick.score import close_panel, timing_and_momentum

logger = logging.getLogger(__name__)

_DEFAULT_LOOKBACK_DAYS = 400


def _settled_end(as_of_date: date, *, today: date | None = None) -> date:
    """Last bar date the loader cache will keep on disk.

    ``loader_cache_put`` refuses a range ending today (its last bar is still
    forming) and the cache key is content-addressed on (start, end), so asking
    for ``end=today`` meant nothing was ever written: every cold start — and
    every server restart — re-downloaded the whole universe. At ~4600 symbols
    over a 400-day window that is ~230 batched ``daily`` calls, which is
    exactly what kept tripping Tushare's per-minute cap.

    Fetching through the previous *weekday* instead makes the window stable
    (Saturday, Sunday and Monday all resolve to Friday), while
    ``_apply_same_day_overlay`` still patches today's provisional bar from live
    quotes. A historical ``as_of`` is already settled and is left untouched.
    """
    today = today if today is not None else date.today()
    if as_of_date < today:
        return as_of_date
    settled = today - timedelta(days=1)
    while settled.weekday() >= 5:
        settled -= timedelta(days=1)
    return settled


FetchOhlcv = Callable[
    [list[str], str, str, str, str],
    tuple[dict[str, pd.DataFrame], dict[str, str]],
]


class MarketPickError(ValueError):
    """User-correctable market-pick configuration / scan error."""


def run_market_pick_scan(
    *,
    as_of: date | None = None,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    boards: list[BoardUniverse] | None = None,
    fetch_ohlcv: FetchOhlcv | None = None,
    refresh_lists: bool = False,
    source: str = "auto",
    interval: str = "1D",
) -> MarketPickResult:
    """Classify unique constituents once, then aggregate RS/knife per board.

    Bars come from the data lake when it covers the requested window, and only
    the gaps are pulled from a loader (see :func:`_default_fetch`). ``boards`` /
    ``fetch_ohlcv`` are injected by tests so a unit scan never hits Eastmoney,
    Tushare or the lake.
    """
    as_of_date = as_of or date.today()
    universe = boards if boards is not None else load_board_universe(
        as_of_date, refresh_lists=refresh_lists
    )
    symbols = unique_symbols(universe)
    # Anchor both ends on the settled date: the loader cache key is
    # content-addressed on (start, end), so deriving ``start`` from today would
    # give Saturday, Sunday and Monday three different keys and miss every time.
    settled_end = _settled_end(as_of_date)
    start = (settled_end - timedelta(days=max(30, lookback_days))).isoformat()
    end = settled_end.isoformat()
    # Filled in place by ``_default_fetch``; stays empty when a test injects its
    # own fetcher, which is why ``bars_source`` is None rather than a guess.
    fetch_stats = FetchStats()
    fetcher = fetch_ohlcv or partial(_default_fetch, stats=fetch_stats)
    fetch_symbols = list(symbols)
    if CSI300 not in fetch_symbols:
        fetch_symbols.append(CSI300)
    # Tushare daily() is the only batchable A-share path. ``auto`` would start
    # at Tencent and walk thousands of 501/RST errors before reaching it.
    ohlcv_source = source
    if ohlcv_source == "auto":
        try:
            from backtest.loaders.tushare_pool import resolve_tushare_tokens

            if resolve_tushare_tokens():
                ohlcv_source = "tushare"
        except Exception:  # noqa: BLE001 — keep auto if the pool cannot load
            ohlcv_source = source

    data_map, fetch_errors = fetcher(fetch_symbols, start, end, ohlcv_source, interval)
    is_provisional = False
    # Only overlay live quotes for today's forming session: overlaying on a
    # historical ``as_of`` would overwrite that settled date with today's tape.
    if data_map and as_of_date == date.today():
        try:
            data_map, provisional_map, _ = _apply_same_day_overlay(
                data_map, as_of_date=as_of_date
            )
            is_provisional = any(provisional_map.values())
        except Exception as exc:  # noqa: BLE001 — classify on T-1 bars
            logger.warning("market-pick live overlay skipped: %s", exc)

    price_basis = "raw"
    if data_map and fetch_ohlcv is None:
        data_map, price_basis = _apply_lake_qfq(
            data_map, start=start, end=as_of_date.isoformat()
        )

    market_close, market_regime, mom120 = _market_from_map(data_map, fetch_errors)
    horizons = horizons_from_close(market_close)
    plans = _classify_plans(data_map, market_close, skip={CSI300})

    rows: list[BoardScore] = []
    for board in universe:
        rows.append(_score_board(board, data_map, plans))

    from src.data.breadth import compute_breadth_from_map

    breadth_snap = compute_breadth_from_map(data_map, as_of=as_of_date.isoformat())
    gates = load_catalog_gates(as_of_date.isoformat())
    winner, stance = assign_board_scores(
        rows,
        market_regime=market_regime,
        catalog_gates=gates,
        allow_bear_huddle=breadth_snap.allows_bear_huddle_watch,
    )
    _tag_duplicate_boards(rows, universe)
    baseline_as_of = _attach_history_deltas(rows, as_of=as_of_date.isoformat())
    map_row = map_leader(rows)
    breadth_capped = False
    if breadth_snap.sufficient_sample:
        if breadth_snap.stance_cap == "none" and stance != "none":
            stance = "none"
            winner = None
            breadth_capped = True
        elif breadth_snap.stance_cap == "half_watch" and stance == "full":
            stance = "half_watch"
            breadth_capped = True
    reason = build_reason(
        winner,
        stance,
        market_regime=market_regime,
        map_row=map_row,
        horizons=horizons,
        breadth_summary=breadth_snap.summary if breadth_snap.sufficient_sample else None,
        breadth_capped=breadth_capped,
    )
    scanned_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    recommended = winner.bk if winner is not None and stance != "none" else None
    coverage = member_coverage(universe)
    degraded = _degraded_reason(universe, coverage, syncing=refresh_lists)
    breadth_payload = breadth_snap.to_dict()
    ind_crowding = _compute_realtime_industry_crowding(
        universe, data_map, as_of=as_of_date.isoformat()
    )
    if ind_crowding is not None:
        breadth_payload["realtime_industry_crowding"] = ind_crowding

    return MarketPickResult(
        as_of=as_of_date.isoformat(),
        scanned_at=scanned_at,
        market_regime=market_regime,
        mom120=mom120,
        stance=stance,
        reason=reason,
        recommended_bk=recommended,
        map_bk=map_row.bk if map_row is not None else None,
        unique_symbols=len(symbols),
        ohlcv_ok=len([code for code in symbols if code in data_map]),
        fetch_error_count=len(fetch_errors),
        member_coverage=round(coverage, 4),
        degraded_reason=degraded,
        bars_source=fetch_stats.label(),
        provisional=is_provisional,
        price_basis=price_basis,
        delta_baseline_as_of=baseline_as_of,
        boards=rows,
        horizons=horizons,
        breadth=breadth_payload,
    )


_COVERAGE_OK = 0.98


def _degraded_reason(
    universe: list[BoardUniverse],
    coverage: float,
    *,
    syncing: bool = False,
) -> str | None:
    """Plain-language note when the screen rests on a partial board universe.

    Routine scans run strictly offline against the local board baseline (zero
    Eastmoney API calls); missing boards are only pulled when the user explicitly
    triggers a taxonomy sync.
    """
    if coverage >= _COVERAGE_OK:
        return None
    missing = sum(1 for board in universe if not board.symbols)
    if syncing:
        return (
            f"板块成分覆盖 {coverage:.0%}（{missing}/{len(universe)} 个板块待补全），"
            "后台正在低频率补拉，完成后重新扫描即为全市场结果。"
        )
    return (
        f"板块成分覆盖 {coverage:.0%}（{missing}/{len(universe)} 个板块暂无本地成分缓存），"
        "日常扫描不主动请求东财接口；如需补全可低频点击「同步东财板块」。"
    )


def _default_fetch(
    symbols: list[str],
    start: str,
    end: str,
    source: str,
    interval: str,
    *,
    stats: FetchStats | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Serve the screen from the data lake, closing only gaps from the network.

    The lake is the system of record for settled daily bars: ingestion fills it
    once, and every consumer reads it instead of re-downloading. Before this,
    the screen pulled the whole 400-day window from the loader on every new
    session — ~4600 names, ~230 batched ``daily`` calls — even when the data
    centre had written the same bars minutes earlier.

    The split/splice rules live in :mod:`src.data.lake_fetch` so the monitor
    board and this screen cannot drift apart. ``stats`` is filled in place so
    the caller can stamp the result with where its bars came from.
    """
    data_map, errors, _ = fetch_lake_first(
        symbols,
        start=start,
        end=end,
        source=source,
        interval=interval,
        network=_fetch_universe_ohlcv,
        label="market-pick",
        stats=stats,
    )
    return data_map, errors


def _market_from_map(
    data_map: dict[str, pd.DataFrame],
    fetch_errors: dict[str, str],
) -> tuple[pd.Series | None, str | None, float | None]:
    frame = data_map.get(CSI300)
    if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
        logger.warning(
            "market-pick CSI 300 missing: %s",
            fetch_errors.get(CSI300) or "no OHLCV bars returned",
        )
        return None, None, None
    series = frame["close"].dropna()
    snap = classify_structure(series)
    if snap is None:
        return series, None, None
    return series, snap.regime, round(float(snap.mom120), 4)


def _classify_plans(
    data_map: dict[str, pd.DataFrame],
    market_close: pd.Series | None,
    *,
    skip: set[str],
) -> dict[str, TrendPlan]:
    """One plan per symbol. Missing CSI 300 → empty dict (no false longs)."""
    if market_close is None:
        return {}
    out: dict[str, TrendPlan] = {}
    for symbol, frame in data_map.items():
        if symbol in skip or frame is None or getattr(frame, "empty", True):
            continue
        if "close" not in frame.columns:
            continue
        plan = plan_from_frames(frame["close"], market_close)
        if plan is not None:
            out[symbol] = plan
    return out


def _score_board(
    board: BoardUniverse,
    data_map: dict[str, pd.DataFrame],
    plans: dict[str, TrendPlan],
) -> BoardScore:
    counts = {
        "classified": 0,
        "rs_n": 0,
        "dip_n": 0,
        "knife_n": 0,
        "wait_n": 0,
        "sell_n": 0,
    }
    for symbol in board.symbols:
        plan = plans.get(symbol)
        if plan is None:
            continue
        add_plan_counts(plan, counts)
    classified = counts["classified"]
    rs_share = (counts["rs_n"] / classified) if classified else None
    knife_share = (counts["knife_n"] / classified) if classified else None
    metrics = _board_ew_metrics(board.symbols, data_map)
    return BoardScore(
        bk=board.bk,
        name=board.name,
        board_type=board.board_type,
        classified=classified,
        universe_size=len(board.symbols),
        rs_n=counts["rs_n"],
        dip_n=counts["dip_n"],
        knife_n=counts["knife_n"],
        wait_n=counts["wait_n"],
        sell_n=counts["sell_n"],
        rs_share=rs_share,
        knife_share=knife_share,
        ret_20d=metrics["ret_20d"],
        timing_mult=metrics["timing_mult"],
        ew_ma20_ratio=metrics["ew_ma20_ratio"],
    )


def _board_ew_metrics(
    symbols: list[str],
    data_map: dict[str, pd.DataFrame],
) -> dict[str, float | None]:
    """Equal-weight MA20 timing and 20-session return for the board.

    Timing is a recommendation gate (below MA20 cannot be the pick). 20-day
    return stays display-only and is not a rank input.
    """
    subset = {
        code: data_map[code]
        for code in symbols
        if code in data_map
    }
    return timing_and_momentum(close_panel(subset))


_QFQ_PRICE_COLS = ("open", "high", "low", "close")


def apply_qfq_to_frame(
    frame: pd.DataFrame,
    factor_series: pd.Series,
) -> pd.DataFrame:
    """Re-base one symbol's OHLC onto forward-adjusted (QFQ) prices.

    Missing or non-positive factors are filled forward then backward; dividing
    by the latest filled factor guarantees the newest bar (and any same-day
    live quote appended after it) stays at its raw tape price with zero seam.
    """
    if frame is None or frame.empty or factor_series is None or factor_series.empty:
        return frame
    factors = pd.to_numeric(factor_series, errors="coerce")
    factors = factors.where(factors > 0).dropna()
    if factors.empty:
        return frame
    idx = pd.to_datetime(frame.index, errors="coerce").normalize()
    if idx.isna().all():
        return frame
    aligned = factors.reindex(idx).ffill().bfill()
    if aligned.isna().all():
        return frame
    latest = float(aligned.iloc[-1])
    if not np.isfinite(latest) or latest <= 0:
        return frame
    scale = (aligned / latest).to_numpy(dtype=float)
    # Most stocks have no corporate action inside a 400-day window: skip copy.
    if np.allclose(scale, 1.0, rtol=0.0, atol=1e-7, equal_nan=True):
        return frame
    out = frame.copy()
    for col in _QFQ_PRICE_COLS:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").to_numpy(dtype=float) * scale
    return out


def _apply_lake_qfq(
    data_map: dict[str, pd.DataFrame],
    *,
    start: str,
    end: str,
) -> tuple[dict[str, pd.DataFrame], str]:
    """Attach lake ``adj_factor`` in memory to compute QFQ prices without altering lake rows."""
    if not data_map:
        return data_map, "raw"
    try:
        from src.data.lake import dataset_exists, read_dataset

        if not dataset_exists("bars_daily"):
            return data_map, "raw"
        start_ts = pd.Timestamp(start)
        end_ts = pd.Timestamp(end) + pd.Timedelta(days=1)
        years = list(range(start_ts.year, end_ts.year + 1))
        factors_df = read_dataset(
            "bars_daily",
            columns=["symbol", "date", "adj_factor"],
            filters={"year": years},
            where=(
                '"date" >= ? AND "date" <= ? AND "adj_factor" IS NOT NULL AND "adj_factor" > 0',
                [start_ts, end_ts],
            ),
        )
    except Exception as exc:  # noqa: BLE001 — fall back cleanly to raw prices
        logger.debug("market-pick QFQ adj_factor read skipped: %s", exc)
        return data_map, "raw"

    if factors_df is None or factors_df.empty or "adj_factor" not in factors_df.columns:
        return data_map, "raw"

    wanted = set(data_map.keys())
    factors_df = factors_df[factors_df["symbol"].isin(wanted)]
    if factors_df.empty:
        return data_map, "raw"

    factors_df = factors_df.assign(
        date=pd.to_datetime(factors_df["date"], errors="coerce").dt.normalize()
    ).dropna(subset=["date", "adj_factor"])
    if factors_df.empty:
        return data_map, "raw"

    factors_df = factors_df.sort_values(["symbol", "date"], kind="stable")
    adjusted = dict(data_map)
    covered = 0
    for sym, part in factors_df.groupby("symbol", sort=False):
        code = str(sym)
        if code == CSI300 or code not in adjusted:
            continue
        series = pd.Series(
            pd.to_numeric(part["adj_factor"], errors="coerce").to_numpy(dtype=float),
            index=part["date"],
        )
        series = series[~series.index.duplicated(keep="last")]
        if series.empty:
            continue
        covered += 1
        adjusted[code] = apply_qfq_to_frame(adjusted[code], series)
    return adjusted, ("qfq" if covered > 0 else "raw")


def _tag_duplicate_boards(
    rows: list[BoardScore],
    universe: list[BoardUniverse],
) -> None:
    """Flag parent/child boards whose constituent sets are identical (e.g., 银行 vs 银行Ⅱ)."""
    members_by_bk = {
        board.bk.upper(): frozenset(board.symbols)
        for board in universe
        if board.symbols
    }
    ordered = sorted(
        rows,
        key=lambda row: (
            0 if row.rank is not None else 1,
            row.rank if row.rank is not None else 99999,
            0 if row.catalog_key else 1,
            len(row.name),
            row.bk,
        ),
    )
    canonical_by_key: dict[tuple[str, frozenset[str]], str] = {}
    for row in ordered:
        row.same_stats_as = None
        syms = members_by_bk.get(row.bk.upper())
        if not syms:
            continue
        sig = (row.board_type, syms)
        first_bk = canonical_by_key.get(sig)
        if first_bk is None:
            canonical_by_key[sig] = row.bk
        else:
            row.same_stats_as = first_bk


def _attach_history_deltas(rows: list[BoardScore], *, as_of: str) -> str | None:
    """Compute per-board rank_delta and rs_delta against the latest prior snapshot."""
    try:
        from src.market_pick.store import list_snapshot_dates, load_day_snapshot

        prior_dates = [d for d in list_snapshot_dates() if d < as_of]
        if not prior_dates:
            return None
        baseline = load_day_snapshot(prior_dates[-1])
        if baseline is None or not baseline.boards:
            return None
    except Exception as exc:  # noqa: BLE001 — deltas are optional enrichment
        logger.debug("market-pick history delta skipped: %s", exc)
        return None

    prev_by_bk = {b.bk.upper(): b for b in baseline.boards}
    for row in rows:
        prev = prev_by_bk.get(row.bk.upper())
        if prev is None:
            continue
        if row.rank is not None and prev.rank is not None:
            row.rank_delta = int(prev.rank) - int(row.rank)
        if row.rs_share is not None and prev.rs_share is not None:
            row.rs_delta = round(float(row.rs_share) - float(prev.rs_share), 4)
    return baseline.as_of


def inspect_board_members(
    bk: str,
    *,
    as_of: date | None = None,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """Offline constituent drill-down for one Eastmoney board (zero Eastmoney/vendor calls)."""
    from src.market_pick.store import load_day_snapshot, load_latest_snapshot

    bk_upper = str(bk or "").strip().upper()
    if not bk_upper:
        raise MarketPickError("board bk code is required")

    snap = load_day_snapshot(as_of.isoformat()) if as_of is not None else load_latest_snapshot()
    target_date = (
        as_of
        if as_of is not None
        else (date.fromisoformat(snap.as_of) if snap is not None else date.today())
    )
    board_meta = None
    if snap is not None:
        for row in snap.boards:
            if row.bk.upper() == bk_upper:
                board_meta = row
                break

    symbols = load_cached_members(target_date, bk_upper)
    if not symbols:
        return {
            "bk": bk_upper,
            "name": board_meta.name if board_meta is not None else bk_upper,
            "board_type": board_meta.board_type if board_meta is not None else "industry",
            "as_of": target_date.isoformat(),
            "market_regime": snap.market_regime if snap is not None else None,
            "price_basis": "raw",
            "total_members": 0,
            "classified": 0,
            "counts": {"rs": 0, "dip": 0, "knife": 0, "other": 0, "unclassified": 0},
            "members": [],
        }

    settled_end = _settled_end(target_date)
    start = (settled_end - timedelta(days=max(30, lookback_days))).isoformat()
    end = settled_end.isoformat()
    query_symbols = list(symbols)
    if CSI300 not in query_symbols:
        query_symbols.append(CSI300)

    stored = read_lake(query_symbols, start=start, end=end, interval="1D")
    data_map = dict(stored.frames)
    if data_map and target_date == date.today():
        try:
            data_map, _, _ = _apply_same_day_overlay(data_map, as_of_date=target_date)
        except Exception as exc:  # noqa: BLE001
            logger.debug("board drill-down live overlay skipped: %s", exc)

    data_map, price_basis = _apply_lake_qfq(
        data_map, start=start, end=target_date.isoformat()
    )
    market_close, market_regime, _ = _market_from_map(data_map, {})
    plans = _classify_plans(data_map, market_close, skip={CSI300})

    bucket_rank = {"rs": 0, "dip": 1, "other": 2, "knife": 3, "unclassified": 4}
    counts = {"rs": 0, "dip": 0, "knife": 0, "other": 0, "unclassified": 0}
    members: list[dict[str, Any]] = []
    for code in symbols:
        frame = data_map.get(code)
        plan = plans.get(code)
        close_px: float | None = None
        ret_20d: float | None = None
        mom120: float | None = None
        bias_ma20: float | None = None
        if frame is not None and not getattr(frame, "empty", True) and "close" in frame.columns:
            closes = pd.to_numeric(frame["close"], errors="coerce").dropna().to_numpy(dtype=float)
            if len(closes) >= 1 and np.isfinite(closes[-1]) and closes[-1] > 0:
                close_px = round(float(closes[-1]), 3)
            if len(closes) > 20 and closes[-21] > 0:
                ret_20d = round(float(closes[-1] / closes[-21] - 1.0), 4)
            if len(closes) > 120 and closes[-121] > 0:
                mom120 = round(float(closes[-1] / closes[-121] - 1.0), 4)
            if len(closes) >= 20:
                ma20 = float(np.mean(closes[-20:]))
                if ma20 > 0:
                    bias_ma20 = round(float((closes[-1] - ma20) / ma20), 4)

        if plan is None:
            bucket = "unclassified"
            counts["unclassified"] += 1
        elif plan.stock_regime == "bull":
            bucket = "rs"
            counts["rs"] += 1
        elif plan.stock_regime == "bear":
            bucket = "knife"
            counts["knife"] += 1
        elif plan.action == "buy_dip":
            bucket = "dip"
            counts["dip"] += 1
        else:
            bucket = "other"
            counts["other"] += 1

        members.append(
            {
                "symbol": code,
                "bucket": bucket,
                "stock_regime": plan.stock_regime if plan is not None else None,
                "swing": plan.swing if plan is not None else None,
                "action": plan.action if plan is not None else None,
                "close": close_px,
                "ret_20d": ret_20d,
                "mom120": mom120,
                "bias_ma20": bias_ma20,
            }
        )

    members.sort(
        key=lambda item: (
            bucket_rank.get(item["bucket"], 9),
            -(item["ret_20d"] if item["ret_20d"] is not None else -999.0),
            item["symbol"],
        )
    )
    return {
        "bk": bk_upper,
        "name": board_meta.name if board_meta is not None else bk_upper,
        "board_type": board_meta.board_type if board_meta is not None else "industry",
        "as_of": target_date.isoformat(),
        "market_regime": market_regime or (snap.market_regime if snap is not None else None),
        "price_basis": price_basis,
        "total_members": len(symbols),
        "classified": len(symbols) - counts["unclassified"],
        "counts": counts,
        "members": members,
    }


def _compute_realtime_industry_crowding(
    universe: list[BoardUniverse],
    data_map: dict[str, pd.DataFrame],
    *,
    as_of: str,
) -> dict[str, Any] | None:
    """Compute realtime-only industry turnover & limit-up concentration (HHI).

    Kept separate from the historical ``market_breadth`` lake table on purpose:
    board member snapshots are point-in-time and must not leak survivorship bias
    into multi-year backtest features.
    """
    from src.data.tradability import limit_prices

    industries = [b for b in universe if b.board_type == "industry" and b.symbols]
    if len(industries) < 5 or not data_map:
        return None

    cutoff = pd.Timestamp(as_of).normalize()
    sym_amt_raw: dict[str, float] = {}
    sym_amt_fb: dict[str, float] = {}
    sym_is_lu: dict[str, bool] = {}

    needed = {str(s).strip().upper() for b in industries for s in b.symbols if s}
    for sym in needed:
        frame = data_map.get(sym)
        if frame is None or frame.empty or "close" not in frame.columns:
            continue
        idx = pd.to_datetime(frame.index, errors="coerce").normalize()
        sub = frame.loc[idx.notna() & (idx <= cutoff)]
        if len(sub) < 2:
            continue
        last = sub.iloc[-1]
        prev = sub.iloc[-2]
        c_now = float(pd.to_numeric(last.get("close"), errors="coerce"))
        c_prev = float(pd.to_numeric(prev.get("close"), errors="coerce"))
        if not (np.isfinite(c_now) and np.isfinite(c_prev) and c_now > 0 and c_prev > 0):
            continue
        vol = (
            float(pd.to_numeric(last.get("volume"), errors="coerce"))
            if "volume" in sub.columns
            else np.nan
        )
        if "volume" in sub.columns and (not np.isfinite(vol) or vol <= 0):
            continue
        if "amount" in sub.columns:
            amt = float(pd.to_numeric(last.get("amount"), errors="coerce"))
            if np.isfinite(amt) and amt > 0:
                sym_amt_raw[sym] = amt
        if np.isfinite(vol) and vol > 0:
            sym_amt_fb[sym] = c_now * vol * 100.0

        lu_px, _ = limit_prices(c_prev, sym, is_st=False)
        ret = c_now / c_prev - 1.0
        if lu_px is not None and abs(ret) <= 0.31:
            sym_is_lu[sym] = c_now >= lu_px - max(0.005, lu_px * 0.0005)

    active_count = max(len(sym_amt_fb), len(sym_amt_raw))
    if active_count < 20:
        return None
    sym_amt = sym_amt_raw if len(sym_amt_raw) >= 0.85 * active_count else sym_amt_fb

    board_amts: list[tuple[str, str, float]] = []
    board_lus: list[tuple[str, str, int]] = []
    for board in industries:
        codes = [str(s).strip().upper() for s in board.symbols if s]
        b_amt = sum(sym_amt.get(c, 0.0) for c in codes)
        b_lu = sum(1 for c in codes if sym_is_lu.get(c, False))
        if b_amt > 0:
            board_amts.append((board.bk, board.name, b_amt))
        if b_lu > 0:
            board_lus.append((board.bk, board.name, b_lu))

    if len(board_amts) < 5:
        return None

    tot_amt = sum(x[2] for x in board_amts)
    if tot_amt <= 0:
        return None
    board_amts.sort(key=lambda x: (-x[2], x[0]))
    top3_share = round(sum(x[2] for x in board_amts[:3]) / tot_amt, 4)
    top_amt_list = [
        {"bk": bk, "name": name, "share": round(val / tot_amt, 4)}
        for bk, name, val in board_amts[:3]
    ]

    tot_lu = sum(x[2] for x in board_lus)
    lu_hhi: float | None = None
    top_lu_list: list[dict[str, Any]] = []
    if tot_lu > 0:
        board_lus.sort(key=lambda x: (-x[2], x[0]))
        top_lu_list = [
            {"bk": bk, "name": name, "limit_up_count": cnt}
            for bk, name, cnt in board_lus[:3]
        ]
        if tot_lu >= 3:
            lu_hhi = round(sum((cnt / tot_lu) ** 2 for _, _, cnt in board_lus), 4)

    return {
        "scope": "realtime_snapshot_only",
        "industry_count": len(board_amts),
        "top3_industry_amount_share": top3_share,
        "top_amount_industries": top_amt_list,
        "industry_limit_up_hhi": lu_hhi,
        "top_limit_up_industries": top_lu_list,
    }
