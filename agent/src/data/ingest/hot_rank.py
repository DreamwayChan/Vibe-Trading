"""Daily post-close A-share popularity leaderboard (``hot_rank``) ingester.

Captures the live Top-100 retail attention leaderboard (Eastmoney ``emappdata``
rank + ``hisRc`` rank-jump delta merged with Akshare ``stock_hot_rank_em`` quote
fields) and stamps it onto the latest **settled** trading session
(``hub.resolve_as_of().date``).

Note on point-in-time semantics: because public popularity leaderboards reflect
the current snapshot and cannot be queried retroactively for arbitrary historical
dates, this job only writes for the current settled ``as_of`` session (refusing
to mislabel today's live rankings under a historical ``end`` date).
"""

from __future__ import annotations

import logging
from typing import Any

import requests

logger = logging.getLogger(__name__)

__all__ = ["daily", "fetch_live_hot_rank"]

_EM_RANK_URL = "https://emappdata.eastmoney.com/stockrank/getAllCurrentList"
_EM_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_EM_APP_ID = "jg954321"
_EM_GLOBAL_ID = "786e4c21-70dc-435a-93bb-38"


def _fetch_emappdata_top100() -> list[dict[str, Any]]:
    """Fetch Top-100 popularity ranks & historical rank changes from Eastmoney ``emappdata``."""
    from backtest.loaders.eastmoney_client import _use_direct_connection

    sess = requests.Session()
    if _use_direct_connection():
        sess.trust_env = False
    try:
        resp = sess.post(
            _EM_RANK_URL,
            json={
                "appId": _EM_APP_ID,
                "globalId": _EM_GLOBAL_ID,
                "marketType": "",
                "pageNo": 1,
                "pageSize": 100,
            },
            timeout=(5.0, 10.0),
        )
        resp.raise_for_status()
        payload = resp.json()
    finally:
        sess.close()

    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, list):
        return []
    return [row for row in data if isinstance(row, dict)]


def _fetch_akshare_top100() -> list[dict[str, Any]]:
    """Fetch Top-100 popularity rows with stock name, price & pct_chg via Akshare."""
    import akshare as ak

    df = ak.stock_hot_rank_em()
    if df is None or getattr(df, "empty", True):
        return []
    return [row for row in df.to_dict(orient="records") if isinstance(row, dict)]


def _enrich_quotes_eastmoney(symbols: list[str]) -> dict[str, dict[str, Any]]:
    """Batch-fetch stock name, latest close & pct_chg for Top-100 symbols (Tencent batch primary, Eastmoney fallback)."""
    from backtest.loaders.eastmoney_client import _use_direct_connection
    from src.data.dragon_tiger import normalize_symbol

    out: dict[str, dict[str, Any]] = {}
    q_codes: list[str] = []
    for sym in symbols:
        if not sym or "." not in sym:
            continue
        code, mkt = sym.split(".", 1)
        q_codes.append(f"{mkt.lower()}{code}")
    if q_codes:
        sess = requests.Session()
        if _use_direct_connection():
            sess.trust_env = False
        try:
            resp = sess.get(
                f"https://qt.gtimg.cn/q={','.join(q_codes)}",
                timeout=(4.0, 8.0),
            )
            resp.encoding = "gbk"
            for line in resp.text.splitlines():
                if "~" not in line:
                    continue
                parts = line.split("~")
                if len(parts) > 33:
                    sym = normalize_symbol(parts[2])
                    if not sym:
                        continue
                    try:
                        px = float(parts[3]) if parts[3] else None
                    except ValueError:
                        px = None
                    try:
                        pct = float(parts[32]) if parts[32] else None
                    except ValueError:
                        pct = None
                    out[sym] = {
                        "name": parts[1].strip(),
                        "close": px,
                        "pct_chg": pct,
                    }
        except Exception as exc:  # noqa: BLE001
            logger.debug("tencent batch quote enrichment skipped: %s", exc)
        finally:
            sess.close()
    if out:
        return out

    from backtest.loaders import eastmoney_client

    secids: list[str] = []
    for sym in symbols:
        if not sym or "." not in sym:
            continue
        code, mkt = sym.split(".", 1)
        prefix = "1" if mkt == "SH" else "0"
        secids.append(f"{prefix}.{code}")
    if not secids:
        return {}
    payload = eastmoney_client.get_json(
        _EM_ULIST_URL,
        params={
            "fltt": "2",
            "invt": "2",
            "fields": "f12,f14,f2,f3",
            "secids": ",".join(secids),
        },
    )
    diff = ((payload or {}).get("data") or {}).get("diff") or []
    for item in diff:
        if not isinstance(item, dict):
            continue
        sym = normalize_symbol(item.get("f12"))
        if not sym:
            continue
        px = item.get("f2")
        pct = item.get("f3")
        out[sym] = {
            "name": str(item.get("f14") or "").strip(),
            "close": float(px) if isinstance(px, (int, float)) else None,
            "pct_chg": float(pct) if isinstance(pct, (int, float)) else None,
        }
    return out


