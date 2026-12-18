"""Dragon-Tiger (龙虎榜) board tool backed by the Eastmoney datacenter API.

The Shanghai/Shenzhen exchanges publish a daily "dragon-tiger" (龙虎榜) board
listing every A-share that triggered an abnormal-trading disclosure, together
with the brokerage seats that drove the largest buys and sells. Eastmoney
re-serves this disclosure through its free, no-auth ``datacenter-web`` JSON
endpoint, which it rate-limits by source IP, so every request here routes
through the shared throttled Eastmoney client.

This tool is read-only: it returns the day's board appearances (optionally
narrowed to one A-share ``code``) and, for a specific security, the ranked
top buy/sell brokerage seats.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from backtest.loaders import eastmoney_client
from src.agent.tools import BaseTool
from src.data.dragon_tiger import (
    SEAT_TYPE_LABELS,
    classify_seat,
    load_dragon_tiger_from_lake,
    summarize_seat_rows,
)
from src.tools import tushare_fallbacks

logger = logging.getLogger(__name__)

# Eastmoney datacenter report endpoint and the two report names this tool reads.
_DATACENTER_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
_APPEARANCE_REPORT = "RPT_DAILYBILLBOARD_DETAILS"
_SEAT_BUY_REPORT = "RPT_BILLBOARD_DAILYDETAILSBUY"
_SEAT_SELL_REPORT = "RPT_BILLBOARD_DAILYDETAILSSELL"

# Per-symbol caps so a wide market day never returns an unbounded payload.
_MAX_APPEARANCES = 200
_MAX_SEATS = 30


def _compact_date(date: str) -> str:
    """Normalize a ``YYYY-MM-DD`` (or already-compact) date for the API filter.

    Args:
        date: A trade date such as ``"2024-01-02"`` or ``"20240102"``.

    Returns:
        The date in dashed ``YYYY-MM-DD`` form expected by the datacenter
        ``TRADE_DATE`` filter.

    Raises:
        ValueError: The string is not a recognizable 8-digit / dashed date.
    """
    cleaned = date.strip()
    digits = cleaned.replace("-", "")
    if len(digits) != 8 or not digits.isdigit():
        raise ValueError(f"invalid date: {date!r}; expected YYYY-MM-DD")
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}"


def _bare_code(code: str) -> str:
    """Strip any exchange suffix to the bare numeric A-share code.

    Args:
        code: A symbol such as ``"600519.SH"``, ``"000001.SZ"`` or ``"600519"``.

    Returns:
        The leading numeric code (e.g. ``"600519"``).
    """
    return code.strip().upper().split(".", 1)[0]


def _fetch_report(
    report_name: str, *, filter_expr: str, sort_columns: str, sort_types: str
) -> list[dict[str, Any]]:
    """Pull one page of datacenter rows for a report, tolerating empty results.

    Args:
        report_name: Eastmoney ``reportName`` (e.g. ``RPT_DAILYBILLBOARD_DETAILS``).
        filter_expr: The datacenter ``filter`` predicate string.
        sort_columns: Column name to sort by.
        sort_types: Sort direction (``"1"`` ascending, ``"-1"`` descending).

    Returns:
        The list of row dicts under ``result.data``; empty when none.

    Raises:
        requests.RequestException: Network failure, propagated to the caller.
        requests.HTTPError: Non-2xx response status.
        ValueError: Body is not valid JSON.
    """
    payload = eastmoney_client.get_json(
        _DATACENTER_URL,
        params={
            "reportName": report_name,
            "columns": "ALL",
            "filter": filter_expr,
            "sortColumns": sort_columns,
            "sortTypes": sort_types,
            "pageNumber": "1",
            "pageSize": "500",
            "source": "WEB",
            "client": "WEB",
        },
    )
    if not isinstance(payload, dict):
        return []
    result = payload.get("result")
    if not isinstance(result, dict):
        return []
    data = result.get("data")
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def _appearance_row(raw: dict[str, Any]) -> dict[str, Any]:
    """Project a raw appearance row to a compact, named record.

    Args:
        raw: One ``RPT_DAILYBILLBOARD_DETAILS`` row.

    Returns:
        A flat dict of the fields a research caller cares about.
    """
    return {
        "code": raw.get("SECURITY_CODE"),
        "name": raw.get("SECURITY_NAME_ABBR"),
        "close": raw.get("CLOSE_PRICE"),
        "change_pct": raw.get("CHANGE_RATE"),
        "net_buy": raw.get("BILLBOARD_NET_AMT"),
        "buy_amount": raw.get("BILLBOARD_BUY_AMT"),
        "sell_amount": raw.get("BILLBOARD_SELL_AMT"),
        "turnover": raw.get("ACCUM_AMOUNT"),
        "reason": raw.get("EXPLANATION"),
    }


def _seat_row(raw: dict[str, Any]) -> dict[str, Any]:
    """Project a raw seat row to a compact, named record.

    Args:
        raw: One ``RPT_BILLBOARD_TRADEDETAIL`` row.

    Returns:
        A flat dict describing one brokerage seat's buy/sell footprint.
    """
    seat_name = raw.get("OPERATEDEPT_NAME")
    st = classify_seat(seat_name)
    return {
        "seat": seat_name,
        "seat_type": st,
        "seat_type_label": SEAT_TYPE_LABELS.get(st, st),
        "side": raw.get("SIDE"),
        "buy": raw.get("BUY"),
        "sell": raw.get("SELL"),
        "net": raw.get("NET"),
        "rank": raw.get("RANK"),
    }


class DragonTigerTool(BaseTool):
    """Query the Eastmoney A-share dragon-tiger (龙虎榜) disclosure board."""

    name = "get_dragon_tiger"
    description = (
        "Fetch the A-share dragon-tiger board (龙虎榜) for a given trade date from "
        "Eastmoney's free datacenter API. Markets: China A-share (SH/SZ). Omit "
        "'code' for the full-market list of every security that appeared on the "
        "board that day; supply 'code' to also get that security's ranked top "
        "buy/sell brokerage seats. Read-only, no auth. "
        'Example: {"date": "2024-01-02", "code": "600519.SH"}.'
    )
    parameters = {
        "type": "object",
        "properties": {
            "date": {
                "type": "string",
                "description": "Trade date in YYYY-MM-DD format (e.g. 2024-01-02).",
            },
            "code": {
                "type": "string",
                "description": (
                    "Optional A-share symbol or bare code (e.g. '600519.SH' or "
                    "'600519'). Omit to list the entire market's board for the "
                    "date; supply it to also fetch that security's seat detail."
                ),
            },
            "use_lake": {
                "type": "boolean",
                "description": (
                    "When true, read deduplicated seat-structure records from the "
                    "local 'dragon_tiger' lake dataset first before hitting HTTP."
                ),
            },
        },
        "required": ["date"],
    }

    def execute(self, **kwargs: Any) -> str:
        """Fetch dragon-tiger appearances (and seats when ``code`` is given).

        Args:
            **kwargs: ``date`` (required, YYYY-MM-DD) and optional ``code``.

        Returns:
            A JSON string envelope. On success:
            ``{"ok": true, "market": "a_share", "source": "eastmoney",
            "data": {...}}``. On failure: ``{"ok": false, "error": "..."}``.
        """
        date_arg = kwargs.get("date")
        if not isinstance(date_arg, str) or not date_arg.strip():
            return self._error("missing required parameter: date")

        try:
            trade_date = _compact_date(date_arg)
        except ValueError as exc:
            return self._error(str(exc))

        code_arg = kwargs.get("code")
        code = _bare_code(code_arg) if isinstance(code_arg, str) and code_arg.strip() else None

        if bool(kwargs.get("use_lake")):
            lake_data = self._collect_from_lake(trade_date, code)
            if lake_data is not None:
                return json.dumps(
                    {"ok": True, "market": "a_share", "source": "lake", "data": lake_data},
                    ensure_ascii=False,
                )

        try:
            data = self._collect(trade_date, code)
        except Exception as exc:  # noqa: BLE001 - surface any fetch failure as an envelope
            logger.warning("dragon-tiger fetch failed for %s/%s: %s", trade_date, code, exc)
            try:
                data = tushare_fallbacks.fetch_dragon_tiger(trade_date, code)
            except Exception as fallback_exc:  # noqa: BLE001 - return both provider failures
                return self._error(
                    "eastmoney dragon-tiger fetch failed: "
                    f"{exc}; tushare fallback failed: {fallback_exc}"
                )
            return json.dumps(
                {
                    "ok": True,
                    "market": "a_share",
                    "source": "tushare",
                    "warnings": [f"eastmoney failed ({exc}); used tushare fallback"],
                    "data": data,
                },
                ensure_ascii=False,
            )

        return json.dumps(
            {"ok": True, "market": "a_share", "source": "eastmoney", "data": data},
            ensure_ascii=False,
        )

    def _collect(self, trade_date: str, code: str | None) -> dict[str, Any]:
        """Assemble the appearances and (optionally) seat detail payload.

        Args:
            trade_date: Dashed ``YYYY-MM-DD`` trade date.
            code: Bare A-share code, or ``None`` for the full-market list.

        Returns:
            A dict with ``date``, capped ``appearances`` and, when ``code`` is
            given, capped ``seats`` plus the seat ``code``.
        """
        appear_filter = f"(TRADE_DATE='{trade_date}')"
        if code:
            appear_filter += f"(SECURITY_CODE=\"{code}\")"
        appearances_raw = _fetch_report(
            _APPEARANCE_REPORT,
            filter_expr=appear_filter,
            sort_columns="BILLBOARD_NET_AMT",
            sort_types="-1",
        )
        appearances = [_appearance_row(r) for r in appearances_raw[:_MAX_APPEARANCES]]

        data: dict[str, Any] = {
            "date": trade_date,
            "count": len(appearances_raw),
            "appearances": appearances,
        }
        if code:
            data["code"] = code
            seat_filter = f"(TRADE_DATE='{trade_date}')(SECURITY_CODE=\"{code}\")"
            buy_raw = _fetch_report(
                _SEAT_BUY_REPORT,
                filter_expr=seat_filter,
                sort_columns="BUY",
                sort_types="-1",
            )
            if buy_raw and all("SIDE" in r for r in buy_raw):
                seats_raw = buy_raw
            else:
                for r in buy_raw:
                    r.setdefault("SIDE", "BUY")
                sell_raw = _fetch_report(
                    _SEAT_SELL_REPORT,
                    filter_expr=seat_filter,
                    sort_columns="SELL",
                    sort_types="-1",
                )
                for r in sell_raw:
                    r.setdefault("SIDE", "SELL")
                seats_raw = buy_raw + sell_raw
            data["seats"] = [_seat_row(r) for r in seats_raw[:_MAX_SEATS]]
            primary_app = next((a for a in appearances if str(a.get("code") or "") == code), {})
            data["seat_summary"] = summarize_seat_rows(
                seats_raw,
                billboard_buy=float(primary_app.get("buy_amount") or 0.0),
                billboard_sell=float(primary_app.get("sell_amount") or 0.0),
                billboard_net=(
                    float(primary_app["net_buy"])
                    if primary_app.get("net_buy") is not None
                    else None
                ),
            )
        return data

    @staticmethod
    def _collect_from_lake(trade_date: str, code: str | None) -> dict[str, Any] | None:
        """Read pre-aggregated Dragon-Tiger records from the local lake when available."""
        df = load_dragon_tiger_from_lake(
            symbols=[code] if code else None,
            start=trade_date,
            end=trade_date,
        )
        if df.empty:
            return None
        appearances = [
            {
                "code": str(r["symbol"]).split(".", 1)[0],
                "symbol": r["symbol"],
                "name": r["name"],
                "close": r["close"],
                "change_pct": r["pct_chg"],
                "net_buy": r["billboard_net"],
                "buy_amount": r["billboard_buy"],
                "sell_amount": r["billboard_sell"],
                "turnover": r["turnover"],
                "reason": r["reason"],
                "is_three_day_board": bool(r["is_three_day_board"]),
                "seat_structure": r["seat_structure"],
                "inst_net": r["inst_net"],
                "lhasa_buy_ratio": r["lhasa_buy_ratio"],
                "quant_hot_net": r["quant_hot_net"],
            }
            for r in df.head(_MAX_APPEARANCES).to_dict(orient="records")
        ]
        payload: dict[str, Any] = {
            "date": trade_date,
            "count": int(len(df)),
            "appearances": appearances,
        }
        if code:
            payload["code"] = code
            row = df.iloc[0].to_dict()
            payload["seat_summary"] = {
                "seat_structure": row.get("seat_structure"),
                "inst_buy": row.get("inst_buy"),
                "inst_sell": row.get("inst_sell"),
                "inst_net": row.get("inst_net"),
                "inst_seat_count": row.get("inst_seat_count"),
                "north_net": row.get("north_net"),
                "lhasa_buy": row.get("lhasa_buy"),
                "lhasa_buy_seat_count": row.get("lhasa_buy_seat_count"),
                "lhasa_buy_ratio": row.get("lhasa_buy_ratio"),
                "quant_hot_net": row.get("quant_hot_net"),
                "top_buy_seat": row.get("top_buy_seat"),
                "top_sell_seat": row.get("top_sell_seat"),
            }
        return payload

    @staticmethod
    def _error(message: str) -> str:
        """Render a failure envelope as a JSON string.

        Args:
            message: Human-readable error text.

        Returns:
            ``{"ok": false, "error": message}`` as a JSON string.
        """
        return json.dumps({"ok": False, "error": message}, ensure_ascii=False)
