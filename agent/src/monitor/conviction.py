"""Five-dimension conviction funnel (五维共振聚焦器) for personal A-share trading.

Personal traders with limited capital and attention cannot hold 6-10 rotated
names at once. Default focus is 2-3 highest-conviction setups where:
  1. Market climate (CSI 300 + whole-market breadth) is supportive;
  2. Sector wind (Market Pick rank / score) is in the leading tier;
  3. Stock setup is a healthy pullback / early breakout (not an overextended chase or knife);
  4. Strategy validation & paper-book soak show intact edge (no decay);
  5. A-share risk & event calendar are clean (no ST, 3-board mania, or imminent mine).

Everything here is 100% deterministic, rule-based, and auditable. No LLM sits in
this scoring path.
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

import numpy as np
import pandas as pd

from src.data.breadth import BreadthSnapshot
from src.monitor.models import HoldingRow, MonitorConfig, MonitorSuggestion

logger = logging.getLogger(__name__)

FocusTier = Literal["focus", "watch", "avoid"]

DEFAULT_MAX_FOCUS = 3
MIN_FOCUS_STARS = 3.2


@dataclass
class ConvictionItem:
    """Explainable 5-dimension conviction card for one candidate symbol."""

    symbol: str
    action: str
    stars: float
    tier: FocusTier
    is_focus: bool
    vetoed: bool = False
    veto_reasons: list[str] = field(default_factory=list)
    climate_score: float = 0.5
    sector_score: float = 0.5
    setup_score: float = 0.5
    track_score: float = 0.5
    safety_score: float = 1.0
    board_name: str | None = None
    board_rank: int | None = None
    bias_ma20: float | None = None
    micro_baseline: str | None = None
    evidence: list[str] = field(default_factory=list)
    cautions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> ConvictionItem | None:
        if not isinstance(raw, Mapping):
            return None
        symbol = str(raw.get("symbol") or "").strip().upper()
        if not symbol:
            return None
        tier = str(raw.get("tier") or "watch").strip().lower()
        if tier not in ("focus", "watch", "avoid"):
            tier = "watch"
        return cls(
            symbol=symbol,
            action=str(raw.get("action") or "hold"),
            stars=float(raw.get("stars") or 0.0),
            tier=tier,  # type: ignore[arg-type]
            is_focus=bool(raw.get("is_focus", False)),
            vetoed=bool(raw.get("vetoed", False)),
            veto_reasons=[str(x) for x in (raw.get("veto_reasons") or []) if str(x).strip()],
            climate_score=float(raw.get("climate_score") or 0.0),
            sector_score=float(raw.get("sector_score") or 0.0),
            setup_score=float(raw.get("setup_score") or 0.0),
            track_score=float(raw.get("track_score") or 0.0),
            safety_score=float(raw.get("safety_score") or 0.0),
            board_name=str(raw["board_name"]) if raw.get("board_name") else None,
            board_rank=int(raw["board_rank"]) if raw.get("board_rank") is not None else None,
            bias_ma20=float(raw["bias_ma20"]) if raw.get("bias_ma20") is not None else None,
            micro_baseline=str(raw["micro_baseline"]) if raw.get("micro_baseline") else None,
            evidence=[str(x) for x in (raw.get("evidence") or []) if str(x).strip()],
            cautions=[str(x) for x in (raw.get("cautions") or []) if str(x).strip()],
        )


@dataclass
class ConvictionSummary:
    """Board-level funnel result narrowing candidates down to 2-3 focus picks."""

    as_of: str
    max_focus: int
    focus_symbols: list[str] = field(default_factory=list)
    stance: str = "watch"
    headline: str = ""
    climate_veto: str | None = None
    breadth: dict[str, Any] | None = None
    pool_microstructure: dict[str, Any] | None = None
    items: list[ConvictionItem] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of": self.as_of,
            "max_focus": self.max_focus,
            "focus_symbols": list(self.focus_symbols),
            "stance": self.stance,
            "headline": self.headline,
            "climate_veto": self.climate_veto,
            "breadth": dict(self.breadth) if isinstance(self.breadth, Mapping) else None,
            "pool_microstructure": (
                dict(self.pool_microstructure)
                if isinstance(self.pool_microstructure, Mapping)
                else None
            ),
            "items": [item.to_dict() for item in self.items],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> ConvictionSummary | None:
        if not isinstance(raw, Mapping):
            return None
        as_of = str(raw.get("as_of") or "").strip()
        if not as_of:
            return None
        items: list[ConvictionItem] = []
        for entry in raw.get("items") or []:
            parsed = ConvictionItem.from_dict(entry if isinstance(entry, Mapping) else None)
            if parsed is not None:
                items.append(parsed)
        breadth = raw.get("breadth")
        pool_micro = raw.get("pool_microstructure")
        c_veto = raw.get("climate_veto")
        return cls(
            as_of=as_of,
            max_focus=int(raw.get("max_focus") or DEFAULT_MAX_FOCUS),
            focus_symbols=[str(s).upper() for s in (raw.get("focus_symbols") or []) if str(s).strip()],
            stance=str(raw.get("stance") or "watch"),
            headline=str(raw.get("headline") or ""),
            climate_veto=str(c_veto) if c_veto else None,
            breadth=dict(breadth) if isinstance(breadth, Mapping) else None,
            pool_microstructure=dict(pool_micro) if isinstance(pool_micro, Mapping) else None,
            items=items,
        )


def build_conviction_summary(
    config: MonitorConfig,
    *,
    as_of: str,
    data_map: Mapping[str, pd.DataFrame] | None = None,
    breadth: BreadthSnapshot | Mapping[str, Any] | None = None,
    sector_ranks: Mapping[str, tuple[str, int, int]] | None = None,
    paper_window: Mapping[str, Any] | None = None,
    event_flags_by_symbol: Mapping[str, Sequence[str]] | None = None,
    max_focus: int = DEFAULT_MAX_FOCUS,
) -> ConvictionSummary:
    """Score active holdings & buy suggestions, selecting up to ``max_focus`` picks."""
    max_focus = max(1, min(int(max_focus or DEFAULT_MAX_FOCUS), 5))
    breadth_snap = (
        breadth
        if isinstance(breadth, BreadthSnapshot)
        else BreadthSnapshot.from_dict(breadth)
    )
    if breadth_snap is None and data_map:
        from src.data.breadth import compute_breadth_from_map

        breadth_snap = compute_breadth_from_map(data_map, as_of=as_of)

    sector_map = (
        dict(sector_ranks)
        if sector_ranks is not None
        else _load_cached_sector_ranks(as_of)
    )
    window = dict(paper_window) if isinstance(paper_window, Mapping) else _load_paper_window(config)
    events = event_flags_by_symbol or {}

    climate_val, climate_veto, climate_note = _score_climate(config, breadth_snap)
    track_val, track_note, track_warn = _score_track_record(config, window)

    candidates = _collect_candidates(config)
    pool_syms = _resolve_pool_symbols(config, data_map=data_map, candidates=candidates)
    pool_micro, recent_dt_15d, hr_by_sym = build_pool_microstructure(
        pool_syms,
        as_of=as_of,
        data_map=data_map,
    )
    bench_frame = (data_map or {}).get("000300.SH")

    scored: list[ConvictionItem] = []
    for symbol, action, holding, suggestion in candidates:
        sec_val, board_name, board_rank, sec_note = _score_sector(symbol, sector_map)
        frame = (data_map or {}).get(symbol)
        setup_val, bias20, setup_note, setup_warn = _score_setup(frame, holding)
        sym_ev_flags = list(events.get(symbol) or [])
        sym_info_notes = [ev[5:].strip() for ev in sym_ev_flags if ev.startswith("info:") and ev[5:].strip()]
        safe_val, safe_vetoes, safe_warns = _score_safety(
            suggestion=suggestion,
            event_flags=sym_ev_flags,
        )
        micro_base = _build_item_micro_baseline(
            symbol,
            frame,
            as_of=as_of,
            benchmark_frame=bench_frame,
            dt_record=recent_dt_15d.get(symbol),
            hr_record=hr_by_sym.get(symbol),
        )

        veto_reasons = list(safe_vetoes)
        if climate_veto and action in ("buy", "enter", "add"):
            veto_reasons.append(climate_veto)

        evidence: list[str] = []
        cautions: list[str] = []
        if climate_note:
            (evidence if climate_val >= 0.6 else cautions).append(climate_note)
        if sec_note:
            (evidence if sec_val >= 0.65 else cautions).append(sec_note)
        if setup_note:
            evidence.append(setup_note)
        if setup_warn:
            cautions.append(setup_warn)
        if track_note:
            evidence.append(track_note)
        if track_warn:
            cautions.append(track_warn)
        evidence.extend(sym_info_notes)
        cautions.extend(safe_warns)

        raw_stars = climate_val + sec_val + setup_val + track_val + safe_val
        if veto_reasons:
            raw_stars = min(raw_stars, 2.2)
        stars = round(float(np.clip(raw_stars, 0.0, 5.0)), 2)

        scored.append(
            ConvictionItem(
                symbol=symbol,
                action=action,
                stars=stars,
                tier="avoid" if veto_reasons else "watch",
                is_focus=False,
                vetoed=bool(veto_reasons),
                veto_reasons=veto_reasons,
                climate_score=round(climate_val, 2),
                sector_score=round(sec_val, 2),
                setup_score=round(setup_val, 2),
                track_score=round(track_val, 2),
                safety_score=round(safe_val, 2),
                board_name=board_name,
                board_rank=board_rank,
                bias_ma20=round(bias20, 4) if bias20 is not None else None,
                micro_baseline=micro_base,
                evidence=evidence,
                cautions=cautions,
            )
        )

    # Sort highest stars first; prefer fresh enter/buy/hold over trim/exit.
    scored.sort(
        key=lambda item: (
            0 if not item.vetoed else 1,
            -item.stars,
            item.symbol,
        )
    )

    focus_symbols: list[str] = []
    for item in scored:
        if item.action in ("sell", "exit"):
            continue
        if (
            not item.vetoed
            and item.stars >= MIN_FOCUS_STARS
            and len(focus_symbols) < max_focus
        ):
            item.is_focus = True
            item.tier = "focus"
            focus_symbols.append(item.symbol)
        elif not item.vetoed and item.stars < 2.5:
            item.tier = "avoid"

    stance, headline = _build_headline(
        focus_symbols=focus_symbols,
        scored=scored,
        climate_veto=climate_veto,
        breadth=breadth_snap,
        max_focus=max_focus,
    )
    return ConvictionSummary(
        as_of=as_of,
        max_focus=max_focus,
        focus_symbols=focus_symbols,
        stance=stance,
        headline=headline,
        climate_veto=climate_veto,
        breadth=breadth_snap.to_dict() if breadth_snap is not None else None,
        pool_microstructure=pool_micro,
        items=scored,
    )


def _collect_candidates(
    config: MonitorConfig,
) -> list[tuple[str, str, HoldingRow | None, MonitorSuggestion | None]]:
    hold_map = {h.symbol.strip().upper(): h for h in config.holdings if h.symbol}
    sugg_map = {s.symbol.strip().upper(): s for s in config.suggestions if s.symbol}
    ordered: list[str] = []
    for sym in [*hold_map.keys(), *sugg_map.keys()]:
        if sym and sym not in ordered:
            ordered.append(sym)
    out: list[tuple[str, str, HoldingRow | None, MonitorSuggestion | None]] = []
    for sym in ordered:
        h = hold_map.get(sym)
        s = sugg_map.get(sym)
        if h is not None:
            action = h.action
        elif s is not None:
            action = s.action
        else:
            continue
        if h is None and s is not None and s.action == "hold" and s.position != "long":
            continue
        out.append((sym, action, h, s))
    return out


def _score_climate(
    config: MonitorConfig,
    breadth: BreadthSnapshot | None,
) -> tuple[float, str | None, str]:
    decision = config.decision
    regime = None
    horizons: dict[str, Any] = {}
    if decision is not None:
        raw = decision.overlays_raw if hasattr(decision, "overlays_raw") else {}
        if isinstance(raw, Mapping):
            regime = raw.get("market_regime")
            h = raw.get("horizons")
            if isinstance(h, Mapping):
                horizons = dict(h)

    long_reg = horizons.get("long")
    if breadth is not None and breadth.sufficient_sample:
        if breadth.huddle_state == "huddle_collapse":
            return 0.05, "huddle_collapse", "强势核心抱团瓦解补跌，气候层紧急否决新开仓"
        if breadth.cycle_phase == "ebbing":
            return 0.05, "breadth_cold", "全市场处于退潮通杀大面期，暂停追开新仓"
        if breadth.state == "cold":
            return 0.1, "breadth_cold", "全市场处于亏钱退潮冰点，暂停追开新仓"

    bear_huddle_ok = bool(breadth is not None and breadth.allows_bear_huddle_watch)
    if regime == "bear" and long_reg in (None, "bear") and not bear_huddle_ok:
        return 0.0, "market_bear", "沪深300 中长期偏空，大盘气候否决新开仓"

    score = 0.65
    notes: list[str] = []
    if regime == "bear":
        if bear_huddle_ok:
            score = 0.45
            notes.append("沪深300偏空但局部弱势抱团生效，仅限前排逆势核心半仓观察（瓦解即撤）")
        else:
            score = 0.35
            notes.append("沪深300 中期偏弱（年线尚在），仅宜轻仓防守")
    elif regime == "bull":
        score = 0.75
        notes.append("沪深300 趋势走多")
    else:
        score = 0.70
        notes.append("指数震荡期，适合结构性低吸")

    if breadth is not None and breadth.sufficient_sample:
        if breadth.cycle_phase == "climax":
            score = min(0.85, score + 0.10)
            notes.append("情绪高潮一致期，勿追高后排，谨防次日分歧兑现")
        elif breadth.cycle_phase == "divergence":
            score = max(0.35, score - 0.15)
            notes.append("情绪高位分歧期（炸板/兑现增加），去弱留强控制半仓")
        elif breadth.state == "warm":
            score = min(1.0, score + 0.25)
            notes.append(f"全市场赚钱效应偏暖（上涨 {breadth.adv_ratio * 100:.0f}%）")
        elif breadth.huddle_state == "huddle_active" and not bear_huddle_ok:
            score = max(0.45, score - 0.10)
            notes.append("存量弱势抱团结构，回避边缘杂毛轮动")
        elif breadth.stance_cap == "half_watch":
            score = max(0.35, score - 0.20)
            notes.append("全市场赚钱效应分化，控制半仓以内")

    return score, None, "；".join(notes)


def _score_sector(
    symbol: str,
    sector_map: Mapping[str, tuple[str, int, int]],
) -> tuple[float, str | None, int | None, str]:
    hit = sector_map.get(symbol)
    if hit is None:
        return 0.55, None, None, "未命中本地近期板块扫描快照（板块顺风按中性计）"
    name, rank, total = hit
    total = max(1, total)
    pct = rank / total
    if rank <= 3 or pct <= 0.10:
        return 1.0, name, rank, f"所属【{name}】位列全市场前排（#{rank}/{total}，主线强顺风）"
    if pct <= 0.25:
        return 0.80, name, rank, f"所属【{name}】处于强势梯队（#{rank}/{total}）"
    if pct <= 0.50:
        return 0.55, name, rank, f"所属【{name}】排名中游（#{rank}/{total}）"
    return 0.25, name, rank, f"所属【{name}】排名偏后（#{rank}/{total}，非当前风口）"


def _score_setup(
    frame: pd.DataFrame | None,
    holding: HoldingRow | None,
) -> tuple[float, float | None, str | None, str | None]:
    trend = holding.trend if holding is not None and isinstance(holding.trend, Mapping) else {}
    t_action = str(trend.get("action") or "")

    if frame is None or getattr(frame, "empty", True) or "close" not in frame.columns:
        if t_action in ("buy_dip", "hold"):
            return 0.75, None, "趋势结构健康（允许持有/低吸）", None
        if t_action in ("reduce", "sell_rally"):
            return 0.25, None, None, "趋势结构提示逢高减仓/刀口规避"
        return 0.60, None, "技术结构中性", None

    closes = pd.to_numeric(frame["close"], errors="coerce").dropna().to_numpy(dtype=float)
    if len(closes) < 20:
        return 0.60, None, "上市或窗口不足20日，形态中性", None

    last = float(closes[-1])
    ma10 = float(np.mean(closes[-10:]))
    ma20 = float(np.mean(closes[-20:]))
    ma60 = float(np.mean(closes[-60:])) if len(closes) >= 60 else ma20
    bias20 = (last - ma20) / ma20 if ma20 > 0 else 0.0

    if t_action == "reduce" or (last < ma20 and ma20 < ma60):
        return 0.15, bias20, None, f"均线空头或走弱（偏离MA20 {bias20 * 100:+.1f}%），不接下降飞刀"
    if bias20 > 0.15:
        return 0.25, bias20, None, f"短期距MA20乖离过大（{bias20 * 100:+.1f}%），追高盈亏比差"
    if -0.02 <= bias20 <= 0.08 and last >= ma60 * 0.98:
        if last >= ma10:
            return 1.0, bias20, f"多头趋势温和启动/贴近均线（偏离MA20 {bias20 * 100:+.1f}%），买点舒服", None
        return 0.90, bias20, f"中期向上、回踩MA20支撑带（偏离MA20 {bias20 * 100:+.1f}%），低吸赔率佳", None
    if 0.08 < bias20 <= 0.15:
        return 0.65, bias20, f"趋势偏强但有一定涨幅（偏离MA20 {bias20 * 100:+.1f}%），宜分批不追高", None
    return 0.50, bias20, f"震荡整理区间（偏离MA20 {bias20 * 100:+.1f}%）", None


def _score_track_record(
    config: MonitorConfig,
    window: Mapping[str, Any] | None,
) -> tuple[float, str | None, str | None]:
    gate = config.validation_gate or {}
    gate_passed = bool(gate.get("passed"))
    if not gate_passed:
        return 0.30, None, "绑定回测尚未通过验证门（仅供研究观察）"

    if isinstance(window, Mapping) and window:
        decay = window.get("decay") if isinstance(window.get("decay"), Mapping) else {}
        if bool(decay.get("decayed")) or bool(window.get("downgraded")):
            return 0.20, None, "纸面账本近期出现边缘衰减或超阈偏离，警惕策略失效"
        sessions = int(window.get("session_count") or 0)
        if sessions >= 10:
            return 1.0, f"计成本验证门已过 + 纸面浸泡 {sessions} 日表现稳健", None

    if config.tradable:
        return 0.85, "已通过五栏假设与计成本统计验证门", None
    return 0.65, "计成本验证门已通过（待补齐可交易日志）", None


def _score_safety(
    *,
    suggestion: MonitorSuggestion | None,
    event_flags: list[str],
) -> tuple[float, list[str], list[str]]:
    flags = set((suggestion.risk_flags if suggestion is not None else []) or [])
    vetoes: list[str] = []
    warns: list[str] = []

    if "st" in flags:
        vetoes.append("ashare_st")
        warns.append("ST/*ST 风险警示股，硬性排除")
    if "one_word" in flags or "limit_up" in flags:
        vetoes.append("ashare_limit_up")
        warns.append("当日涨停/一字板，不追涨停板")
    if "extreme_board" in flags:
        vetoes.append("ashare_extreme_board")
        warns.append("三连板以上情绪极值，严防高位接力核按钮")
    elif "consecutive_board" in flags:
        warns.append("已连续两日涨停，短线波动加剧")

    for ev in event_flags:
        if ev.startswith("info:"):
            continue
        if ev.startswith("veto:"):
            label = ev.split(":", 1)[1]
            vetoes.append(label)
            warns.append(f"事件排雷拦截：{label}")
        else:
            warns.append(ev)

    if vetoes:
        return 0.0, vetoes, warns
    if warns:
        return 0.60, [], warns
    return 1.0, [], []


def _build_headline(
    *,
    focus_symbols: list[str],
    scored: list[ConvictionItem],
    climate_veto: str | None,
    breadth: BreadthSnapshot | None,
    max_focus: int,
) -> tuple[str, str]:
    if climate_veto == "market_bear":
        return "defensive", "大盘中长期偏空：今日不新开仓，守住现金等右侧信号。"
    if climate_veto == "breadth_cold":
        return "defensive", "全市场亏钱效应明显（退潮冰点）：今日管住手不新买，避免逆势挨刀。"
    if climate_veto == "huddle_collapse":
        return "defensive", "强势核心抱团瓦解补跌：今日紧急暂停新开仓，守住现金避险。"
    if not scored:
        return "empty", "当前策略池无持仓与新信号，保持空仓观望。"
    if not focus_symbols:
        return (
            "wait",
            "虽有候选信号，但五维共振均未达 3.2 星高胜率线——宁可错过，不做勉强交易。",
        )
    joined = "、".join(focus_symbols)
    if breadth is not None and breadth.sufficient_sample and breadth.stance_cap == "half_watch":
        return (
            "selective",
            f"市场分化期精选聚焦：仅关注前 {len(focus_symbols)} 只共振标的（{joined}），总仓控制在半仓内。",
        )
    return (
        "actionable",
        f"五维共振通过：精力聚焦 Top {len(focus_symbols)}（上限 {max_focus} 只）—— {joined}。",
    )


def _load_cached_sector_ranks(as_of: str) -> dict[str, tuple[str, int, int]]:
    """Best-effort offline lookup of symbol -> (best_board_name, rank, total_ranked_boards)."""
    try:
        from src.market_pick.boards import PRICE_TAG_BOARD_NAMES
        from src.market_pick.store import list_snapshot_dates, load_day_snapshot, market_pick_dir

        dates = [d for d in list_snapshot_dates() if d <= as_of]
        if not dates:
            return {}
        snap = load_day_snapshot(dates[-1])
        if snap is None or not snap.boards:
            return {}
        ranked = [
            b
            for b in snap.boards
            if b.rank is not None and b.name not in PRICE_TAG_BOARD_NAMES
        ]
        if not ranked:
            return {}
        total = len(ranked)
        ranked.sort(key=lambda b: int(b.rank or 9999))

        members_root = market_pick_dir() / "members"
        if not members_root.is_dir():
            return {}

        import json
        import re

        date_dir_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
        cutoff = snap.as_of or as_of
        day_dirs = sorted(
            (
                child
                for child in members_root.iterdir()
                if child.is_dir()
                and date_dir_re.match(child.name)
                and child.name <= cutoff
            ),
            key=lambda p: p.name,
            reverse=True,
        )

        def _read_board_members(bk: str) -> list[str] | None:
            bk_upper = bk.strip().upper()
            # Primary layout written by market_pick/boards.py: members/<YYYY-MM-DD>/<BK>.json
            for day_dir in day_dirs:
                candidate = day_dir / f"{bk_upper}.json"
                if candidate.is_file():
                    try:
                        payload = json.loads(candidate.read_text(encoding="utf-8"))
                        syms = payload.get("symbols") if isinstance(payload, dict) else payload
                        if isinstance(syms, list) and syms:
                            return syms
                    except Exception:  # noqa: BLE001
                        continue
            # Legacy flat layout fallback: members/<BK>_*.json
            legacy = sorted(members_root.glob(f"{bk_upper}_*.json"))
            if legacy:
                try:
                    payload = json.loads(legacy[-1].read_text(encoding="utf-8"))
                    syms = payload.get("symbols") if isinstance(payload, dict) else payload
                    if isinstance(syms, list) and syms:
                        return syms
                except Exception:  # noqa: BLE001
                    return None
            return None

        out: dict[str, tuple[str, int, int]] = {}
        for board in ranked:
            syms = _read_board_members(board.bk)
            if not syms:
                continue
            for raw_sym in syms:
                sym = str(raw_sym or "").strip().upper()
                if sym and sym not in out:
                    out[sym] = (board.name, int(board.rank or total), total)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("conviction cached sector rank lookup skipped: %s", exc)
        return {}


def _load_paper_window(config: MonitorConfig) -> dict[str, Any] | None:
    run_id = str(getattr(config.strategy, "run_id", "") or "").strip()
    if not run_id:
        return None
    try:
        from src.paper_book.store import load_window, paper_book_root

        root = paper_book_root()
        if not (root / run_id / "reports" / "window.json").is_file():
            return None
        return load_window(root, run_id)
    except Exception:  # noqa: BLE001
        return None


def _resolve_pool_symbols(
    config: MonitorConfig,
    *,
    data_map: Mapping[str, pd.DataFrame] | None,
    candidates: Sequence[tuple[str, str, HoldingRow | None, MonitorSuggestion | None]],
) -> list[str]:
    """Collect the full bound strategy universe for pool-wide wind & ambush scanning."""
    seen: set[str] = set()
    ordered: list[str] = []

    def _add(raw_sym: Any) -> None:
        sym = str(raw_sym or "").strip().upper()
        if sym and sym != "000300.SH" and sym not in seen:
            seen.add(sym)
            ordered.append(sym)

    for sym_key in (data_map or {}).keys():
        _add(sym_key)
    for sym, *_ in candidates:
        _add(sym)
    for sym in getattr(config, "symbols", []) or []:
        _add(sym)

    if len(ordered) < 10:
        run_id = str(getattr(config.strategy, "run_id", "") or "").strip()
        if run_id:
            try:
                from src.api.helpers import RUNS_DIR
                from src.monitor.scan import load_run_universe

                run_dir = RUNS_DIR / run_id
                if run_dir.is_dir():
                    for sym in load_run_universe(run_dir) or []:
                        _add(sym)
            except Exception:  # noqa: BLE001
                pass
    return ordered


def _build_item_micro_baseline(
    symbol: str,
    frame: pd.DataFrame | None,
    *,
    as_of: str,
    benchmark_frame: pd.DataFrame | None = None,
    dt_record: Mapping[str, Any] | None = None,
    hr_record: Mapping[str, Any] | None = None,
) -> str | None:
    """Return a concise 1-line microstructure health baseline even when no alert flag fires."""
    parts: list[str] = []

    if dt_record:
        from src.data.dragon_tiger import SEAT_STRUCTURE_LABELS

        dt_date = str(dt_record.get("date") or "")[:10]
        struct = str(dt_record.get("seat_structure") or "")
        label = SEAT_STRUCTURE_LABELS.get(struct, struct or "上榜")
        parts.append(f"近榜 {dt_date[5:] if len(dt_date) >= 10 else dt_date} {label}")
    else:
        parts.append("近15日无龙虎榜")

    if frame is not None and not getattr(frame, "empty", True):
        try:
            from src.data.regulatory import compute_symbol_regulatory_snapshot

            reg_snap = compute_symbol_regulatory_snapshot(
                symbol,
                frame,
                as_of=as_of,
                benchmark_frame=benchmark_frame,
            )
            if reg_snap is not None and reg_snap.room_to_abn_next is not None:
                tag = (
                    "安全"
                    if reg_snap.reg_status == "none" and not reg_snap.near_abn_dodge_zone
                    else "临界"
                )
                parts.append(f"距异动线 {reg_snap.room_to_abn_next * 100:+.1f}%({tag})")
        except Exception:  # noqa: BLE001
            pass

        rk_val: int | None = None
        if hr_record and hr_record.get("rank") is not None:
            try:
                rk_val = int(hr_record["rank"])
            except (TypeError, ValueError):
                rk_val = None

        try:
            from src.data.retail_attention import compute_symbol_retail_attention

            att_snap = compute_symbol_retail_attention(
                symbol,
                frame,
                as_of=as_of,
                hot_rank=rk_val,
                dt_record=dt_record,
            )
            if att_snap is not None:
                vr = att_snap.abn_vol_ratio
                vr_tag = "缩量安静" if vr <= 0.85 else ("温和换手" if vr <= 1.8 else "放量活跃")
                if rk_val is not None:
                    parts.append(f"人气榜#{rk_val} · 量比{vr:.2f}x({vr_tag})")
                else:
                    parts.append(f"未进人气Top100 · 量比{vr:.2f}x({vr_tag})")
        except Exception:  # noqa: BLE001
            pass

    return " · ".join(parts) if parts else None


def build_pool_microstructure(
    pool_symbols: Sequence[str],
    *,
    as_of: str,
    data_map: Mapping[str, pd.DataFrame] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Scan the entire bound strategy universe offline for Wind Vanguards & 25d Second-Wave Ambushes.

    Returns ``(pool_microstructure_dict, recent_15d_dt_by_sym, latest_hr_by_sym)``.
    Zero network calls: reads only local lake ``dragon_tiger`` + ``hot_rank`` and ``data_map``.
    """
    syms = [str(s).strip().upper() for s in pool_symbols if str(s or "").strip()]
    if not syms:
        return None, {}, {}

    as_of_iso = str(as_of)[:10]
    try:
        end_date = dt.date.fromisoformat(as_of_iso)
    except ValueError:
        return None, {}, {}

    start_25t_iso = (end_date - dt.timedelta(days=38)).isoformat()
    start_15t_iso = (end_date - dt.timedelta(days=23)).isoformat()
    start_10t_iso = (end_date - dt.timedelta(days=15)).isoformat()

    try:
        from src.data.dragon_tiger import SEAT_STRUCTURE_LABELS, load_dragon_tiger_from_lake

        dt_df = load_dragon_tiger_from_lake(symbols=syms, start=start_25t_iso, end=as_of_iso)
    except Exception as exc:  # noqa: BLE001
        logger.debug("pool_microstructure dragon_tiger load skipped: %s", exc)
        SEAT_STRUCTURE_LABELS = {}
        dt_df = pd.DataFrame()

    try:
        from src.data.hot_rank import latest_symbol_hot_ranks

        hr_by_sym = latest_symbol_hot_ranks(syms, as_of=as_of_iso, lookback_days=2)
    except Exception as exc:  # noqa: BLE001
        logger.debug("pool_microstructure hot_rank load skipped: %s", exc)
        hr_by_sym = {}

    recent_15d_dt: dict[str, dict[str, Any]] = {}
    records_by_sym: dict[str, list[dict[str, Any]]] = {}
    if dt_df is not None and not dt_df.empty:
        for rec in dt_df.sort_values("date", kind="stable").to_dict(orient="records"):
            sym = str(rec.get("symbol") or "").strip().upper()
            rec_date = str(rec.get("date") or "")[:10]
            if not sym or not rec_date:
                continue
            records_by_sym.setdefault(sym, []).append(rec)
            if rec_date >= start_15t_iso:
                recent_15d_dt[sym] = rec

    # 1. Pool Wind Vanguards (trailing ~10 trading days: ignition vs retreat)
    vanguards: list[dict[str, Any]] = []
    ignition_count = 0
    retreat_count = 0
    for sym, rows in records_by_sym.items():
        rows_10t = [r for r in rows if str(r.get("date") or "")[:10] >= start_10t_iso]
        if not rows_10t:
            continue
        latest = rows_10t[-1]
        struct = str(latest.get("seat_structure") or "").strip()
        if struct in ("inst_accumulation", "hotmoney_relay"):
            role = "ignition"
            ignition_count += 1
        elif struct in ("retail_takeover", "net_distribution"):
            role = "retreat"
            retreat_count += 1
        else:
            continue

        hr = hr_by_sym.get(sym)
        name = str(latest.get("name") or (hr.get("name") if hr else "") or "").strip()
        rk = int(hr["rank"]) if hr and hr.get("rank") is not None else None
        b_net = float(latest.get("billboard_net") or 0.0)
        inst_net = float(latest.get("inst_net") or 0.0)
        lhasa_ratio = float(latest.get("lhasa_buy_ratio") or 0.0)
        pct_chg = (
            round(float(latest["pct_chg"]), 2)
            if latest.get("pct_chg") is not None and pd.notna(latest.get("pct_chg"))
            else None
        )
        vanguards.append(
            {
                "symbol": sym,
                "name": name,
                "date": str(latest.get("date") or "")[:10],
                "role": role,
                "seat_structure": struct,
                "seat_label": SEAT_STRUCTURE_LABELS.get(struct, struct),
                "billboard_net": round(b_net, 2),
                "inst_net": round(inst_net, 2),
                "lhasa_buy_ratio": round(lhasa_ratio, 4),
                "pct_chg": pct_chg,
                "hot_rank": rk,
            }
        )

    vanguards.sort(
        key=lambda x: (
            x["date"],
            abs(float(x.get("billboard_net") or 0.0)),
        ),
        reverse=True,
    )

    if ignition_count == 0 and retreat_count == 0:
        pool_mood = "quiet"
    elif retreat_count >= 2 and retreat_count > ignition_count:
        pool_mood = "retreating"
    elif ignition_count > retreat_count:
        pool_mood = "igniting"
    else:
        pool_mood = "balanced"

    # 2. 25-Trading-Day Institutional / Smart-Money "回头望月" Second-Wave Ambush Queue
    ambush_queue: list[dict[str, Any]] = []
    stage_order = {"ready_ambush": 0, "cooling": 1, "extended": 2}
    cutoff_ts = pd.Timestamp(as_of_iso).normalize()

    for sym, rows in records_by_sym.items():
        anchor: dict[str, Any] | None = None
        anchor_idx = -1
        for idx_r, r in enumerate(rows):
            struct = str(r.get("seat_structure") or "").strip()
            inst_net = float(r.get("inst_net") or 0.0)
            b_net = float(r.get("billboard_net") or 0.0)
            lhasa_r = float(r.get("lhasa_buy_ratio") or 0.0)
            if (struct == "inst_accumulation" and inst_net >= 1.5e7) or (
                struct == "hotmoney_relay" and b_net >= 5.0e7 and lhasa_r < 0.12
            ):
                anchor = r
                anchor_idx = idx_r

        if anchor is None:
            continue

        # Invalidate if a subsequent board row distributed chips or handed over to Lhasa retail
        invalidated = False
        for later in rows[anchor_idx + 1 :]:
            l_struct = str(later.get("seat_structure") or "").strip()
            l_inst = float(later.get("inst_net") or 0.0)
            if l_struct in ("retail_takeover", "net_distribution") or l_inst <= -1.5e7:
                invalidated = True
                break
        if invalidated:
            continue

        anchor_date = str(anchor.get("date") or "")[:10]
        anchor_ts = pd.Timestamp(anchor_date).normalize()
        cal_days = max(0, (end_date - dt.date.fromisoformat(anchor_date)).days)
        trading_days_since = max(0, int(round(cal_days * 5 / 7)))
        vol_ratio: float | None = None
        bias_ma20: float | None = None
        ret_since_anchor: float | None = None

        frame = (data_map or {}).get(sym)
        if frame is not None and not getattr(frame, "empty", True) and "close" in frame.columns:
            f_idx = pd.to_datetime(frame.index, errors="coerce").normalize()
            sub = frame.loc[f_idx.notna() & (f_idx <= cutoff_ts)].copy()
            if len(sub) >= 10:
                sub.index = pd.to_datetime(sub.index).normalize()
                sub = sub[~sub.index.duplicated(keep="last")].sort_index()
                trading_days_since = int((sub.index > anchor_ts).sum())
                closes = pd.to_numeric(sub["close"], errors="coerce").dropna().to_numpy(dtype=float)
                if len(closes) >= 10 and closes[-1] > 0:
                    last_c = float(closes[-1])
                    ma20 = float(np.mean(closes[-min(20, len(closes)) :]))
                    if ma20 > 0:
                        bias_ma20 = round(last_c / ma20 - 1.0, 4)
                    anc_bar = sub.loc[sub.index <= anchor_ts]
                    anc_px = (
                        float(pd.to_numeric(anc_bar["close"], errors="coerce").iloc[-1])
                        if not anc_bar.empty
                        else float(anchor.get("close") or 0.0)
                    )
                    if anc_px > 0:
                        ret_since_anchor = round(last_c / anc_px - 1.0, 4)
                if "volume" in sub.columns:
                    vols = pd.to_numeric(sub["volume"], errors="coerce").fillna(0.0).to_numpy(dtype=float)
                    pos_v = vols[-min(20, len(vols)) :]
                    v_mean = float(np.mean(pos_v[pos_v > 0])) if np.any(pos_v > 0) else 0.0
                    if v_mean > 0:
                        vol_ratio = round(float(vols[-1] / v_mean), 2)

        if (bias_ma20 is not None and bias_ma20 < -0.05) or (
            ret_since_anchor is not None and ret_since_anchor < -0.14
        ):
            continue  # Broken structure — remove from active ambush queue

        if (
            trading_days_since >= 3
            and (vol_ratio is not None and vol_ratio <= 0.85)
            and (bias_ma20 is not None and -0.04 <= bias_ma20 <= 0.08)
        ):
            stage = "ready_ambush"
            stage_label = "回踩就位 · 二波击球区"
        elif trading_days_since >= 2 and (bias_ma20 is None or bias_ma20 <= 0.10):
            stage = "cooling"
            stage_label = "缩量休整观察"
        else:
            stage = "extended"
            stage_label = "脉冲高位未回调"

        hr = hr_by_sym.get(sym)
        name = str(anchor.get("name") or (hr.get("name") if hr else "") or "").strip()
        a_struct = str(anchor.get("seat_structure") or "")
        ambush_queue.append(
            {
                "symbol": sym,
                "name": name,
                "anchor_date": anchor_date,
                "seat_structure": a_struct,
                "seat_label": SEAT_STRUCTURE_LABELS.get(a_struct, a_struct),
                "inst_net": round(float(anchor.get("inst_net") or 0.0), 2),
                "billboard_net": round(float(anchor.get("billboard_net") or 0.0), 2),
                "days_since": trading_days_since,
                "vol_ratio": vol_ratio,
                "bias_ma20": bias_ma20,
                "ret_since_anchor": ret_since_anchor,
                "stage": stage,
                "stage_label": stage_label,
            }
        )

    ambush_queue.sort(
        key=lambda x: (
            stage_order.get(str(x["stage"]), 9),
            -max(float(x.get("inst_net") or 0.0), float(x.get("billboard_net") or 0.0)),
        )
    )

    hot_hits = sorted(
        [
            {
                "symbol": sym,
                "name": str(rec.get("name") or "").strip(),
                "rank": int(rec["rank"]),
                "pct_chg": (
                    round(float(rec["pct_chg"]), 2)
                    if rec.get("pct_chg") is not None and pd.notna(rec.get("pct_chg"))
                    else None
                ),
            }
            for sym, rec in hr_by_sym.items()
            if rec.get("rank") is not None
        ],
        key=lambda x: int(x["rank"]),
    )

    ready_n = sum(1 for item in ambush_queue if item["stage"] == "ready_ambush")
    mood_text = {
        "igniting": "主力点火偏强",
        "retreating": "高位风向标退潮预警",
        "balanced": "池内多空分歧轮动",
        "quiet": "池内筹码平静无异动",
    }[pool_mood]
    summary = (
        f"全池 {len(syms)} 股扫描（{mood_text}）：近10日点火先锋 {ignition_count} 只 / "
        f"高位派发退潮 {retreat_count} 只 · 近25日机构底仓二波追踪 {len(ambush_queue)} 只"
        f"（回踩就位 {ready_n} 只）"
    )
    if hot_hits:
        top_hot_txt = "、".join(
            f"{h['name'] or h['symbol']}(#{h['rank']})" for h in hot_hits[:3]
        )
        summary += f" · 人气榜命中 {top_hot_txt}"

    payload: dict[str, Any] = {
        "as_of": as_of_iso,
        "pool_size": len(syms),
        "pool_mood": pool_mood,
        "ignition_count_10d": ignition_count,
        "retreat_count_10d": retreat_count,
        "ready_ambush_count": ready_n,
        "summary": summary,
        "vanguards": vanguards[:8],
        "ambush_queue": ambush_queue[:6],
        "hot_pool_hits": hot_hits[:5],
    }
    return payload, recent_15d_dt, hr_by_sym
