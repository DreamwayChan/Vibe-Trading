"""Dragon-Tiger (龙虎榜) brokerage seat structure parser & lake accessors.

Transforms raw exchange abnormal-trading disclosures (Eastmoney datacenter or
Tushare ``top_list`` + ``top_inst``) into a strictly deduplicated ``(symbol, date)``
panel in the local data lake (``dragon_tiger``):

1. **Deduplication (单日榜优先于三日榜 + 多异动原因去重)**:
   - When a stock triggers both a 1-day abnormal list and a 3-day cumulative
     list on the same ``date``, the 1-day list is kept (``is_three_day_board=False``)
     and 3-day seat amounts are NEVER summed on top of 1-day seats.
   - When a stock triggers two 1-day disclosures on the same day (e.g. +7%
     return deviation AND 20% turnover), identical top-5 buy/sell seat rows are
     deduplicated so seat buy/sell amounts are never double-counted.

2. **Deterministic Seat Taxonomy (五类席位归因)**:
   - ``"institution"``: ``机构专用``
   - ``"northbound"``: ``沪股通专用`` / ``深股通专用`` / ``香港中央结算``
   - ``"retail_lhasa"``: Eastmoney Lhasa retail camp (``东方财富证券`` + ``拉萨``/``山南``/``团结路``/``东环路``/``金珠西路``/``柳梧``/``昌都``)
   - ``"quant_hotmoney"``: Flagship quant HQ hubs & top hot-money branches
   - ``"other_broker"``: Standard brokerage branches

3. **Five-State Chip Structure (``seat_structure``)**:
   - ``"retail_takeover"``: 东财拉萨散户团集中接盘派发
   - ``"inst_accumulation"``: 机构席位真金白银净锁仓
   - ``"hotmoney_relay"``: 顶级游资/北向合力主封接力
   - ``"net_distribution"``: 主力席位大额净流出派发
   - ``"balanced_churn"``: 席位良性分歧换手
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Iterable, Literal, Mapping, Sequence

import pandas as pd

from src.data.registry import spec

DATASET = "dragon_tiger"

SeatType = Literal[
    "institution",
    "northbound",
    "retail_lhasa",
    "quant_hotmoney",
    "other_broker",
]

SeatStructure = Literal[
    "retail_takeover",
    "inst_accumulation",
    "hotmoney_relay",
    "net_distribution",
    "balanced_churn",
]

SEAT_TYPE_LABELS: dict[str, str] = {
    "institution": "机构专用",
    "northbound": "北向资金",
    "retail_lhasa": "东财拉萨散户营",
    "quant_hotmoney": "知名游资/量化",
    "other_broker": "普通营业部",
}

SEAT_STRUCTURE_LABELS: dict[str, str] = {
    "retail_takeover": "拉萨散户团接盘派发",
    "inst_accumulation": "机构净买锁仓",
    "hotmoney_relay": "游资/北向合力主买",
    "net_distribution": "席位大额净派发",
    "balanced_churn": "席位良性分歧换手",
}

_THREE_DAY_MARKERS: tuple[str, ...] = (
    "三日",
    "三个交易日",
    "3个交易日",
    "连续三个",
    "连续3个",
)

_LHASA_REGION_MARKERS: tuple[str, ...] = (
    "拉萨",
    "山南",
    "团结路",
    "东环路",
    "金珠西路",
    "柳梧",
    "昌都",
)

_QUANT_HOTMONEY_MARKERS: tuple[str, ...] = (
    # Quant / institutional brokerage HQ hubs
    "国际金融股份有限公司上海分公司",
    "中金公司上海分公司",
    "华泰证券股份有限公司总部",
    "华泰证券总部",
    "国泰君安证券股份有限公司总部",
    "国泰君安总部",
    "国泰海通证券股份有限公司总部",
    "中信证券股份有限公司总部",
    "中信证券总部",
    "瑞银证券",
    "高盛(中国)",
    "高盛（中国）",
    "摩根大通证券",
    # Well-known top hot-money branches (一线游资常用席位)
    "华鑫证券有限责任公司上海分公司",
    "华鑫证券上海分公司",
    "宁波桑田路",
    "杭州上塘路",
    "西安朱雀大街",
    "南京太平南路",
    "上海江苏路",
    "北京朝外大街",
    "宁波和源路",
    "西安西大街",
    "福州六一中路",
    "北京中关村大街",
    "绍兴解放北路",
    "杭州延安路",
    "深圳益田路",
    "上海溧阳路",
    "无锡清扬路",
    "上海牡丹江路",
    "台州祥和路",
)


def normalize_symbol(code: Any, secucode: Any = None) -> str:
    """Normalize an A-share code or ``SECUCODE`` / ``ts_code`` into ``XXXXXX.SH/SZ/BJ``."""
    for candidate in (secucode, code):
        if candidate is None:
            continue
        text = str(candidate).strip().upper()
        if not text:
            continue
        if "." in text:
            left, right = text.split(".", 1)
            if left.isdigit() and right in ("SH", "SZ", "BJ"):
                return f"{left.zfill(6)}.{right}"
    raw = str(code or secucode or "").strip().upper()
    if not raw:
        return ""
    bare = raw.split(".", 1)[0].strip()
    if bare.startswith(("SH", "SZ", "BJ")) and bare[2:].isdigit():
        mkt, digits = bare[:2], bare[2:].zfill(6)
        return f"{digits}.{mkt}"
    if not bare.isdigit():
        return ""
    digits = bare.zfill(6)
    if digits.startswith(("60", "68", "900")) or digits.startswith("6"):
        return f"{digits}.SH"
    if digits.startswith(("43", "82", "83", "87", "88", "92")) or digits[0] in ("4", "8", "9"):
        return f"{digits}.BJ"
    return f"{digits}.SZ"


def is_three_day_reason(reason: Any) -> bool:
    """Whether an exchange disclosure reason refers to a 3-day cumulative list."""
    text = str(reason or "").strip()
    if not text:
        return False
    return any(marker in text for marker in _THREE_DAY_MARKERS)


def classify_seat(seat_name: Any) -> SeatType:
    """ deterministically classify a brokerage seat name into one of 5 archetypes."""
    name = str(seat_name or "").strip()
    if not name:
        return "other_broker"
    if "机构专用" in name:
        return "institution"
    if any(k in name for k in ("沪股通", "深股通", "香港中央结算", "北向")):
        return "northbound"
    if "东方财富" in name and any(loc in name for loc in _LHASA_REGION_MARKERS):
        return "retail_lhasa"
    if any(marker in name for marker in _QUANT_HOTMONEY_MARKERS):
        return "quant_hotmoney"
    return "other_broker"


def classify_seat_structure(
    *,
    billboard_buy: float,
    billboard_sell: float,
    billboard_net: float,
    inst_buy: float,
    inst_net: float,
    north_net: float,
    lhasa_buy: float,
    lhasa_buy_seat_count: int,
    lhasa_buy_ratio: float,
    quant_hot_net: float,
    sum_seat_buy: float = 0.0,
    sum_seat_sell: float = 0.0,
) -> SeatStructure:
    """Classify a single stock-day Dragon-Tiger footprint into 5 actionable states."""
    denom_buy = max(billboard_buy, sum_seat_buy, 1.0)
    denom_turn = max(billboard_buy + billboard_sell, sum_seat_buy + sum_seat_sell, 1.0)

    # 1. Retail herd takeover (东财拉萨天团接盘派发)
    if (
        (lhasa_buy_seat_count >= 2 and lhasa_buy_ratio >= 0.22 and billboard_net < 0)
        or (lhasa_buy_seat_count >= 3 and lhasa_buy_ratio >= 0.30)
        or (lhasa_buy_ratio >= 0.35 and inst_net <= 0)
    ):
        return "retail_takeover"

    # 2. Institutional net accumulation (机构席位真金白银净锁仓)
    if (
        (inst_net >= 1.5e7 or (inst_net >= 5.0e6 and inst_buy / denom_buy >= 0.25))
        and billboard_net >= -5.0e6
        and lhasa_buy_ratio < 0.30
    ):
        return "inst_accumulation"

    # 3. Heavy net distribution (席位大额净流出派发)
    if (
        (billboard_net <= -1.5e7 and billboard_net / denom_turn <= -0.15)
        or (inst_net <= -2.0e7 and billboard_net < 0)
    ):
        return "net_distribution"

    # 4. Flagship hot-money / northbound relay (游资/北向合力主封接力)
    if (
        ((quant_hot_net + north_net) >= 1.0e7 and billboard_net > 0 and lhasa_buy_ratio < 0.28)
        or (billboard_net >= 2.0e7 and billboard_net / denom_turn >= 0.15 and lhasa_buy_ratio < 0.25)
    ):
        return "hotmoney_relay"

    return "balanced_churn"


def _num(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _opt_num(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _norm_side(raw_side: Any, buy: float, sell: float) -> str:
    text = str(raw_side or "").strip().upper()
    # Eastmoney uses "BUY"/"SELL" or "0"/"1" depending on endpoint; Tushare uses "0" (buy) / "1" (sell).
    if text in ("BUY", "0", "B"):
        return "BUY"
    if text in ("SELL", "1", "S"):
        return "SELL"
    return "BUY" if buy >= sell else "SELL"


def _normalize_appearance(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    sym = normalize_symbol(
        raw.get("SECURITY_CODE") or raw.get("code") or raw.get("symbol"),
        raw.get("SECUCODE") or raw.get("ts_code"),
    )
    if not sym:
        return None
    reason = str(raw.get("EXPLANATION") or raw.get("reason") or "").strip()
    b_buy = max(0.0, _num(raw.get("BILLBOARD_BUY_AMT", raw.get("l_buy", raw.get("buy_amount")))))
    b_sell = max(0.0, _num(raw.get("BILLBOARD_SELL_AMT", raw.get("l_sell", raw.get("sell_amount")))))
    b_net_raw = _opt_num(raw.get("BILLBOARD_NET_AMT", raw.get("net_amount", raw.get("net_buy"))))
    b_net = b_net_raw if b_net_raw is not None else (b_buy - b_sell)

    return {
        "symbol": sym,
        "trade_id": str(raw.get("TRADE_ID") or "").strip(),
        "name": str(raw.get("SECURITY_NAME_ABBR") or raw.get("name") or "").strip(),
        "close": _opt_num(raw.get("CLOSE_PRICE", raw.get("close"))),
        "pct_chg": _opt_num(raw.get("CHANGE_RATE", raw.get("pct_change", raw.get("change_pct")))),
        "turnover": _opt_num(raw.get("ACCUM_AMOUNT", raw.get("amount", raw.get("turnover")))),
        "billboard_buy": b_buy,
        "billboard_sell": b_sell,
        "billboard_net": b_net,
        "reason": reason,
        "is_three_day": is_three_day_reason(reason),
    }


def _normalize_seat(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    seat_name = str(raw.get("OPERATEDEPT_NAME") or raw.get("exalter") or raw.get("seat") or "").strip()
    if not seat_name:
        return None
    sym = normalize_symbol(
        raw.get("SECURITY_CODE") or raw.get("code") or raw.get("symbol"),
        raw.get("SECUCODE") or raw.get("ts_code"),
    )
    buy = max(0.0, _num(raw.get("BUY", raw.get("buy"))))
    sell = max(0.0, _num(raw.get("SELL", raw.get("sell"))))
    net_raw = _opt_num(raw.get("NET", raw.get("net_buy", raw.get("net"))))
    net = net_raw if net_raw is not None else (buy - sell)
    reason = str(raw.get("EXPLANATION") or raw.get("reason") or "").strip()
    side = _norm_side(raw.get("SIDE", raw.get("side")), buy, sell)
    return {
        "symbol": sym,
        "trade_id": str(raw.get("TRADE_ID") or "").strip(),
        "seat": seat_name,
        "seat_type": classify_seat(seat_name),
        "side": side,
        "buy": buy,
        "sell": sell,
        "net": net,
        "reason": reason,
        "is_three_day": is_three_day_reason(reason) if reason else None,
    }


def summarize_seat_rows(
    seats: Sequence[Mapping[str, Any]],
    *,
    billboard_buy: float = 0.0,
    billboard_sell: float = 0.0,
    billboard_net: float | None = None,
) -> dict[str, Any]:
    """Summarize deduplicated seat rows for one ``(symbol, date)`` disclosure.

    Important Eastmoney / Tushare nuance: when a named brokerage branch (e.g. an
    Eastmoney Lhasa branch or quant branch) ranks in BOTH the top-5 buyers and
    top-5 sellers on the same day, both the BUY table and the SELL table report
    that branch's full session ``BUY`` and ``SELL`` amounts.  Named branches are
    therefore merged once per branch name, whereas ``机构专用`` (which masks
    multiple distinct institutional seats) keeps distinct ``(buy, sell)`` rows.
    """
    named_branches: dict[str, dict[str, Any]] = {}
    inst_seen: set[tuple[int, int]] = set()
    deduped: list[dict[str, Any]] = []

    for raw in seats:
        norm = _normalize_seat(raw) if "seat_type" not in raw else dict(raw)
        if not norm:
            continue
        seat_name = str(norm["seat"])
        b_val = float(norm["buy"])
        s_val = float(norm["sell"])
        is_buy_side = str(norm["side"]) == "BUY"

        if norm["seat_type"] == "institution":
            # Distinct institutional funds share the name "机构专用"; only collapse
            # exact (buy, sell) duplicates across BUY/SELL tables or multi-reason triggers.
            ikey = (int(round(b_val)), int(round(s_val)))
            if ikey in inst_seen:
                continue
            inst_seen.add(ikey)
            norm["on_buy_list"] = is_buy_side or (b_val > s_val)
            deduped.append(norm)
        else:
            existing = named_branches.get(seat_name)
            if existing is None:
                entry = dict(norm)
                entry["on_buy_list"] = is_buy_side
                named_branches[seat_name] = entry
                deduped.append(entry)
            else:
                existing["buy"] = max(float(existing["buy"]), b_val)
                existing["sell"] = max(float(existing["sell"]), s_val)
                existing["net"] = float(existing["buy"]) - float(existing["sell"])
                existing["on_buy_list"] = bool(existing["on_buy_list"] or is_buy_side)

    inst_buy = inst_sell = 0.0
    inst_cnt = 0
    north_buy = north_sell = 0.0
    lhasa_buy = lhasa_sell = 0.0
    lhasa_buy_cnt = 0
    qh_buy = qh_sell = 0.0
    sum_buy = sum_sell = 0.0

    top_buy_seat = ""
    top_buy_amt = -1.0
    top_sell_seat = ""
    top_sell_amt = -1.0

    for row in deduped:
        b = float(row["buy"])
        s = float(row["sell"])
        st = str(row["seat_type"])
        side = str(row["side"])
        sum_buy += b
        sum_sell += s

        if b > top_buy_amt and b > 0:
            top_buy_amt = b
            top_buy_seat = str(row["seat"])
        if s > top_sell_amt and s > 0:
            top_sell_amt = s
            top_sell_seat = str(row["seat"])

        if st == "institution":
            inst_buy += b
            inst_sell += s
            inst_cnt += 1
        elif st == "northbound":
            north_buy += b
            north_sell += s
        elif st == "retail_lhasa":
            lhasa_buy += b
            lhasa_sell += s
            if bool(row.get("on_buy_list")) or side == "BUY" or b > s:
                lhasa_buy_cnt += 1
        elif st == "quant_hotmoney":
            qh_buy += b
            qh_sell += s

    eff_b_buy = billboard_buy if billboard_buy > 0 else sum_buy
    eff_b_sell = billboard_sell if billboard_sell > 0 else sum_sell
    eff_b_net = billboard_net if billboard_net is not None else (eff_b_buy - eff_b_sell)

    denom = max(eff_b_buy, sum_buy)
    lhasa_ratio = min(1.0, max(0.0, lhasa_buy / denom)) if denom > 0 else 0.0

    inst_net = inst_buy - inst_sell
    north_net = north_buy - north_sell
    lhasa_net = lhasa_buy - lhasa_sell
    qh_net = qh_buy - qh_sell

    structure = classify_seat_structure(
        billboard_buy=eff_b_buy,
        billboard_sell=eff_b_sell,
        billboard_net=eff_b_net,
        inst_buy=inst_buy,
        inst_net=inst_net,
        north_net=north_net,
        lhasa_buy=lhasa_buy,
        lhasa_buy_seat_count=lhasa_buy_cnt,
        lhasa_buy_ratio=lhasa_ratio,
        quant_hot_net=qh_net,
        sum_seat_buy=sum_buy,
        sum_seat_sell=sum_sell,
    )

    return {
        "billboard_buy": round(eff_b_buy, 2),
        "billboard_sell": round(eff_b_sell, 2),
        "billboard_net": round(eff_b_net, 2),
        "inst_buy": round(inst_buy, 2),
        "inst_sell": round(inst_sell, 2),
        "inst_net": round(inst_net, 2),
        "inst_seat_count": int(inst_cnt),
        "north_buy": round(north_buy, 2),
        "north_sell": round(north_sell, 2),
        "north_net": round(north_net, 2),
        "lhasa_buy": round(lhasa_buy, 2),
        "lhasa_sell": round(lhasa_sell, 2),
        "lhasa_net": round(lhasa_net, 2),
        "lhasa_buy_seat_count": int(lhasa_buy_cnt),
        "lhasa_buy_ratio": round(lhasa_ratio, 4),
        "quant_hot_buy": round(qh_buy, 2),
        "quant_hot_sell": round(qh_sell, 2),
        "quant_hot_net": round(qh_net, 2),
        "seat_count": int(len(deduped)),
        "top_buy_seat": top_buy_seat,
        "top_sell_seat": top_sell_seat,
        "seat_structure": structure,
        "seat_structure_label": SEAT_STRUCTURE_LABELS.get(structure, structure),
    }


def empty_frame() -> pd.DataFrame:
    """Return an empty DataFrame adhering to the ``dragon_tiger`` registry schema."""
    cols = list(spec(DATASET).column_names)
    return pd.DataFrame(columns=cols)


def aggregate_session_dragon_tiger(
    appearances_raw: Sequence[Mapping[str, Any]],
    seats_raw: Sequence[Mapping[str, Any]],
    *,
    trade_date: str,
    source: str = "eastmoney",
) -> pd.DataFrame:
    """Aggregate one trade session's raw appearances & seats into the lake schema."""
    date_iso = str(trade_date).strip()[:10]
    if len(date_iso) == 8 and date_iso.isdigit():
        date_iso = f"{date_iso[:4]}-{date_iso[4:6]}-{date_iso[6:]}"

    apps_by_sym: dict[str, list[dict[str, Any]]] = {}
    for raw in appearances_raw or ():
        norm = _normalize_appearance(raw)
        if norm is not None:
            apps_by_sym.setdefault(norm["symbol"], []).append(norm)

    if not apps_by_sym:
        return empty_frame()

    seats_by_sym: dict[str, list[dict[str, Any]]] = {}
    for raw in seats_raw or ():
        norm = _normalize_seat(raw)
        if norm is not None and norm["symbol"]:
            seats_by_sym.setdefault(norm["symbol"], []).append(norm)

    vintage_ts = pd.Timestamp(dt.datetime.now(dt.timezone.utc).replace(tzinfo=None))
    records: list[dict[str, Any]] = []

    for sym in sorted(apps_by_sym):
        cand_apps = apps_by_sym[sym]
        one_day_apps = [a for a in cand_apps if not a["is_three_day"]]
        if one_day_apps:
            # Prefer 1-day abnormal list over 3-day cumulative list; if multiple 1-day triggers
            # exist, pick the row with largest disclosed board turnover without summing them.
            chosen = max(
                one_day_apps,
                key=lambda a: (a["billboard_buy"] + a["billboard_sell"], abs(a["billboard_net"])),
            )
            is_3d = False
            all_reasons = sorted({a["reason"] for a in one_day_apps if a["reason"]})
        else:
            chosen = max(
                cand_apps,
                key=lambda a: (a["billboard_buy"] + a["billboard_sell"], abs(a["billboard_net"])),
            )
            is_3d = True
            all_reasons = sorted({a["reason"] for a in cand_apps if a["reason"]})

        sym_seats = seats_by_sym.get(sym, [])
        # 1. Exact foreign-key match on Eastmoney TRADE_ID when present on both sides:
        chosen_tid = chosen.get("trade_id") or ""
        tid_seats = [s for s in sym_seats if chosen_tid and s.get("trade_id") == chosen_tid]
        if tid_seats:
            horizon_seats = tid_seats
        else:
            # 2. Otherwise filter seats to match the chosen board horizon (1-day vs 3-day)
            horizon_seats = [
                s for s in sym_seats if s["is_three_day"] is None or bool(s["is_three_day"]) == is_3d
            ]
            if not horizon_seats and sym_seats and all(s["is_three_day"] is None for s in sym_seats):
                horizon_seats = sym_seats

            # 3. Narrow to chosen["reason"] when seat rows carry explicit reason strings
            if chosen["reason"] and horizon_seats:
                exact_reason_seats = [s for s in horizon_seats if s["reason"] == chosen["reason"]]
                if exact_reason_seats:
                    horizon_seats = exact_reason_seats

        seat_metrics = summarize_seat_rows(
            horizon_seats,
            billboard_buy=chosen["billboard_buy"],
            billboard_sell=chosen["billboard_sell"],
            billboard_net=chosen["billboard_net"],
        )

        records.append(
            {
                "symbol": sym,
                "date": date_iso,
                "name": chosen["name"],
                "close": chosen["close"],
                "pct_chg": chosen["pct_chg"],
                "turnover": chosen["turnover"],
                "billboard_buy": seat_metrics["billboard_buy"],
                "billboard_sell": seat_metrics["billboard_sell"],
                "billboard_net": seat_metrics["billboard_net"],
                "is_three_day_board": bool(is_3d),
                "reason": "；".join(all_reasons) if all_reasons else chosen["reason"],
                "inst_buy": seat_metrics["inst_buy"],
                "inst_sell": seat_metrics["inst_sell"],
                "inst_net": seat_metrics["inst_net"],
                "inst_seat_count": seat_metrics["inst_seat_count"],
                "north_buy": seat_metrics["north_buy"],
                "north_sell": seat_metrics["north_sell"],
                "north_net": seat_metrics["north_net"],
                "lhasa_buy": seat_metrics["lhasa_buy"],
                "lhasa_sell": seat_metrics["lhasa_sell"],
                "lhasa_net": seat_metrics["lhasa_net"],
                "lhasa_buy_seat_count": seat_metrics["lhasa_buy_seat_count"],
                "lhasa_buy_ratio": seat_metrics["lhasa_buy_ratio"],
                "quant_hot_buy": seat_metrics["quant_hot_buy"],
                "quant_hot_sell": seat_metrics["quant_hot_sell"],
                "quant_hot_net": seat_metrics["quant_hot_net"],
                "seat_count": seat_metrics["seat_count"],
                "top_buy_seat": seat_metrics["top_buy_seat"],
                "top_sell_seat": seat_metrics["top_sell_seat"],
                "seat_structure": seat_metrics["seat_structure"],
                "source": str(source or "eastmoney"),
                "vintage": vintage_ts,
            }
        )

    cols = list(spec(DATASET).column_names)
    df = pd.DataFrame(records)
    df = df[cols].sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)
    return df