def fetch_live_hot_rank() -> tuple[list[dict[str, Any]], str]:
    """Fetch and merge ``(rows, source_used)`` for Top-100 A-share popularity stocks."""
    from src.data.dragon_tiger import normalize_symbol

    em_rows: list[dict[str, Any]] = []
    ak_rows: list[dict[str, Any]] = []
    em_err: Exception | None = None

    try:
        em_rows = _fetch_emappdata_top100()
    except Exception as exc:  # noqa: BLE001
        em_err = exc
        logger.warning("emappdata hot_rank fetch failed: %s", exc)

    if em_rows:
        syms = [normalize_symbol(r.get("sc")) for r in em_rows if normalize_symbol(r.get("sc"))]
        quotes: dict[str, dict[str, Any]] = {}
        try:
            quotes = _enrich_quotes_eastmoney(syms)
        except Exception as exc:  # noqa: BLE001
            logger.debug("eastmoney ulist quote enrichment skipped: %s", exc)

        if not quotes:
            try:
                ak_rows = _fetch_akshare_top100()
            except Exception as exc:  # noqa: BLE001
                logger.debug("akshare quote enrichment skipped: %s", exc)
            quotes = {
                normalize_symbol(r.get("代码")): {
                    "name": str(r.get("股票名称") or "").strip(),
                    "close": r.get("最新价"),
                    "pct_chg": r.get("涨跌幅"),
                }
                for r in ak_rows
                if normalize_symbol(r.get("代码"))
            }

        merged: list[dict[str, Any]] = []
        for r in em_rows:
            sym = normalize_symbol(r.get("sc"))
            q = quotes.get(sym, {})
            merged.append(
                {
                    "symbol": sym,
                    "rank": r.get("rk"),
                    "rank_change": r.get("hisRc", r.get("rc", 0)),
                    "name": q.get("name", ""),
                    "close": q.get("close"),
                    "pct_chg": q.get("pct_chg"),
                }
            )
        return merged, ("eastmoney" if quotes else "eastmoney_rank_only")

    try:
        ak_rows = _fetch_akshare_top100()
    except Exception as exc:  # noqa: BLE001
        if em_err is not None:
            raise RuntimeError(
                f"hot_rank failed on both providers: eastmoney={em_err}; akshare={exc}"
            ) from exc
    if ak_rows:
        return ak_rows, "akshare"
    return [], ""


def daily(
    *,
    end: str | None = None,
    refresh: bool = False,
    deadline_s: float = 120.0,
) -> Any:
    """Capture and persist today's settled Top-100 popularity leaderboard."""
    from src.data import hot_rank, hub
    from src.data.ingest import IngestReport, note, progress

    del deadline_s
    report = IngestReport(dataset=hot_rank.DATASET)
    as_of_res = hub.resolve_as_of()
    settled_iso = str(as_of_res.date)[:10]

    if end and str(end)[:10] != settled_iso:
        report.start = str(end)[:10]
        report.end = str(end)[:10]
        report.notes.append(
            f"人气热榜仅支持写入当前最新已结算交易日（{settled_iso}），拒绝回写历史日期 {str(end)[:10]} 以防未来信息污染"
        )
        return report

    report.start = settled_iso
    report.end = settled_iso

    if not refresh:
        existing = hot_rank.load_hot_rank_from_lake(start=settled_iso, end=settled_iso)
        if not existing.empty and len(existing) >= 50:
            report.notes.append(f"{settled_iso} 人气热榜已入湖（{len(existing)} 行），无需重复抓取")
            return report

    progress(0.3, f"抓取全市场个股人气热榜 Top-100（结算日 {settled_iso}）")
    raw_rows, src_used = fetch_live_hot_rank()
    if not raw_rows:
        report.skipped = 1
        report.notes.append("人气热榜接口返回为空")
        return report

    frame = hot_rank.build_hot_rank_frame(raw_rows, trade_date=settled_iso, source=src_used)
    if frame.empty:
        report.skipped = 1
        report.notes.append("有效人气热榜记录为空")
        return report

    progress(0.85, f"写入 hot_rank（{len(frame)} 只热门股）")
    hot_rank.save_hot_rank(frame)

    report.rows = int(len(frame))
    report.sessions = 1
    report.symbols = int(frame["symbol"].nunique())
    report.source = src_used

    top3 = ", ".join(
        f"#{int(r['rank'])}{r['name'] or r['symbol']}"
        for r in frame.head(3).to_dict(orient="records")
    )
    report.notes.append(f"{settled_iso} 热榜前三：{top3}")
    note(f"hot_rank 入湖 {report.rows} 行（{settled_iso}）")
    progress(1.0, "个股人气热榜快照已同步")
    return report
