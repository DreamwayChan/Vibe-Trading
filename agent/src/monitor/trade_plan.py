"""Next-session actionable trade plan sheet (《次日交易计划卡》) for /monitor.

Translates abstract SignalEngine / ProcessMandate weights into concrete,
risk-defined personal orders:
  - Reconciles the user's real positions first (hard stop-loss check, T+1 lock,
    in-universe strategy exit vs out-of-universe independent stop management);
  - Enriches held positions outside the active strategy universe from the local
    data lake + sticky/live quotes so PnL and ATR stops never fake cost_price;
  - Sizes new focus entries by risk-per-trade (default 1.5% of total capital),
    capped by user's habitual -10% max stop distance and 2-3 max positions;
  - Emits exact share counts (STAR 200+ / Mainboard 100-lot), ideal buy zone,
    gap-up no-chase line, hard stop price, max RMB loss, and broker conditional
    order instructions.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

import numpy as np
import pandas as pd

from backtest.engines.china_a import ChinaAEngine, min_buy_lot
from src.monitor.conviction import ConvictionItem, ConvictionSummary
from src.monitor.models import MonitorConfig
from src.monitor.my_portfolio import MyPortfolio, load_my_portfolio

logger = logging.getLogger(__name__)

PlanAction = Literal[
    "buy_focus",
    "stop_exit",
    "signal_exit",
    "hold_keep",
    "hold_external",
    "slot_full_watch",
    "skip_small_delta",
    "climate_wait_watch",
]

PriceSource = Literal["live", "close", "cost_fallback"]


@dataclass
class PlannedOrder:
    """One concrete next-session action row on the personal Trade Plan Sheet."""

    symbol: str
    action: PlanAction
    title: str
    ref_close: float
    planned_shares: int = 0
    planned_amount: float = 0.0
    capital_weight: float = 0.0
    ideal_buy_low: float | None = None
    ideal_buy_high: float | None = None
    chase_stop_above: float | None = None
    stop_price: float | None = None
    stop_distance_pct: float | None = None
    target_price: float | None = None
    reward_risk_ratio: float | None = None
    max_loss_rmb: float | None = None
    max_loss_capital_pct: float | None = None
    held_shares: int = 0
    sellable_shares: int = 0
    today_sellable_shares: int = 0
    cost_price: float | None = None
    unrealized_pnl_pct: float | None = None
    prev_close: float | None = None
    price_source: PriceSource = "close"
    in_strategy_universe: bool = True
    matched_strategy_run_id: str | None = None
    stars: float | None = None
    board_name: str | None = None
    broker_tip: str = ""
    reason: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TradePlanSheet:
    """Complete next-session plan combining real portfolio + Top 2-3 focus picks."""

    as_of: str
    exec_session: str
    total_capital: float
    effective_cash: float
    max_positions: int
    held_count: int
    slots_available: int
    max_stop_loss_pct: float
    risk_per_trade_pct: float
    summary_note: str
    position_actions: list[PlannedOrder] = field(default_factory=list)
    entry_plans: list[PlannedOrder] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "exec_session": self.exec_session,
            "total_capital": self.total_capital,
            "effective_cash": self.effective_cash,
            "max_positions": self.max_positions,
            "held_count": self.held_count,
            "slots_available": self.slots_available,
            "max_stop_loss_pct": self.max_stop_loss_pct,
            "risk_per_trade_pct": self.risk_per_trade_pct,
            "summary_note": self.summary_note,
            "position_actions": [row.to_dict() for row in self.position_actions],
            "entry_plans": [row.to_dict() for row in self.entry_plans],
        }


def enrich_portfolio_market_data(
    portfolio: MyPortfolio,
    *,
    as_of: str,
    existing_data_map: Mapping[str, pd.DataFrame] | None = None,
    provisional_by_symbol: Mapping[str, bool] | None = None,
    fetch_live: bool = False,
) -> tuple[dict[str, pd.DataFrame], dict[str, PriceSource]]:
    """Ensure every held position has OHLCV + latest price even outside strategy universe.

    When ``fetch_live=False``, this function is strictly offline (reads local lake
    parquet + in-memory sticky quotes only) so ``GET/PUT /monitor`` stays fast.
    When ``fetch_live=True``, it batch-queries realtime quotes for held positions.
    """
    merged: dict[str, pd.DataFrame] = {}
    sources: dict[str, PriceSource] = {}
    prov_map = provisional_by_symbol or {}

    if existing_data_map:
        for raw_sym, frame in existing_data_map.items():
            sym = str(raw_sym or "").strip().upper()
            if sym and frame is not None and not getattr(frame, "empty", True):
                merged[sym] = frame
                sources[sym] = "live" if prov_map.get(sym) or prov_map.get(raw_sym) else "close"

    held_syms = [p.symbol.strip().upper() for p in portfolio.positions if p.symbol]
    if not held_syms:
        return merged, sources

    try:
        as_of_date = dt.date.fromisoformat(as_of[:10])
    except ValueError:
        as_of_date = dt.date.today()
    as_of_iso = as_of_date.isoformat()

    missing_lake = [s for s in held_syms if s not in merged]
    if missing_lake:
        try:
            from src.data.lake_fetch import fetch_lake_first

            start_iso = (as_of_date - dt.timedelta(days=150)).isoformat()
            lake_frames, _, _ = fetch_lake_first(
                missing_lake,
                start=start_iso,
                end=as_of_iso,
                source="auto",
                interval="1D",
                network=lambda *_a, **_kw: ({}, {}),
                label="portfolio_offline",
            )
            for sym, frame in (lake_frames or {}).items():
                norm = str(sym or "").strip().upper()
                if norm and frame is not None and not getattr(frame, "empty", True):
                    merged[norm] = frame
                    sources.setdefault(norm, "close")
        except Exception as exc:  # noqa: BLE001 — fail-soft when lake unavailable
            logger.debug("portfolio offline lake read skipped: %s", exc)

    try:
        from src.monitor.live_bar import (
            LiveQuote,
            ensure_same_day_bar,
            fetch_live_quotes,
            get_recent_quote,
        )

        quotes_by_sym: dict[str, LiveQuote | None] = {}
        if fetch_live:
            need_live = [s for s in held_syms if sources.get(s) != "live"]
            if need_live:
                quotes_by_sym = fetch_live_quotes(need_live)
        else:
            for s in held_syms:
                if sources.get(s) != "live":
                    q = get_recent_quote(s, as_of_iso=as_of_iso)
                    if q is not None:
                        quotes_by_sym[s] = q

        for sym, quote in quotes_by_sym.items():
            if quote is None or quote.last <= 0:
                continue
            existing = merged.get(sym)
            if existing is not None and not getattr(existing, "empty", True):
                patched, is_prov = ensure_same_day_bar(existing, quote, as_of_date)
                merged[sym] = patched
                if is_prov:
                    sources[sym] = "live"
            else:
                open_px = float(quote.open) if quote.open and quote.open > 0 else float(quote.last)
                high_px = max(
                    open_px,
                    float(quote.last),
                    float(quote.high) if quote.high and quote.high > 0 else float(quote.last),
                )
                low_px = min(
                    open_px,
                    float(quote.last),
                    float(quote.low) if quote.low and quote.low > 0 else float(quote.last),
                )
                vol = float(quote.volume) if quote.volume is not None and quote.volume >= 0 else 0.0
                merged[sym] = pd.DataFrame(
                    {
                        "open": [open_px],
                        "high": [high_px],
                        "low": [low_px],
                        "close": [float(quote.last)],
                        "volume": [vol],
                    },
                    index=pd.DatetimeIndex([pd.Timestamp(as_of_date)]),
                )
                sources[sym] = "live"
    except Exception as exc:  # noqa: BLE001 — never fail plan build on quote lookup
        logger.debug("portfolio quote overlay skipped: %s", exc)

    return merged, sources


def build_trade_plan(
    config: MonitorConfig,
    *,
    as_of: str,
    exec_session: str,
    conviction: ConvictionSummary,
    portfolio: MyPortfolio | None = None,
    data_map: Mapping[str, pd.DataFrame] | None = None,
    universe_symbols: set[str] | None = None,
    price_sources: Mapping[str, PriceSource] | None = None,
    runs_root: Path | None = None,
    fetch_live_for_positions: bool = False,
) -> TradePlanSheet:
    """Generate deterministic next-session trade plan from real portfolio & focus picks."""
    book = portfolio if portfolio is not None else load_my_portfolio()
    engine = ChinaAEngine({})

    enriched_map, inferred_sources = enrich_portfolio_market_data(
        book,
        as_of=as_of,
        existing_data_map=data_map,
        fetch_live=fetch_live_for_positions,
    )
    if price_sources:
        for k, v in price_sources.items():
            inferred_sources[str(k).strip().upper()] = v

    known_universe = _resolve_strategy_universe(
        config, explicit_universe=universe_symbols, runs_root=runs_root
    )
    curr_run_id = (config.strategy.run_id or "").strip() if config.strategy.type == "run_dir" else ""

    price_lookup, source_lookup = _latest_prices(config, enriched_map, inferred_sources)
    cash_left = book.effective_cash(price_lookup)

    conv_by_sym: dict[str, ConvictionItem] = {item.symbol: item for item in conviction.items}
    active_strategy_syms = {h.symbol.strip().upper() for h in config.holdings if h.symbol and h.weight > 1e-9}
    exited_syms = {s.strip().upper() for s in (config.ops.exited or []) if s}
    dec_by_sym = _decision_weights(config)

    position_actions: list[PlannedOrder] = []
    kept_slots = 0

    # 1. Evaluate user's existing real positions first (stop-loss & exit discipline).
    for pos in book.positions:
        sym = pos.symbol.strip().upper()
        frame = enriched_map.get(sym)
        prev_close_px = _frame_prev_close(frame)

        cross_state, matched_run, cross_price = _resolve_cross_board_state(
            sym,
            preferred_run_id=pos.strategy_run_id,
            current_run_id=curr_run_id,
        )

        raw_mark = price_lookup.get(sym)
        if raw_mark is not None and raw_mark > 0:
            mark = raw_mark
            px_src: PriceSource = source_lookup.get(sym, "close")
        elif cross_price is not None and cross_price > 0:
            mark = cross_price
            px_src = "close"
            price_lookup[sym] = mark
        else:
            mark = pos.cost_price
            px_src = "cost_fallback"

        pnl_pct = (mark - pos.cost_price) / pos.cost_price if pos.cost_price > 0 else 0.0

        # Distinguish TODAY's intraday sellability vs NEXT SESSION (exec_session) sellability!
        t1_locked_today = bool(pos.buy_date) and pos.buy_date >= as_of
        today_sellable = 0 if t1_locked_today else pos.shares
        t1_locked_exec = bool(pos.buy_date) and pos.buy_date >= exec_session
        exec_sellable = 0 if t1_locked_exec else pos.shares

        # Effective stop price: user explicit stop, else max(cost*(1 - max_stop_pct), trailing structure).
        default_cost_stop = round(pos.cost_price * (1.0 - book.max_stop_loss_pct), 2)
        atr_val, swing_low = _atr_and_support(frame, mark)
        trail_stop = round(max(default_cost_stop, min(swing_low, mark - 2.2 * atr_val)), 2)
        eff_stop = pos.stop_price if (pos.stop_price is not None and pos.stop_price > 0) else trail_stop
        stop_dist = (mark - eff_stop) / mark if mark > 0 else 0.0

        # Determine whether the currently selected strategy actually covers this symbol.
        if known_universe:
            in_universe = (
                sym in known_universe
                or sym in active_strategy_syms
                or sym in exited_syms
            )
        else:
            # Legacy / synthetic unit-test fallback when run directory has no universe file.
            in_universe = True

        conv = conv_by_sym.get(sym)
        warns: list[str] = list(conv.cautions if conv is not None else [])
        if px_src == "cost_fallback":
            warns.append("暂无该标的本地/实时行情，浮盈亏暂按成本价回退显示，请点击「刷新持仓行情」")
        if t1_locked_today:
            if not t1_locked_exec:
                warns.append(f"今日（{as_of}）新买仓位盘中 T+1 锁仓；目标交易日（{exec_session}）起解锁可卖")
            else:
                warns.append("今日新买仓位受 T+1 限制，最早下一交易日可卖")

        # Priority 1: Hard / Trailing Stop-Loss ALWAYS applies regardless of strategy pool!
        if mark <= eff_stop + 1e-6:
            position_actions.append(
                PlannedOrder(
                    symbol=sym,
                    action="stop_exit",
                    title="触发止损纪律 · 次日卖出",
                    ref_close=round(mark, 3),
                    planned_shares=exec_sellable,
                    planned_amount=round(exec_sellable * mark, 2),
                    stop_price=eff_stop,
                    stop_distance_pct=round(stop_dist, 4),
                    held_shares=pos.shares,
                    sellable_shares=exec_sellable,
                    today_sellable_shares=today_sellable,
                    cost_price=pos.cost_price,
                    unrealized_pnl_pct=round(pnl_pct, 4),
                    prev_close=prev_close_px,
                    price_source=px_src,
                    in_strategy_universe=in_universe,
                    matched_strategy_run_id=matched_run,
                    stars=conv.stars if conv else None,
                    board_name=conv.board_name if conv else None,
                    broker_tip=(
                        f"{exec_session} 集合竞价/早盘无条件卖出 {exec_sellable} 股（参考价 ¥{mark:.2f} 已跌破止损线 ¥{eff_stop:.2f}），绝不扛单。"
                        if exec_sellable > 0
                        else f"已跌破止损线 ¥{eff_stop:.2f}，因 T+1 锁仓无法卖出，下一可卖日早盘第一时间执行纪律离场。"
                    ),
                    reason=f"参考价 ¥{mark:.2f} 触及硬止损位 ¥{eff_stop:.2f}（浮盈亏 {pnl_pct * 100:+.1f}%）",
                    warnings=warns,
                )
            )
            if exec_sellable > 0:
                cash_left += exec_sellable * mark * 0.999
            else:
                kept_slots += 1
            continue

        # Priority 2: Position explicitly bound by user to ANOTHER strategy run.
        explicit_other_run = bool(pos.strategy_run_id) and pos.strategy_run_id != curr_run_id
        if explicit_other_run:
            if cross_state == "exited_bound":
                position_actions.append(
                    PlannedOrder(
                        symbol=sym,
                        action="signal_exit",
                        title="归属策略离场 · 次日卖出",
                        ref_close=round(mark, 3),
                        planned_shares=exec_sellable,
                        planned_amount=round(exec_sellable * mark, 2),
                        stop_price=eff_stop,
                        stop_distance_pct=round(stop_dist, 4),
                        held_shares=pos.shares,
                        sellable_shares=exec_sellable,
                        today_sellable_shares=today_sellable,
                        cost_price=pos.cost_price,
                        unrealized_pnl_pct=round(pnl_pct, 4),
                        prev_close=prev_close_px,
                        price_source=px_src,
                        in_strategy_universe=in_universe,
                        matched_strategy_run_id=pos.strategy_run_id,
                        stars=conv.stars if conv else None,
                        board_name=conv.board_name if conv else None,
                        broker_tip=(
                            f"归属策略已退出该标的；{exec_session} 早盘逢高/分批卖出 {exec_sellable} 股。"
                            if exec_sellable > 0
                            else "归属策略已发离场信号，当前 T+1 锁仓，解锁首日执行卖出。"
                        ),
                        reason=f"归属策略（{pos.strategy_run_id}）最新扫描不再持有该股（当前浮盈亏 {pnl_pct * 100:+.1f}%）",
                        warnings=warns,
                    )
                )
                if exec_sellable > 0:
                    cash_left += exec_sellable * mark * 0.999
                else:
                    kept_slots += 1
                continue

            kept_slots += 1
            bound_label = "归属策略在持 · 守止损续持" if cross_state == "held_bound" else "跨策略持仓 · 守止损续持"
            bound_note = (
                f"归属策略（{pos.strategy_run_id}）仍在持仓中"
                if cross_state == "held_bound"
                else f"绑定归属策略（{pos.strategy_run_id}，待扫描确认信号）"
            )
            position_actions.append(
                PlannedOrder(
                    symbol=sym,
                    action="hold_external",
                    title=bound_label,
                    ref_close=round(mark, 3),
                    planned_shares=0,
                    planned_amount=round(pos.shares * mark, 2),
                    capital_weight=round((pos.shares * mark) / book.total_capital, 4) if book.total_capital > 0 else 0.0,
                    stop_price=eff_stop,
                    stop_distance_pct=round(stop_dist, 4),
                    held_shares=pos.shares,
                    sellable_shares=exec_sellable,
                    today_sellable_shares=today_sellable,
                    cost_price=pos.cost_price,
                    unrealized_pnl_pct=round(pnl_pct, 4),
                    prev_close=prev_close_px,
                    price_source=px_src,
                    in_strategy_universe=in_universe,
                    matched_strategy_run_id=pos.strategy_run_id,
                    stars=conv.stars if conv else None,
                    board_name=conv.board_name if conv else None,
                    broker_tip=f"券商条件单保持「股价跌破 ¥{eff_stop:.2f} 自动止损卖出」，未破位按归属策略与纪律持有。",
                    reason=f"{bound_note}；浮盈亏 {pnl_pct * 100:+.1f}%，保护止损线 ¥{eff_stop:.2f}",
                    warnings=warns,
                )
            )
            continue

        # Priority 3: Out-of-universe position (NOT covered by currently selected strategy!).
        # Never mistake "not in current strategy's stock pool" for a strategy exit signal!
        if not in_universe:
            kept_slots += 1
            weak_note = _check_weak_ma_structure(frame, mark)
            if weak_note:
                warns.append(weak_note)
            if cross_state == "held_other" and matched_run:
                ext_title = "他池策略在持 · 守止损续持"
                ext_reason = (
                    f"不在当前策略池，但在已扫描策略（{matched_run}）中仍处持仓；"
                    f"浮盈亏 {pnl_pct * 100:+.1f}%，保护止损线 ¥{eff_stop:.2f}"
                )
            else:
                ext_title = "池外持仓偏弱 · 严守止损" if weak_note else "池外独立持仓 · 守止损续持"
                ext_reason = (
                    f"不在当前策略股票池（当前策略不覆盖该标的，非轮动离场信号）；"
                    f"浮盈亏 {pnl_pct * 100:+.1f}%，按保护止损线 ¥{eff_stop:.2f} 独立风控"
                )
            position_actions.append(
                PlannedOrder(
                    symbol=sym,
                    action="hold_external",
                    title=ext_title,
                    ref_close=round(mark, 3),
                    planned_shares=0,
                    planned_amount=round(pos.shares * mark, 2),
                    capital_weight=round((pos.shares * mark) / book.total_capital, 4) if book.total_capital > 0 else 0.0,
                    stop_price=eff_stop,
                    stop_distance_pct=round(stop_dist, 4),
                    held_shares=pos.shares,
                    sellable_shares=exec_sellable,
                    today_sellable_shares=today_sellable,
                    cost_price=pos.cost_price,
                    unrealized_pnl_pct=round(pnl_pct, 4),
                    prev_close=prev_close_px,
                    price_source=px_src,
                    in_strategy_universe=False,
                    matched_strategy_run_id=matched_run,
                    stars=conv.stars if conv else None,
                    board_name=conv.board_name if conv else None,
                    broker_tip=(
                        f"该股不在上方当前所选策略池内；券商预设「跌破 ¥{eff_stop:.2f} 自动止损条件单」，"
                        "如需验证其原策略信号请切换至对应板块策略扫描。"
                    ),
                    reason=ext_reason,
                    warnings=warns,
                )
            )
            continue

        # Priority 4: Symbol IS inside the current strategy's universe -> evaluate strategy signal!
        dec_act = dec_by_sym.get(sym, ("", 0.0))[0]
        scanned_flat = bool(config.last_scan_at) and sym not in active_strategy_syms and conv is None
        if (
            sym in exited_syms
            or dec_act == "exit"
            or scanned_flat
            or (active_strategy_syms and sym not in active_strategy_syms and conv is None)
        ):
            if t1_locked_today and exec_sellable > 0:
                tip = (
                    f"当前策略已退出该股；今日（{as_of}）受 T+1 锁仓不可动，"
                    f"{exec_session} 解锁后早盘逢高/分批卖出 {exec_sellable} 股。"
                )
            elif exec_sellable > 0:
                tip = f"{exec_session} 早盘逢高/分批卖出 {exec_sellable} 股，回收资金等待新共振机会。"
            else:
                tip = "策略已发离场信号，当前 T+1 锁仓，解锁首日执行卖出。"

            position_actions.append(
                PlannedOrder(
                    symbol=sym,
                    action="signal_exit",
                    title="策略轮动离场 · 次日卖出",
                    ref_close=round(mark, 3),
                    planned_shares=exec_sellable,
                    planned_amount=round(exec_sellable * mark, 2),
                    stop_price=eff_stop,
                    stop_distance_pct=round(stop_dist, 4),
                    held_shares=pos.shares,
                    sellable_shares=exec_sellable,
                    today_sellable_shares=today_sellable,
                    cost_price=pos.cost_price,
                    unrealized_pnl_pct=round(pnl_pct, 4),
                    prev_close=prev_close_px,
                    price_source=px_src,
                    in_strategy_universe=True,
                    matched_strategy_run_id=curr_run_id or None,
                    stars=conv.stars if conv else None,
                    board_name=conv.board_name if conv else None,
                    broker_tip=tip,
                    reason=f"当前策略池内信号未持有/已退出该标的（当前浮盈亏 {pnl_pct * 100:+.1f}%）",
                    warnings=warns,
                )
            )
            if exec_sellable > 0:
                cash_left += exec_sellable * mark * 0.999
            else:
                kept_slots += 1
            continue

        kept_slots += 1
        position_actions.append(
            PlannedOrder(
                symbol=sym,
                action="hold_keep",
                title="趋势健康 · 守止损续持",
                ref_close=round(mark, 3),
                planned_shares=0,
                planned_amount=round(pos.shares * mark, 2),
                capital_weight=round((pos.shares * mark) / book.total_capital, 4) if book.total_capital > 0 else 0.0,
                stop_price=eff_stop,
                stop_distance_pct=round(stop_dist, 4),
                held_shares=pos.shares,
                sellable_shares=exec_sellable,
                today_sellable_shares=today_sellable,
                cost_price=pos.cost_price,
                unrealized_pnl_pct=round(pnl_pct, 4),
                prev_close=prev_close_px,
                price_source=px_src,
                in_strategy_universe=True,
                matched_strategy_run_id=curr_run_id or None,
                stars=conv.stars if conv else None,
                board_name=conv.board_name if conv else None,
                broker_tip=f"券商条件单保持「股价跌破 ¥{eff_stop:.2f} 自动止损卖出」，未破位安心持有，少看盘。",
                reason=f"当前策略在持 {pos.shares} 股（浮盈亏 {pnl_pct * 100:+.1f}%），保护止损线 ¥{eff_stop:.2f}",
                warnings=warns,
            )
        )

    slots_left = max(0, book.max_positions - kept_slots)
    held_map = {p.symbol.strip().upper(): p for p in book.positions}

    # 2. Plan high-conviction new entries (strictly limited to slots_left & risk budget).
    entry_plans: list[PlannedOrder] = []
    remaining_cash = max(0.0, cash_left)
    slots_remaining = slots_left
    climate_block_new_open = bool(
        getattr(conviction, "climate_veto", None) or conviction.stance == "defensive"
    )

    for sym in conviction.focus_symbols:
        if sym in held_map:
            continue
        conv = conv_by_sym.get(sym)
        if conv is None or conv.vetoed:
            continue
        ref = price_lookup.get(sym)
        if ref is None or ref <= 0:
            continue

        frame = enriched_map.get(sym)
        entry_prev_close = _frame_prev_close(frame)
        entry_px_src = source_lookup.get(sym, "close")
        atr_val, swing_low = _atr_and_support(frame, ref)
        # Hard stop is bounded between [2.5%, max_stop_loss_pct (default 10%)] below ref_close.
        floor_10pct = ref * (1.0 - book.max_stop_loss_pct)
        ceiling_min_stop = ref * 0.975
        struct_stop = min(swing_low * 0.995, ref - 2.0 * atr_val)
        stop_px = round(float(np.clip(struct_stop, floor_10pct, ceiling_min_stop)), 2)
        risk_per_share = max(ref - stop_px, ref * 0.025)
        stop_pct = risk_per_share / ref

        ideal_low = round(max(stop_px * 1.01, ref * 0.985), 2)
        ideal_high = round(ref * 1.015, 2)
        chase_cap = round(min(ref * 1.038, ref + 0.85 * atr_val), 2)
        target_px = round(ref + 2.0 * risk_per_share, 2)
        rr_ratio = round((target_px - ref) / risk_per_share, 2)

        if climate_block_new_open:
            veto_tag = str(getattr(conviction, "climate_veto", None) or "defensive")
            veto_label_map = {
                "market_bear": "沪深300中长期偏空",
                "breadth_cold": "全市场退潮冰点",
                "huddle_collapse": "核心抱团瓦解补跌",
            }
            veto_desc = veto_label_map.get(veto_tag, "大盘气候防守门禁")
            entry_plans.append(
                PlannedOrder(
                    symbol=sym,
                    action="climate_wait_watch",
                    title="气候偏空暂缓新开 · 右侧观察锚",
                    ref_close=round(ref, 3),
                    planned_shares=0,
                    planned_amount=0.0,
                    capital_weight=0.0,
                    ideal_buy_low=ideal_low,
                    ideal_buy_high=ideal_high,
                    chase_stop_above=chase_cap,
                    stop_price=stop_px,
                    stop_distance_pct=round(stop_pct, 4),
                    target_price=target_px,
                    reward_risk_ratio=rr_ratio,
                    prev_close=entry_prev_close,
                    price_source=entry_px_src,
                    stars=conv.stars,
                    board_name=conv.board_name,
                    broker_tip=(
                        f"【{exec_session} 气候禁开纪律】{veto_desc}否决新开仓，实盘严禁挂新买单（0 股）；"
                        f"仅将其保留为右侧观察锚（观察支撑带 ¥{ideal_low:.2f}~¥{ideal_high:.2f}，结构防守位 ¥{stop_px:.2f}），待指数/赚钱效应转暖后再低吸。"
                    ),
                    reason="；".join(conv.evidence[:2]) or "策略虚拟在持观察标的",
                    warnings=list(conv.cautions),
                )
            )
            continue

        if slots_remaining <= 0:
            entry_plans.append(
                PlannedOrder(
                    symbol=sym,
                    action="slot_full_watch",
                    title=f"持仓已满 {book.max_positions} 只 · 仅作备选",
                    ref_close=round(ref, 3),
                    ideal_buy_low=ideal_low,
                    ideal_buy_high=ideal_high,
                    chase_stop_above=chase_cap,
                    stop_price=stop_px,
                    stop_distance_pct=round(stop_pct, 4),
                    target_price=target_px,
                    reward_risk_ratio=rr_ratio,
                    prev_close=entry_prev_close,
                    price_source=entry_px_src,
                    stars=conv.stars,
                    board_name=conv.board_name,
                    broker_tip=f"实盘已满 {book.max_positions} 只上限，除非旧仓止损/止盈腾出槽位，否则不加新票。",
                    reason="；".join(conv.evidence[:2]) or "五维共振达标",
                    warnings=list(conv.cautions),
                )
            )
            continue

        # Risk-based sizing: max loss <= total_capital * risk_per_trade_pct (e.g. 1.5%).
        risk_budget_rmb = book.total_capital * book.risk_per_trade_pct
        shares_by_risk = risk_budget_rmb / risk_per_share

        # Slot & ProcessMandate weight cap.
        slot_cap_weight = min(0.45, 1.0 / max(1, book.max_positions))
        dec_w = dec_by_sym.get(sym, ("", 0.0))[1]
        if dec_w > 1e-9:
            # Scale strategy weight reasonably for concentrated 2-3 stock personal book.
            slot_cap_weight = min(slot_cap_weight, max(dec_w, min(0.35, slot_cap_weight)))
        shares_by_cap = (book.total_capital * slot_cap_weight) / ref
        shares_by_cash = remaining_cash / (ref * 1.002)

        raw_shares = min(shares_by_risk, shares_by_cap, shares_by_cash)
        shares = int(engine.round_size(raw_shares, ref, symbol=sym))
        amount = round(shares * ref, 2)
        warns = list(conv.cautions)

        min_lot = min_buy_lot(sym)
        if shares < min_lot:
            need_rmb = min_lot * ref
            entry_plans.append(
                PlannedOrder(
                    symbol=sym,
                    action="skip_small_delta",
                    title="资金/整手受限 · 暂无法开仓",
                    ref_close=round(ref, 3),
                    ideal_buy_low=ideal_low,
                    ideal_buy_high=ideal_high,
                    chase_stop_above=chase_cap,
                    stop_price=stop_px,
                    stop_distance_pct=round(stop_pct, 4),
                    target_price=target_px,
                    reward_risk_ratio=rr_ratio,
                    prev_close=entry_prev_close,
                    price_source=entry_px_src,
                    stars=conv.stars,
                    board_name=conv.board_name,
                    broker_tip=f"最少需买 {min_lot} 股（约 ¥{need_rmb:,.0f}），当前可用现金或以损定仓额度不足。",
                    reason=f"可用现金 ¥{remaining_cash:,.0f} / 单笔风险预算 ¥{risk_budget_rmb:,.0f}",
                    warnings=warns,
                )
            )
            continue

        if amount < book.min_trade_amount:
            warns.append(f"预计成交额 ¥{amount:,.0f} 低于最小单笔阈值 ¥{book.min_trade_amount:,.0f}（注意 ¥5 低佣磨损）")
        elif amount < 20_000.0:
            warns.append("单笔金额不足 ¥20,000，券商最低 ¥5 佣金会略微抬高摩擦费率")

        max_loss = round(shares * risk_per_share, 2)
        max_loss_pct = round(max_loss / book.total_capital, 4) if book.total_capital > 0 else 0.0
        cap_w = round(amount / book.total_capital, 4) if book.total_capital > 0 else 0.0

        entry_plans.append(
            PlannedOrder(
                symbol=sym,
                action="buy_focus",
                title=f"共振焦点买入 · {shares} 股",
                ref_close=round(ref, 3),
                planned_shares=shares,
                planned_amount=amount,
                capital_weight=cap_w,
                ideal_buy_low=ideal_low,
                ideal_buy_high=ideal_high,
                chase_stop_above=chase_cap,
                stop_price=stop_px,
                stop_distance_pct=round(stop_pct, 4),
                target_price=target_px,
                reward_risk_ratio=rr_ratio,
                max_loss_rmb=max_loss,
                max_loss_capital_pct=max_loss_pct,
                prev_close=entry_prev_close,
                price_source=entry_px_src,
                stars=conv.stars,
                board_name=conv.board_name,
                broker_tip=(
                    f"【{exec_session} 盘前计划】理想挂单区间 ¥{ideal_low:.2f}~¥{ideal_high:.2f} 买入 {shares} 股；"
                    f"若集合竞价/早盘高开超过 ¥{chase_cap:.2f} 放弃不追；"
                    f"成交后预设止损条件单 ¥{stop_px:.2f}（最坏亏损 ¥{max_loss:,.0f}，仅占总本金 {max_loss_pct * 100:.2f}%）。"
                ),
                reason="；".join(conv.evidence[:3]) or "五维共振高胜率信号",
                warnings=warns,
            )
        )
        remaining_cash = max(0.0, remaining_cash - amount * 1.0015)
        slots_remaining -= 1

    buy_n = sum(1 for row in entry_plans if row.action == "buy_focus")
    watch_n = sum(1 for row in entry_plans if row.action == "climate_wait_watch")
    exit_n = sum(1 for row in position_actions if row.action in ("stop_exit", "signal_exit"))
    ext_n = sum(1 for row in position_actions if row.action == "hold_external")
    if exit_n and buy_n:
        note = f"次日（{exec_session}）计划：先处理 {exit_n} 只持仓卖出纪律，再关注 {buy_n} 只共振焦点低吸机会。"
    elif exit_n:
        note = f"次日（{exec_session}）计划：优先执行 {exit_n} 只持仓离场/止损纪律，暂无新开仓。"
    elif buy_n:
        note = f"次日（{exec_session}）计划：聚焦 {buy_n} 只高胜率共振标的，严格按限价带与止损额定仓执行。"
    elif kept_slots > 0:
        if ext_n == kept_slots:
            note = (
                f"次日（{exec_session}）计划：现有 {ext_n} 只实盘持仓均不在当前策略股票池内，"
                "按各自真实行情与止损线独立风控续持。"
            )
        elif ext_n > 0:
            note = (
                f"次日（{exec_session}）计划：现有 {kept_slots} 只持仓（含 {ext_n} 只池外组合持仓）"
                "未触及止损，守住保护位续持。"
            )
        else:
            note = f"次日（{exec_session}）计划：现有 {kept_slots} 只持仓守住止损线续持，无需频繁折腾调仓。"
    elif watch_n > 0:
        note = (
            f"次日（{exec_session}）计划：大盘气候偏空否决新开仓，守住现金观望"
            f"（仅保留 {watch_n} 只右侧观察锚，待指数企稳转暖再低吸）。"
        )
    else:
        note = f"次日（{exec_session}）计划：空仓等待，无高确定性买点就是最好的防守。"

    return TradePlanSheet(
        as_of=as_of,
        exec_session=exec_session,
        total_capital=round(book.total_capital, 2),
        effective_cash=round(book.effective_cash(price_lookup), 2),
        max_positions=book.max_positions,
        held_count=len(book.positions),
        slots_available=slots_left,
        max_stop_loss_pct=book.max_stop_loss_pct,
        risk_per_trade_pct=book.risk_per_trade_pct,
        summary_note=note,
        position_actions=position_actions,
        entry_plans=entry_plans,
    )


def _resolve_strategy_universe(
    config: MonitorConfig,
    *,
    explicit_universe: set[str] | None,
    runs_root: Path | None,
) -> set[str]:
    if explicit_universe is not None:
        return {str(s).strip().upper() for s in explicit_universe if str(s).strip()}
    if config.strategy.type == "shadow":
        return {str(s).strip().upper() for s in config.symbols if str(s).strip()}
    run_id = (config.strategy.run_id or "").strip()
    if not run_id:
        return set()
    try:
        from src.api.helpers import RUNS_DIR
        from src.monitor.universe import load_run_universe

        root = runs_root or RUNS_DIR
        run_dir = root / run_id
        if not run_dir.is_dir():
            return set()
        codes = load_run_universe(run_dir, fallback=config.symbols)
        return {c.strip().upper() for c in codes if c}
    except Exception:  # noqa: BLE001
        return set()


def _resolve_cross_board_state(
    symbol: str,
    *,
    preferred_run_id: str,
    current_run_id: str,
) -> tuple[str | None, str | None, float | None]:
    """Inspect stored strategy boards offline to see if another run holds ``symbol``."""
    try:
        from src.monitor.store import list_board_ids, load_board

        pref = preferred_run_id.strip()
        if pref and pref != current_run_id:
            b = load_board(f"run_{pref}")
            px = _price_from_board(b, symbol)
            if b.last_scan_at:
                held = any(
                    h.symbol.strip().upper() == symbol and h.weight > 1e-9
                    for h in b.holdings
                )
                return ("held_bound" if held else "exited_bound"), pref, px
            return None, pref, px

        best_price: float | None = None
        for bid in list_board_ids():
            if not bid.startswith("run_"):
                continue
            rid = bid[4:]
            if rid == current_run_id:
                continue
            b = load_board(bid)
            px = _price_from_board(b, symbol)
            if px is not None and best_price is None:
                best_price = px
            if b.last_scan_at and any(
                h.symbol.strip().upper() == symbol and h.weight > 1e-9
                for h in b.holdings
            ):
                return "held_other", rid, px or best_price
        return None, None, best_price
    except Exception:  # noqa: BLE001
        return None, None, None


def _price_from_board(board: MonitorConfig, symbol: str) -> float | None:
    for h in board.holdings:
        if h.symbol.strip().upper() == symbol and h.price and h.price > 0:
            return float(h.price)
    for s in board.suggestions:
        if s.symbol.strip().upper() == symbol and s.price and s.price > 0:
            return float(s.price)
    return None


def _latest_prices(
    config: MonitorConfig,
    data_map: Mapping[str, pd.DataFrame] | None,
    inferred_sources: Mapping[str, PriceSource] | None = None,
) -> tuple[dict[str, float], dict[str, PriceSource]]:
    out: dict[str, float] = {}
    src: dict[str, PriceSource] = {}
    src_in = inferred_sources or {}

    for row in config.holdings:
        if row.symbol and row.price and row.price > 0:
            sym = row.symbol.strip().upper()
            out[sym] = float(row.price)
            src[sym] = "live" if row.provisional else "close"
    for item in config.suggestions:
        if item.symbol and item.price and item.price > 0:
            sym = item.symbol.strip().upper()
            if sym not in out:
                out[sym] = float(item.price)
                src[sym] = "live" if item.provisional else "close"
    if data_map:
        for raw_sym, frame in data_map.items():
            if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
                continue
            s = pd.to_numeric(frame["close"], errors="coerce").dropna()
            if not s.empty and float(s.iloc[-1]) > 0:
                sym = str(raw_sym).strip().upper()
                out[sym] = float(s.iloc[-1])
                if sym in src_in:
                    src[sym] = src_in[sym]
                elif sym not in src:
                    src[sym] = "close"
    return out, src


def _frame_prev_close(frame: pd.DataFrame | None) -> float | None:
    if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
        return None
    s = pd.to_numeric(frame["close"], errors="coerce").dropna()
    if len(s) >= 2 and float(s.iloc[-2]) > 0:
        return round(float(s.iloc[-2]), 3)
    return None


def _check_weak_ma_structure(frame: pd.DataFrame | None, mark: float) -> str | None:
    if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
        return None
    closes = pd.to_numeric(frame["close"], errors="coerce").dropna().to_numpy(dtype=float)
    if len(closes) < 20:
        return None
    ma20 = float(np.mean(closes[-20:]))
    ma60 = float(np.mean(closes[-60:])) if len(closes) >= 60 else ma20
    if mark < ma20 * 0.995 and ma20 < ma60:
        return (
            f"日线处于 MA20(¥{ma20:.2f}) 与 MA60(¥{ma60:.2f}) 下方偏弱区间，"
            "非当前策略池持仓请严守止损，切勿逆势补仓"
        )
    return None


def _decision_weights(config: MonitorConfig) -> dict[str, tuple[str, float]]:
    if config.decision is None:
        return {}
    out: dict[str, tuple[str, float]] = {}
    for row in config.decision.per_symbol:
        out[row.symbol.strip().upper()] = (str(row.action), float(row.weight))
    return out


def _atr_and_support(
    frame: pd.DataFrame | None,
    ref_close: float,
) -> tuple[float, float]:
    """Return ``(atr14, recent_10d_low)`` with sensible fallbacks."""
    default_atr = ref_close * 0.035
    default_low = ref_close * 0.94
    if frame is None or getattr(frame, "empty", True):
        return default_atr, default_low
    for col in ("high", "low", "close"):
        if col not in frame.columns:
            return default_atr, default_low
    sub = frame.tail(25)
    highs = pd.to_numeric(sub["high"], errors="coerce").to_numpy(dtype=float)
    lows = pd.to_numeric(sub["low"], errors="coerce").to_numpy(dtype=float)
    closes = pd.to_numeric(sub["close"], errors="coerce").to_numpy(dtype=float)
    valid = np.isfinite(highs) & np.isfinite(lows) & np.isfinite(closes) & (lows > 0)
    if int(np.sum(valid)) < 5:
        return default_atr, default_low
    h = highs[valid]
    l = lows[valid]
    c = closes[valid]
    prev_c = np.concatenate([[c[0]], c[:-1]])
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    atr = float(np.mean(tr[-14:])) if len(tr) >= 14 else float(np.mean(tr))
    recent_low = float(np.min(l[-10:]))
    if not np.isfinite(atr) or atr <= 0:
        atr = default_atr
    if not np.isfinite(recent_low) or recent_low <= 0:
        recent_low = default_low
    return atr, recent_low