def save_dragon_tiger(frame: pd.DataFrame) -> int:
    """Idempotently upsert ``dragon_tiger`` rows partitioned by ``year``."""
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


def load_dragon_tiger_from_lake(
    *,
    symbols: Iterable[str] | None = None,
    start: str | None = None,
    end: str | None = None,
) -> pd.DataFrame:
    """Offline lake reader for ``dragon_tiger`` (zero network calls)."""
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
    return frame.sort_values(["date", "symbol"], kind="stable").reset_index(drop=True)


def latest_symbol_seat_signals(
    symbols: Sequence[str],
    *,
    as_of: str,
    lookback_days: int = 5,
) -> dict[str, dict[str, Any]]:
    """Return the most recent causal Dragon-Tiger record per symbol within ``lookback_days`` calendar/session window."""
    if not symbols:
        return {}
    end_date = dt.date.fromisoformat(str(as_of)[:10])
    # Calendar buffer (~2x trading lookback + weekend cushion)
    cal_span = max(int(lookback_days) * 2 + 4, 7)
    start_iso = (end_date - dt.timedelta(days=cal_span)).isoformat()
    end_iso = end_date.isoformat()

    df = load_dragon_tiger_from_lake(symbols=symbols, start=start_iso, end=end_iso)
    if df.empty:
        return {}

    # Keep only the trailing `lookback_days` distinct board dates if present, or calendar window
    out: dict[str, dict[str, Any]] = {}
    for record in df.sort_values("date", kind="stable").to_dict(orient="records"):
        sym = str(record.get("symbol") or "")
        if not sym:
            continue
        rec_date = dt.date.fromisoformat(str(record["date"])[:10])
        if 0 <= (end_date - rec_date).days <= max(int(lookback_days) + 3, 5):
            record["seat_structure_label"] = SEAT_STRUCTURE_LABELS.get(
                str(record.get("seat_structure") or ""), str(record.get("seat_structure") or "")
            )
            out[sym] = record
    return out
