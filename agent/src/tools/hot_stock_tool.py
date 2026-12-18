"""A-share retail popularity leaderboard & volume-price crowding diagnosis tool."""

from __future__ import annotations

import json
import logging
from typing import Any

from src.agent.tools import BaseTool
from src.data import bars as bar_store
from src.data import dragon_tiger, hot_rank, hub, regulatory, retail_attention
from src.data.ingest.hot_rank import fetch_live_hot_rank

logger = logging.getLogger(__name__)


class HotStockAttentionTool(BaseTool):
    """Query A-share retail popularity rankings and 4-way crowding/exhaustion diagnostics."""

    name = "get_hot_stock_attention"
    description = (
        "Inspect China A-share retail attention crowding: (1) Top-100 popularity "
        "leaderboard (人气热榜排名与跃迁), cross-annotated with Dragon-Tiger Lhasa "
        "retail seat ratio; or (2) when 'code' is supplied, full 4-way microstructure "
        "diagnosis combining Popularity Rank, OHLCV Volume-Price Exhaustion "
        "(高位爆量滞涨/退潮套牢), Dragon-Tiger brokerage seats, and Exchange Regulatory "
        "Monitoring distance. Read-only."
    )
    parameters = {
        "type": "object",
        "properties": {
            "date": {
                "type": "string",
                "description": "Optional trade date YYYY-MM-DD (defaults to latest settled session).",
            },
            "code": {
                "type": "string",
                "description": (
                    "Optional A-share symbol (e.g. '000158.SZ' or '000158') for single-stock "
                    "4-way retail crowding & regulatory diagnosis."
                ),
            },
            "top_n": {
                "type": "integer",
                "description": "Number of top popularity rows to return when 'code' is omitted (default: 20, max: 100).",
            },
            "use_lake": {
                "type": "boolean",
                "description": "Read settled popularity snapshot from local lake first (default: true).",
            },
        },
        "required": [],
    }

    def execute(self, **kwargs: Any) -> str:
        date_arg = str(kwargs.get("date") or "").strip()[:10]
        as_of = date_arg if date_arg else str(hub.resolve_as_of().date)[:10]
        code_arg = str(kwargs.get("code") or "").strip()
        sym = dragon_tiger.normalize_symbol(code_arg) if code_arg else ""
        top_n = max(1, min(int(kwargs.get("top_n") or 20), 100))
        use_lake = bool(kwargs.get("use_lake", True))

        try:
            rank_df, rank_src = self._resolve_hot_ranks(as_of, use_lake=use_lake)
        except Exception as exc:  # noqa: BLE001
            logger.warning("hot_rank resolution failed: %s", exc)
            rank_df = hot_rank.empty_frame()
            rank_src = "unavailable"

        if sym:
            payload = self._diagnose_symbol(sym, as_of=as_of, rank_df=rank_df)
            return json.dumps(
                {"ok": True, "market": "a_share", "source": rank_src, "data": payload},
                ensure_ascii=False,
            )

        if rank_df.empty:
            return json.dumps(
                {"ok": False, "error": f"no hot_rank data available for {as_of}"},
                ensure_ascii=False,
            )

        syms = rank_df["symbol"].head(top_n).astype(str).tolist()
        dt_map = dragon_tiger.latest_symbol_seat_signals(syms, as_of=as_of, lookback_days=3)
        items: list[dict[str, Any]] = []
        for row in rank_df.head(top_n).to_dict(orient="records"):
            s = str(row["symbol"])
            dt_rec = dt_map.get(s)
            items.append(
                {
                    "rank": int(row["rank"]),
                    "rank_change": int(row["rank_change"]),
                    "symbol": s,
                    "name": row["name"],
                    "close": row["close"],
                    "pct_chg": row["pct_chg"],
                    "heat_tier": row["heat_tier"],
                    "dragon_tiger_structure": dt_rec.get("seat_structure") if dt_rec else None,
                    "lhasa_buy_ratio": dt_rec.get("lhasa_buy_ratio") if dt_rec else None,
                }
            )
        return json.dumps(
            {
                "ok": True,
                "market": "a_share",
                "source": rank_src,
                "data": {"as_of": as_of, "count": len(items), "items": items},
            },
            ensure_ascii=False,
        )

    @staticmethod
    def _resolve_hot_ranks(as_of: str, *, use_lake: bool) -> tuple[Any, str]:
        if use_lake:
            df = hot_rank.load_hot_rank_from_lake(start=as_of, end=as_of)
            if not df.empty:
                return df, "lake"
        settled_now = str(hub.resolve_as_of().date)[:10]
        if as_of == settled_now:
            raw_rows, src = fetch_live_hot_rank()
            if raw_rows:
                return hot_rank.build_hot_rank_frame(raw_rows, trade_date=as_of, source=src), src
        return hot_rank.empty_frame(), "empty"

    @staticmethod
    def _diagnose_symbol(sym: str, *, as_of: str, rank_df: Any) -> dict[str, Any]:
        rk_val: int | None = None
        rk_row: dict[str, Any] | None = None
        if rank_df is not None and not rank_df.empty:
            matched = rank_df[rank_df["symbol"] == sym]
            if not matched.empty:
                rk_row = matched.iloc[0].to_dict()
                rk_val = int(rk_row["rank"])

        dt_map = dragon_tiger.latest_symbol_seat_signals([sym], as_of=as_of, lookback_days=5)
        dt_rec = dt_map.get(sym)

        bars_raw = bar_store.load_bars("1d", symbols=[sym, "000300.SH"], end=as_of)
        by_sym = bar_store.bars_by_symbol(bars_raw) if not bars_raw.empty else {}
        sym_frame = by_sym.get(sym)
        bench_frame = by_sym.get("000300.SH")

        att_snap = retail_attention.compute_symbol_retail_attention(
            sym,
            sym_frame,
            as_of=as_of,
            hot_rank=rk_val,
            dt_record=dt_rec,
        )
        reg_snap = regulatory.compute_symbol_regulatory_snapshot(
            sym,
            sym_frame,
            as_of=as_of,
            benchmark_frame=bench_frame,
        )

        return {
            "symbol": sym,
            "as_of": as_of,
            "hot_rank": (
                {
                    "rank": int(rk_row["rank"]),
                    "rank_change": int(rk_row["rank_change"]),
                    "heat_tier": rk_row["heat_tier"],
                    "name": rk_row["name"],
                }
                if rk_row
                else None
            ),
            "retail_attention": att_snap.to_dict() if att_snap else None,
            "dragon_tiger": (
                {
                    "date": dt_rec.get("date"),
                    "seat_structure": dt_rec.get("seat_structure"),
                    "inst_net": dt_rec.get("inst_net"),
                    "lhasa_buy_seat_count": dt_rec.get("lhasa_buy_seat_count"),
                    "lhasa_buy_ratio": dt_rec.get("lhasa_buy_ratio"),
                    "quant_hot_net": dt_rec.get("quant_hot_net"),
                }
                if dt_rec
                else None
            ),
            "regulatory": reg_snap.to_dict() if reg_snap else None,
        }
