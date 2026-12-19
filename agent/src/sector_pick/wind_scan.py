"""Historical validation of the sector wind detector on catalog sectors.

Research-only. For each enabled sector it loads the run universe through the
same data-centre path as the sector scan, computes the wind score and checks
whether it predicted T+1-executable excess return over CSI 300. A sector that
fails validation is reported as such and must not feed factor search.

``actionable`` is a research state (launch or main, and the score validated).
Every payload still has ``tradable`` false and ``block_reason`` ``uncausal_scan``.
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from src.api.helpers import RUNS_DIR
from src.monitor.trend_regime import CSI300
from src.monitor.universe import load_run_universe
from src.monitor.uncausal import stamp_research_only
from src.sector_pick.catalog import CATALOG
from src.sector_pick.scan import _fetch_bars, _run_source_interval
from src.sector_pick.wind import (
    detect_sector_wind,
    select_leader_and_core_army,
    validate_leader_spillover,
    validate_wind_predictiveness,
)

_ORIG_FETCH_BARS = _fetch_bars


def _expected_settled_session(end: str, interval: str = "1D") -> pd.Timestamp:
    """Latest settled exchange session on or before ``end`` (Beijing calendar aware)."""
    from src.data.calendar import cached_previous_trading_day
    from src.data.lake_fetch import settled_daily_end

    capped = settled_daily_end(end, interval=interval)
    capped_day = pd.Timestamp(capped).date()
    session_iso = cached_previous_trading_day(capped_day + timedelta(days=1))
    if not session_iso:
        d = capped_day
        while d.weekday() >= 5:
            d -= timedelta(days=1)
        session_iso = d.isoformat()
    return pd.Timestamp(session_iso)


def _fast_lake_or_fetch_bars(
    symbols: list[str],
    *,
    start: str,
    end: str,
    source: str,
    interval: str,
) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
    """Read settled QFQ daily bars straight from the local lake in <0.1s when covered,
    topping up only any missing settled tail sessions via ``_fetch_bars`` so stale lakes
    advance to the latest trading day without full-history pulls on delisted/IPO names.
    """
    if _fetch_bars is not _ORIG_FETCH_BARS or str(interval).upper() not in ("1D", "D", "1DAY"):
        return _fetch_bars(symbols, start=start, end=end, source=source, interval=interval)
    try:
        from src.data import bars as bar_store
        from src.data import hub

        long_df = hub.adjusted_bars("1d", symbols=symbols, start=start, end=end, mode="qfq")
        if long_df is not None and not long_df.empty:
            by_sym = bar_store.bars_by_symbol(long_df)
            out: dict[str, pd.DataFrame] = {}
            for sym, df in by_sym.items():
                if df is not None and len(df) >= 15:
                    out[sym] = df.sort_index()
            min_needed = 1 if len(symbols) == 1 else max(3, int(len(symbols) * 0.70))
            if len(out) >= min_needed:
                latest_bar = max(pd.Timestamp(df.index.max()) for df in out.values())
                expected_ts = _expected_settled_session(end, interval=interval)
                if latest_bar >= expected_ts:
                    return out, {}
                gap_days = (expected_ts - latest_bar).days
                if 0 < gap_days <= 20:
                    tail_start = (latest_bar.date() + timedelta(days=1)).isoformat()
                    try:
                        tail_map, _ = _fetch_bars(
                            list(out.keys()),
                            start=tail_start,
                            end=end,
                            source=source,
                            interval=interval,
                        )
                        for sym, tail_df in (tail_map or {}).items():
                            if sym not in out or tail_df is None or tail_df.empty:
                                continue
                            sym_last = pd.Timestamp(out[sym].index.max())
                            new_rows = tail_df.loc[pd.to_datetime(tail_df.index) > sym_last]
                            if not new_rows.empty:
                                out[sym] = pd.concat([out[sym], new_rows]).sort_index()
                    except Exception:  # noqa: BLE001 — fail-soft to existing lake bars if offline
                        pass
                    return out, {}
    except Exception:  # noqa: BLE001
        pass
    return _fetch_bars(symbols, start=start, end=end, source=source, interval=interval)

logger = logging.getLogger(__name__)

_DEFAULT_LOOKBACK_DAYS = 700


def _wide(data_map: dict[str, pd.DataFrame], col: str) -> pd.DataFrame:
    cols = {c: f[col] for c, f in data_map.items() if f is not None and not f.empty and col in f.columns}
    return pd.DataFrame(cols).sort_index()


def evaluate_sector_wind(
    data_map: dict[str, pd.DataFrame],
    benchmark: pd.DataFrame,
    horizon: int = 5,
) -> dict:
    """Pure evaluation on already-loaded bars (testable without network)."""
    close = _wide(data_map, "close")
    opens = _wide(data_map, "open")
    if close.shape[1] < 3:
        return stamp_research_only({
            "status": "insufficient_members",
            "members": int(close.shape[1]),
        })
    first_cols = next(iter(data_map.values())).columns
    high = _wide(data_map, "high") if "high" in first_cols else None
    if "amount" in first_cols:
        amount = _wide(data_map, "amount")
    else:
        amount = _wide(data_map, "volume") * close

    if close.shape[1] >= 10 and not close.empty:
        med_cov = float(close.notna().sum(axis=1).median())
        if med_cov >= 8:
            keep = close.notna().sum(axis=1) >= max(3, int(med_cov * 0.40))
            close = close.loc[keep]
            opens = opens.reindex(close.index)
            amount = amount.reindex(close.index)
            if high is not None:
                high = high.reindex(close.index)
    market_amount = None
    if "amount" in benchmark.columns:
        market_amount = benchmark["amount"]
    elif "volume" in benchmark.columns:
        market_amount = benchmark["volume"] * benchmark["close"]

    wind = detect_sector_wind(close, amount, market_amount, high=high)
    # equal-weight member open series, rebased so ratios are meaningful
    sector_open = (opens / opens.bfill().iloc[0]).mean(axis=1)
    bench_open = benchmark["open"].reindex(sector_open.index)
    result = validate_wind_predictiveness(
        wind["score"], sector_open, bench_open, horizon=horizon
    )
    anchor_pack = select_leader_and_core_army(close, amount, high=high)
    spillover = validate_leader_spillover(
        close,
        opens,
        amount,
        bench_open,
        high=high,
        wind_df=wind,
        horizon=horizon,
    )
    last = wind.iloc[-1]
    last_score = None if pd.isna(last["score"]) else round(float(last["score"]), 3)
    ew_ret_1d = close.pct_change(fill_method=None).mean(axis=1)

    timeline: list[dict] = []
    tail_w = wind.tail(20)
    for ts, w_row in tail_w.iterrows():
        d_str = str(pd.Timestamp(ts))[:10]
        sc_val = None if pd.isna(w_row["score"]) else round(float(w_row["score"]), 3)
        r1 = ew_ret_1d.get(ts)
        r1_val = None if (r1 is None or pd.isna(r1)) else round(float(r1), 4)
        timeline.append(
            {
                "date": d_str,
                "state": str(w_row["state"]),
                "score": sc_val,
                "ret_1d": r1_val,
            }
        )

    transitions: dict[str, dict] = {}
    for lag, key_name in ((5, "prev_5d"), (10, "prev_10d"), (20, "prev_20d")):
        if len(wind) > lag:
            prev_row = wind.iloc[-1 - lag]
            prev_ts = wind.index[-1 - lag]
            prev_sc = None if pd.isna(prev_row["score"]) else round(float(prev_row["score"]), 3)
            delta = (
                round(float(last_score) - float(prev_sc), 3)
                if (last_score is not None and prev_sc is not None)
                else None
            )
            transitions[key_name] = {
                "date": str(pd.Timestamp(prev_ts))[:10],
                "state": str(prev_row["state"]),
                "score": prev_sc,
                "score_delta": delta,
            }

    spatial_leader_obj = {
        "symbol": anchor_pack["leader_symbol"],
        "max_streak": anchor_pack["max_streak"],
        "effective_height": anchor_pack["effective_height"],
        "anchor_state": anchor_pack["anchor_state"],
    }
    as_of_bar = str(pd.Timestamp(close.index[-1]))[:10] if len(close.index) > 0 else ""

    return stamp_research_only({
        "status": "ok",
        "as_of": as_of_bar,
        "members": int(close.shape[1]),
        "state": str(last["state"]),
        "score": last_score,
        "anchor_state": anchor_pack["anchor_state"],
        "max_streak": anchor_pack["max_streak"],
        "effective_height": anchor_pack["effective_height"],
        "ladder_2plus": anchor_pack["ladder_2plus"],
        "leader_symbol": anchor_pack["leader_symbol"],
        "leader_feedback_ret": anchor_pack["leader_feedback_ret"],
        "leader_nuclear": anchor_pack["leader_nuclear"],
        "leaders": anchor_pack["leaders"],
        "core_army": anchor_pack["core_army"],
        "spatial_leader": spatial_leader_obj,
        "leader_hierarchy": {
            "spatial_leader": spatial_leader_obj,
            "core_army": anchor_pack["core_army"],
            "spillover": spillover,
        },
        "timeline": timeline,
        "transitions": transitions,
        "validation": result,
        "spillover_validation": spillover,
        "actionable": bool(
            result["passed"]
            and last["state"] in ("launch", "main")
            and not anchor_pack["leader_nuclear"]
        ),
    })


def _clip_data_map_as_of(
    data_map: dict[str, pd.DataFrame],
    cutoff: date,
) -> dict[str, pd.DataFrame]:
    ts_cut = pd.Timestamp(cutoff.isoformat()) + pd.Timedelta(hours=23, minutes=59, seconds=59)
    clipped: dict[str, pd.DataFrame] = {}
    for code, df in data_map.items():
        if df is None or df.empty:
            continue
        sub = df.loc[df.index <= ts_cut]
        if not sub.empty:
            clipped[code] = sub
    return clipped


def run_wind_scan(
    keys: list[str] | None = None,
    *,
    as_of: date | None = None,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    horizon: int = 5,
    runs_root: Path | None = None,
) -> dict[str, dict]:
    as_of_date = as_of or date.today()
    root = runs_root or RUNS_DIR
    start = (as_of_date - timedelta(days=lookback_days)).isoformat()
    end = as_of_date.isoformat()
    bench_cache: dict[tuple[str, str], pd.DataFrame | None] = {}
    out: dict[str, dict] = {}
    for recipe in CATALOG:
        if keys and recipe.key not in keys:
            continue
        try:
            run_dir = root / recipe.run_id
            universe = load_run_universe(run_dir)
            if not universe:
                out[recipe.key] = stamp_research_only({"status": "no_universe", "sector_name": recipe.name})
                continue
            source, interval = _run_source_interval(run_dir)
            data_map, _errs = _fast_lake_or_fetch_bars(universe, start=start, end=end, source=source, interval=interval)
            data_map = _clip_data_map_as_of(data_map, as_of_date)
            b_key = (source, interval)
            if b_key not in bench_cache:
                bench_map, _ = _fast_lake_or_fetch_bars([CSI300], start=start, end=end, source=source, interval=interval)
                b_raw = bench_map.get(CSI300)
                if b_raw is not None and not b_raw.empty:
                    b_raw = _clip_data_map_as_of({CSI300: b_raw}, as_of_date).get(CSI300)
                bench_cache[b_key] = b_raw
            bench = bench_cache[b_key]
            if not data_map or bench is None or bench.empty:
                out[recipe.key] = stamp_research_only({"status": "no_data", "sector_name": recipe.name})
                continue
            evaluated = evaluate_sector_wind(data_map, bench, horizon)
            evaluated["sector_name"] = recipe.name
            evaluated["panel"] = recipe.panel
            out[recipe.key] = evaluated
        except Exception as exc:  # noqa: BLE001 — one sector must not stop the scan
            logger.warning("wind scan %s failed: %s", recipe.key, exc)
            out[recipe.key] = stamp_research_only({"status": "error", "error": str(exc), "sector_name": recipe.name})
    return out


def run_wind_cards(
    keys: list[str] | None = None,
    *,
    as_of: date | None = None,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    horizon: int = 5,
    max_factors: int = 40,
    runs_root: Path | None = None,
) -> list[dict]:
    """Wind-gated factor cards for each requested sector (research-only)."""
    from src.factors.registry import Registry
    from src.sector_pick.factor_card import build_sector_cards
    from src.sector_pick.scan import _factor_panel

    as_of_date = as_of or date.today()
    root = runs_root or RUNS_DIR
    start = (as_of_date - timedelta(days=lookback_days)).isoformat()
    end = as_of_date.isoformat()
    registry = Registry()
    get_factor = getattr(registry, "get", None)
    pure_ids = [
        fid for fid in registry.list()
        if not callable(get_factor) or "REPAIR" not in str(get_factor(fid).meta.get("notes") or "")
    ]
    bench_cache: dict[tuple[str, str], pd.DataFrame | None] = {}
    out: list[dict] = []
    for recipe in CATALOG:
        if keys and recipe.key not in keys:
            continue
        try:
            run_dir = root / recipe.run_id
            universe = load_run_universe(run_dir)
            source, interval = _run_source_interval(run_dir)
            data_map, _ = _fast_lake_or_fetch_bars(universe, start=start, end=end, source=source, interval=interval)
            data_map = _clip_data_map_as_of(data_map, as_of_date)
            b_key = (source, interval)
            if b_key not in bench_cache:
                bench_map, _ = _fast_lake_or_fetch_bars([CSI300], start=start, end=end, source=source, interval=interval)
                b_raw = bench_map.get(CSI300)
                if b_raw is not None and not b_raw.empty:
                    b_raw = _clip_data_map_as_of({CSI300: b_raw}, as_of_date).get(CSI300)
                bench_cache[b_key] = b_raw
            bench = bench_cache[b_key]
            if not data_map or bench is None or bench.empty:
                out.append(stamp_research_only({
                    "sector": recipe.key,
                    "sector_name": recipe.name,
                    "panel": recipe.panel,
                    "status": "no_data",
                    "cards": [],
                }))
                continue
            panel = _factor_panel(data_map)
            ids = list(dict.fromkeys([*recipe.confirm_ids, *pure_ids]))[:max_factors]
            factors = {}
            for aid in ids:
                try:
                    f = registry.compute(aid, panel)
                except Exception:  # noqa: BLE001
                    continue
                if f is not None and not getattr(f, "empty", True):
                    factors[aid] = f
            row_card = build_sector_cards(recipe.key, data_map, bench, factors, horizon=horizon)
            row_card["sector_name"] = recipe.name
            row_card["panel"] = recipe.panel
            out.append(row_card)
        except Exception as exc:  # noqa: BLE001
            logger.warning("wind cards %s failed: %s", recipe.key, exc)
            out.append(stamp_research_only({
                "sector": recipe.key,
                "sector_name": recipe.name,
                "panel": recipe.panel,
                "status": "error",
                "error": str(exc),
                "cards": [],
            }))
    return out


def run_leader_core_scan(
    keys: list[str] | None = None,
    *,
    as_of: date | None = None,
    lookback_days: int = _DEFAULT_LOOKBACK_DAYS,
    horizon: int = 5,
    runs_root: Path | None = None,
) -> list[dict]:
    """Ranked 'watch spatial leader -> trade capacity core army' table (research-only)."""
    raw = run_wind_scan(
        keys,
        as_of=as_of,
        lookback_days=lookback_days,
        horizon=horizon,
        runs_root=runs_root,
    )
    name_by_key = {r.key: r.name for r in CATALOG}
    rows: list[dict] = []
    for sec_key, payload in raw.items():
        if payload.get("status") != "ok":
            rows.append(
                stamp_research_only(
                    {
                        "sector": sec_key,
                        "sector_name": name_by_key.get(sec_key, sec_key),
                        "status": payload.get("status"),
                        "error": payload.get("error"),
                        "leaders": [],
                        "core_army": [],
                    }
                )
            )
            continue
        sp = payload.get("spillover_validation") or {}
        rows.append(
            stamp_research_only(
                {
                    "sector": sec_key,
                    "sector_name": name_by_key.get(sec_key, sec_key),
                    "status": "ok",
                    "wind_state": payload.get("state"),
                    "wind_score": payload.get("score"),
                    "anchor_state": payload.get("anchor_state"),
                    "max_streak": payload.get("max_streak", 0),
                    "effective_height": payload.get("effective_height", 0),
                    "ladder_2plus": payload.get("ladder_2plus", 0),
                    "leader_symbol": payload.get("leader_symbol"),
                    "leader_feedback_ret": payload.get("leader_feedback_ret"),
                    "leader_nuclear": bool(payload.get("leader_nuclear", False)),
                    "spillover_validated": bool(sp.get("passed", False)),
                    "spillover_excess_vs_bench": sp.get("core_excess_vs_bench"),
                    "spillover_hit_rate": sp.get("hit_rate_vs_bench"),
                    "leaders": payload.get("leaders") or [],
                    "core_army": payload.get("core_army") or [],
                }
            )
        )

    rows.sort(
        key=lambda r: (
            0 if r.get("status") == "ok" else 1,
            0 if not r.get("leader_nuclear", False) else 1,
            0 if r.get("spillover_validated", False) else 1,
            -int(r.get("effective_height") or 0),
            -float(r.get("wind_score") if r.get("wind_score") is not None else -99.0),
            str(r.get("sector") or ""),
        )
    )
    return rows
