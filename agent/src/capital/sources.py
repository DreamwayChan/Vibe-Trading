"""External data adapters for the capital-flow monitor.

Every adapter is network-bound and cached on disk under
``~/.vibe-trading/capital/cache/`` so a rebuild only fetches what is missing:

===============  =====================================================  ==========
source           endpoint                                              cache TTL
===============  =====================================================  ==========
SSE ETF shares   query.sse.com.cn (per trading day)                     settled days: forever
SZSE ETF shares  fund.szse.cn (date range, via akshare)                settled days: forever
fund NAV         fund.eastmoney.com/pingzhongdata/<code>.js            6 hours
index close      sina (via akshare)                                     30 minutes
CSI weights      csindex.com.cn (via akshare)                          7 days
constituent mcap push2.eastmoney.com (ulist, 50 codes per call)         6 hours
===============  =====================================================  ==========

Adapters raise :class:`CapitalSourceError` on failure; callers decide whether a
miss is fatal (index / market cap) or degradable (one missing fund).
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import requests

from src.capital.universe import INDEX_LABEL, INDEX_SINA_SYMBOL

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
# Separate (connect, read) timeouts so multi-IP CDN hosts fail fast on dead IPs
# instead of stalling 15s × N_IPs × _RETRIES (~3–5 minutes on a cold build).
_HTTP_TIMEOUT: tuple[float, float] = (4.0, 10.0)
_RETRIES = 3
_BACKOFF_S = 0.4

# Cache freshness (seconds).
_TTL_RECENT_SHARES = 20 * 60
# An empty share snapshot is a *publish gap*, not a settled fact: the SSE query
# answers 200 with zero rows until the evening update, and the SZSE workbook
# silently omits a day it has not published yet. Such an answer may only be
# reused briefly, and is retried a bounded number of times before being accepted
# as a real gap (a genuine holiday / a day before the fund list existed).
_TTL_EMPTY_SHARES = 20 * 60
_MAX_EMPTY_ATTEMPTS = 8
# Empty files on the latest few sessions are a publish lag, not a holiday.
# Those days stay retryable; only an older empty is allowed to go quiet.
_RECENT_SHARE_SESSIONS = 3
_TTL_NAV = 6 * 3600
_TTL_INDEX = 30 * 60
_TTL_MCAP = 6 * 3600
_TTL_WEIGHTS = 7 * 24 * 3600
# SZSE ShowReport silently returns an empty workbook when txtEnd - txtStart > 6 months.
_SZSE_MAX_SPAN_DAYS = 150

_SSE_SHARES_URL = "https://query.sse.com.cn/commonQuery.do"
_SSE_SHARES_SQL = "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L"
_EM_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_EM_UT = "bd1d9ddb04089700cf9c27f6f7426281"
_FUND_JS_URL = "https://fund.eastmoney.com/pingzhongdata/{code}.js"
_FUND_JS_URLS = (
    "https://fund.eastmoney.com/pingzhongdata/{code}.js",
    "http://fund.eastmoney.com/pingzhongdata/{code}.js",
)
_SINA_NAV_URL = "https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/CaihuiFundInfoService.getNav"
_EM_LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz"

# Per-host minimum request spacing (seconds) to avoid triggering Eastmoney / SSE WAF bans.
_HOST_MIN_INTERVALS: dict[str, float] = {
    "fund.eastmoney.com": 0.12,
    "api.fund.eastmoney.com": 0.12,
    "push2.eastmoney.com": 0.20,
    "push2delay.eastmoney.com": 0.20,
    "query.sse.com.cn": 0.12,
    "stock.finance.sina.com.cn": 0.10,
}

# The SSE feed reports shares in 万份.
_SSE_SHARE_UNIT = 10_000.0


class CapitalSourceError(RuntimeError):
    """Raised when a data source cannot be reached or parsed."""


class PartialSseSharesError(CapitalSourceError):
    """Raised when SSE live fetch fails for one or more days while other days remain usable."""

    def __init__(
        self,
        message: str,
        partial: dict[str, dict[str, float]],
        failed_days: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.partial = dict(partial)
        self.failed_days = list(failed_days or [])


class PartialSzseSharesError(CapitalSourceError):
    """Raised when SZSE live fetch fails for pending days while cached days exist."""

    def __init__(self, message: str, partial: dict[str, dict[str, float]]) -> None:
        super().__init__(message)
        self.partial = dict(partial)


# ---------------------------------------------------------------------------
# cache helpers
# ---------------------------------------------------------------------------

_cache_lock = threading.Lock()


def cache_root() -> Path:
    """``~/.vibe-trading/capital/cache`` (created on demand)."""
    path = Path.home() / ".vibe-trading" / "capital" / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_path(kind: str, name: str) -> Path:
    folder = cache_root() / kind
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{name}.json"


def _read_cache(path: Path, ttl: float | None) -> Any | None:
    """Return cached payload when it is younger than ``ttl`` seconds."""
    try:
        if not path.exists():
            return None
        if ttl is not None:
            age = time.time() - path.stat().st_mtime
            if age > ttl:
                return None
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return payload.get("data") if isinstance(payload, dict) else None
    except (OSError, ValueError):
        return None


def _write_cache(path: Path, data: Any) -> None:
    """Atomically persist ``data`` (best effort — never fails the request)."""
    try:
        payload = {"saved_at": datetime.now(timezone.utc).isoformat(), "data": data}
        with _cache_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    except OSError as exc:  # pragma: no cover - disk issues are environmental
        logger.debug("capital cache write failed for %s: %s", path, exc)


def _read_payload(path: Path) -> dict[str, Any] | None:
    """Raw cache envelope (``saved_at`` / ``data`` / ``attempts``)."""
    try:
        if not path.exists():
            return None
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _cache_age(path: Path) -> float:
    """Seconds since the cache file was written (``inf`` when unreadable)."""
    try:
        return max(0.0, time.time() - path.stat().st_mtime)
    except OSError:
        return float("inf")


def _recent_share_days(today: str | None = None) -> frozenset[str]:
    """Today and the previous few weekdays, whose empty files must stay retryable.

    A holiday or a day before the fund list existed can stay empty forever.
    The latest sessions cannot: the bourse often publishes them the next
    morning, and freezing the empty answer is what hid a real trading day.
    Weekdays are enough here — a holiday inside the window just gets a few
    extra retries, which is cheaper than loading the trading calendar on
    every cache check.
    """
    today = _dashed(today or _today())
    try:
        anchor = datetime.strptime(today, "%Y-%m-%d").date()
    except ValueError:
        return frozenset()
    recent: list[str] = []
    cur = anchor
    while len(recent) < _RECENT_SHARE_SESSIONS:
        if cur.weekday() < 5:
            recent.append(cur.isoformat())
        cur -= timedelta(days=1)
    return frozenset(recent)


def _is_recent_share_day(day: str) -> bool:
    return _dashed(day) in _recent_share_days()


def _load_share_snapshot(
    path: Path,
    settled: bool,
    *,
    recent: bool = False,
    refresh: bool = False,
) -> dict[str, float] | None:
    """Per-day share snapshot from cache, or ``None`` when it must be refetched.

    A **non-empty** snapshot is final once the session is settled — the bourse
    never revises it. Same-day non-empty snapshots expire after
    ``_TTL_RECENT_SHARES`` (or immediately on explicit ``refresh``).

    An **empty** snapshot means we asked before the day's file was published.
    Empties are re-asked after ``_TTL_EMPTY_SHARES`` (or immediately on
    explicit ``refresh`` for recent/unsettled sessions). Older days stop after
    ``_MAX_EMPTY_ATTEMPTS`` so a genuine gap is not polled forever.
    """
    payload = _read_payload(path)
    if payload is None:
        return None
    data = payload.get("data")
    age = _cache_age(path)
    if isinstance(data, dict) and data:
        if settled:
            return {str(k): float(v) for k, v in data.items()}
        if refresh or age > _TTL_RECENT_SHARES:
            return None
        return {str(k): float(v) for k, v in data.items()}

    attempts = int(payload.get("attempts") or 1)
    if not settled or recent:
        if refresh:
            return None
        # Same-day, or one of the latest sessions: always retryable after the short TTL.
        return {} if age <= _TTL_EMPTY_SHARES else None
    if attempts >= _MAX_EMPTY_ATTEMPTS:
        return {}
    if refresh:
        return None
    if age <= _TTL_EMPTY_SHARES:
        return {}
    return None


def _write_share_snapshot(path: Path, data: dict[str, float], attempts: int = 1) -> None:
    """Persist a share snapshot together with its attempt counter."""
    try:
        payload = {
            "saved_at": datetime.now(timezone.utc).isoformat(),
            "data": data,
            "attempts": int(attempts),
        }
        with _cache_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
    except OSError as exc:  # pragma: no cover - disk issues are environmental
        logger.debug("capital cache write failed for %s: %s", path, exc)


class _HostGate:
    """Process-local minimum spacing per host so parallel workers do not trigger WAF bans."""

    def __init__(self) -> None:
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def wait(self, url: str) -> None:
        host = urllib.parse.urlsplit(url).hostname or ""
        min_interval = _HOST_MIN_INTERVALS.get(host, 0.0)
        if min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            last = self._last.get(host)
            fire_at = now if (last is None or now >= last + min_interval) else (last + min_interval)
            self._last[host] = fire_at
        sleep_for = fire_at - time.monotonic()
        if sleep_for > 0:
            time.sleep(sleep_for)


_HOST_GATE = _HostGate()
_thread_local = threading.local()


def _has_system_proxy() -> bool:
    try:
        return bool(urllib.request.getproxies())
    except Exception:  # noqa: BLE001
        return False


def _http_session(*, trust_env: bool = True) -> requests.Session:
    attr = "session" if trust_env else "direct_session"
    session = getattr(_thread_local, attr, None)
    if session is None:
        session = requests.Session()
        session.trust_env = trust_env
        if not trust_env:
            session.proxies = {}
        setattr(_thread_local, attr, session)
    return session


def _reset_http_session(*, trust_env: bool | None = None) -> None:
    attrs = ("session", "direct_session") if trust_env is None else (("session",) if trust_env else ("direct_session",))
    for attr in attrs:
        session = getattr(_thread_local, attr, None)
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
            setattr(_thread_local, attr, None)


def _get(url: str, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> requests.Response:
    """GET with per-host throttling, retries, and automatic direct-bypass on proxy failure."""
    last: Exception | None = None
    merged = {"User-Agent": _UA}
    if headers:
        merged.update(headers)
    has_proxy = _has_system_proxy()
    for attempt in range(_RETRIES):
        # When a system proxy is configured and primary attempts fail (e.g. dead
        # proxy node / tunnel reset), use the final retry to connect directly.
        trust_env = not (has_proxy and attempt == _RETRIES - 1 and _RETRIES >= 2)
        try:
            _HOST_GATE.wait(url)
            resp = _http_session(trust_env=trust_env).get(url, params=params, headers=merged, timeout=_HTTP_TIMEOUT)
            if resp.status_code >= 500:
                raise CapitalSourceError(f"HTTP {resp.status_code} from {url}")
            resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001 - normalised below
            last = exc
            _reset_http_session(trust_env=trust_env)
            if attempt < _RETRIES - 1:
                time.sleep(_BACKOFF_S * (attempt + 1))
    raise CapitalSourceError(f"{url} unavailable: {last}") from last


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _compact(day: str) -> str:
    return day.replace("-", "")


def _dashed(day: str) -> str:
    day = _compact(day)
    return f"{day[:4]}-{day[4:6]}-{day[6:8]}"


# ---------------------------------------------------------------------------
# exchange-published ETF shares
# ---------------------------------------------------------------------------


def sse_etf_shares(day: str, *, refresh: bool = False) -> dict[str, float]:
    """Shares outstanding (份) for every SSE-listed ETF on ``day``.

    Args:
        day: ``YYYY-MM-DD`` or ``YYYYMMDD``. Settled (past) days are cached
            permanently; the newest day is cached for 20 minutes.
        refresh: Bypass short-lived empty / same-day cache TTLs.
    """
    day = _dashed(day)
    path = _cache_path("shares", f"sse_{_compact(day)}")
    settled = day < _today()
    cached = _load_share_snapshot(
        path,
        settled,
        recent=_is_recent_share_day(day),
        refresh=refresh,
    )
    if cached is not None:
        return cached

    params = {
        "isPagination": "true",
        "pageHelp.pageSize": "10000",
        "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1",
        "pageHelp.cacheSize": "1",
        "pageHelp.endPage": "1",
        "sqlId": _SSE_SHARES_SQL,
        "STAT_DATE": day,
    }
    try:
        resp = _get(_SSE_SHARES_URL, params=params, headers={"Referer": "https://www.sse.com.cn/"})
        rows = (resp.json() or {}).get("result") or []
    except (ValueError, AttributeError) as exc:
        raise CapitalSourceError(f"SSE shares parse failed for {day}: {exc}") from exc

    out: dict[str, float] = {}
    for row in rows:
        code = str(row.get("SEC_CODE") or "").strip()
        try:
            shares = float(row.get("TOT_VOL"))
        except (TypeError, ValueError):
            continue
        if not code or not math.isfinite(shares) or shares <= 0:
            continue
        out[code] = shares * _SSE_SHARE_UNIT

    # A successful empty answer (weekend/holiday before the fund list existed)
    # is cached so the window rebuild does not re-ask for it every time — but
    # only with a bounded number of retries, so a same-day publish lag heals
    # instead of freezing the day (see ``_load_share_snapshot``). A failed
    # request never reaches this point.
    previous = _read_payload(path) or {}
    attempts = int(previous.get("attempts") or 0) + 1
    _write_share_snapshot(path, out, attempts)
    return out


def _szse_pending_spans(pending: Iterable[str]) -> list[list[str]]:
    """Group sorted ``YYYY-MM-DD`` dates into spans no wider than ``_SZSE_MAX_SPAN_DAYS``."""
    ordered = sorted({_dashed(d) for d in pending})
    if not ordered:
        return []
    spans: list[list[str]] = []
    current: list[str] = [ordered[0]]
    anchor = datetime.strptime(ordered[0], "%Y-%m-%d").date()
    for day in ordered[1:]:
        cur_date = datetime.strptime(day, "%Y-%m-%d").date()
        if (cur_date - anchor).days > _SZSE_MAX_SPAN_DAYS:
            spans.append(current)
            current = [day]
            anchor = cur_date
        else:
            current.append(day)
    spans.append(current)
    return spans


def szse_etf_shares(start: str, end: str, *, refresh: bool = False) -> dict[str, dict[str, float]]:
    """Shares outstanding for SZSE-listed ETFs in ``[start, end]``.

    Returns ``{day: {code: shares}}``. The bourse publishes the range as one
    xlsx workbook (max 6 months per query), so results are fanned out into the
    same per-day cache layout the SSE adapter uses. When the live fetch fails
    for recent pending days while older settled days are already cached, a
    :class:`PartialSzseSharesError` carries ``resolved`` so callers keep the
    historical tape intact.
    """
    start, end = _dashed(start), _dashed(end)
    dates = _trading_day_span(start, end)
    if not dates:
        return {}

    resolved: dict[str, dict[str, float]] = {}
    pending: list[str] = []
    for day in dates:
        path = _cache_path("shares", f"szse_{_compact(day)}")
        cached = _load_share_snapshot(
            path,
            day < _today(),
            recent=_is_recent_share_day(day),
            refresh=refresh,
        )
        if cached is None:
            pending.append(day)
        else:
            resolved[day] = cached
    if not pending:
        return resolved

    try:
        import akshare as ak
    except Exception as exc:  # noqa: BLE001
        if resolved:
            raise PartialSzseSharesError(f"SZSE shares unavailable: {exc}", resolved) from exc
        raise CapitalSourceError(f"SZSE shares unavailable: {exc}") from exc

    for span in _szse_pending_spans(pending):
        frame = None
        last_exc: Exception | None = None
        for attempt in range(_RETRIES):
            try:
                frame = ak.fund_scale_daily_szse(
                    start_date=_compact(span[0]),
                    end_date=_compact(span[-1]),
                    symbol="ETF",
                )
                last_exc = None
                break
            except Exception as exc:  # noqa: BLE001 - akshare raises many types
                last_exc = exc
                if attempt < _RETRIES - 1:
                    time.sleep(_BACKOFF_S * (attempt + 1))
        if last_exc is not None:
            msg = f"SZSE shares unavailable: {last_exc}"
            if any(v for v in resolved.values()):
                raise PartialSzseSharesError(msg, resolved) from last_exc
            raise CapitalSourceError(msg) from last_exc

        parsed_by_day: dict[str, dict[str, float]] = {}
        if frame is not None and not getattr(frame, "empty", True):
            if "日期" not in frame.columns or "基金份额" not in frame.columns:
                msg = "SZSE shares payload missing expected columns"
                if any(v for v in resolved.values()):
                    raise PartialSzseSharesError(msg, resolved)
                raise CapitalSourceError(msg)
            work = frame.copy()
            work["日期"] = work["日期"].astype(str).str.slice(0, 10)
            for day, group in work.groupby("日期"):
                parsed: dict[str, float] = {}
                for code, shares in zip(group["基金代码"], group["基金份额"]):
                    try:
                        value = float(shares)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(value) and value > 0:
                        parsed[str(code).zfill(6)] = value
                parsed_by_day[_dashed(day)] = parsed

        for day in span:
            data = parsed_by_day.get(day, {})
            resolved[day] = data
            # Empty but successful answers are cached too (holidays inside the span,
            # or a day the workbook has not published yet); the retry counter keeps
            # a publish lag retryable while a genuine gap stops being re-asked.
            path = _cache_path("shares", f"szse_{_compact(day)}")
            previous = _read_payload(path) or {}
            attempts = int(previous.get("attempts") or 0) + 1
            _write_share_snapshot(path, data, attempts)
    return resolved


def prefetch_sse_shares(
    days: Iterable[str],
    workers: int = 4,
    *,
    refresh: bool = False,
) -> dict[str, dict[str, float]]:
    """Fetch SSE shares for many days concurrently.

    When one or more days fail on the network, raises :class:`PartialSseSharesError`
    carrying ``partial`` (cached/succeeded days mapped, failed days ``{}``) so
    callers can still render available sessions while surfacing the SSE error.
    """
    unique = sorted({_dashed(d) for d in days})
    out: dict[str, dict[str, float]] = {}
    if not unique:
        return out

    def _fetch_day(day: str) -> dict[str, float]:
        if refresh:
            return sse_etf_shares(day, refresh=True)
        return sse_etf_shares(day)

    failed: dict[str, CapitalSourceError] = {}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        futures = {pool.submit(_fetch_day, day): day for day in unique}
        for fut in as_completed(futures):
            day = futures[fut]
            try:
                out[day] = fut.result()
            except CapitalSourceError as exc:
                logger.warning("SSE shares missing for %s: %s", day, exc)
                out[day] = {}
                failed[day] = exc

    if failed:
        failed_days = sorted(failed)
        sample_err = failed[failed_days[-1]]
        preview = ", ".join(failed_days[-3:])
        if len(failed_days) > 3:
            preview = f"{len(failed_days)} 个交易日（含 {preview}）"
        raise PartialSseSharesError(
            f"{preview} 请求失败（{sample_err}）",
            out,
            failed_days=failed_days,
        )
    return out


# ---------------------------------------------------------------------------
# fund NAV
# ---------------------------------------------------------------------------

_JS_NAME_RE = re.compile(r'fS_name\s*=\s*"([^"]*)"')
_JS_NAV_RE = re.compile(r"Data_netWorthTrend\s*=\s*(\[.*?\]);", re.S)


def _parse_em_nav_bundle(code: str, text: str) -> tuple[str, dict[str, float]]:
    """Extract ``(fund_name, {date: nav})`` from an Eastmoney ``pingzhongdata`` JS response."""
    match = _JS_NAV_RE.search(text or "")
    if not match:
        raise CapitalSourceError(f"no NAV series for fund {code}")
    try:
        rows = json.loads(match.group(1))
    except ValueError as exc:
        raise CapitalSourceError(f"NAV series for {code} is not valid JSON: {exc}") from exc

    series: dict[str, float] = {}
    for item in rows:
        try:
            stamp = int(item["x"]) / 1000.0
            value = float(item["y"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0:
            continue
        series[datetime.fromtimestamp(stamp).strftime("%Y-%m-%d")] = value

    if not series:
        raise CapitalSourceError(f"empty NAV series for fund {code}")

    name_match = _JS_NAME_RE.search(text or "")
    return (name_match.group(1) if name_match else ""), series


def _fetch_sina_nav_series(code: str) -> dict[str, float]:
    """Secondary NAV source (Sina Finance JSON) used when Eastmoney WAF blocks ``pingzhongdata``."""
    resp = _get(
        _SINA_NAV_URL,
        params={"symbol": str(code), "page": "1", "num": "550"},
        headers={"Referer": "https://finance.sina.com.cn/"},
    )
    try:
        payload = resp.json() or {}
    except (ValueError, AttributeError) as exc:
        raise CapitalSourceError(f"Sina NAV parse failed for {code}: {exc}") from exc

    rows = (((payload.get("result") or {}).get("data") or {}).get("data")) or []
    series: dict[str, float] = {}
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            day = str(item.get("fbrq") or "")[:10]
            try:
                value = float(item.get("jjjz"))
            except (TypeError, ValueError):
                continue
            if len(day) == 10 and math.isfinite(value) and value > 0:
                series[day] = value
    if not series:
        raise CapitalSourceError(f"no Sina NAV series for fund {code}")
    return series


def _fetch_em_lsjz_series(code: str) -> dict[str, float]:
    """Tertiary NAV source (Eastmoney ``f10/lsjz`` JSON) for recent sessions."""
    resp = _get(
        _EM_LSJZ_URL,
        params={"fundCode": str(code), "pageIndex": "1", "pageSize": "60"},
        headers={"Referer": "https://fundf10.eastmoney.com/"},
    )
    try:
        payload = resp.json() or {}
    except (ValueError, AttributeError) as exc:
        raise CapitalSourceError(f"Eastmoney lsjz parse failed for {code}: {exc}") from exc

    rows = ((payload.get("Data") or {}).get("LSJZList")) or []
    series: dict[str, float] = {}
    if isinstance(rows, list):
        for item in rows:
            if not isinstance(item, dict):
                continue
            day = str(item.get("FSRQ") or "")[:10]
            try:
                value = float(item.get("DWJZ"))
            except (TypeError, ValueError):
                continue
            if len(day) == 10 and math.isfinite(value) and value > 0:
                series[day] = value
    if not series:
        raise CapitalSourceError(f"no lsjz NAV series for fund {code}")
    return series


def fund_nav_history(code: str, *, refresh: bool = False) -> dict[str, float]:
    """Daily unit NAV (单位净值) for one fund, keyed by ``YYYY-MM-DD``.

    Primary source: 天天基金 ``pingzhongdata`` JS bundle (full history).
    Fallbacks when Eastmoney rate-limits or returns a WAF challenge page:
    1. Sina Finance ``CaihuiFundInfoService.getNav`` (independent provider, ~550 days)
    2. Eastmoney ``api.fund.eastmoney.com/f10/lsjz`` (recent 60 days)
    3. Expired on-disk ``cache/nav/{code}.json`` so a transient block never
       wipes out the entire 14-fund universe.
    """
    path = _cache_path("nav", str(code))
    if not refresh:
        cached = _read_cache(path, _TTL_NAV)
        if isinstance(cached, dict) and cached.get("series"):
            return {str(k): float(v) for k, v in cached["series"].items()}

    stale = _read_cache(path, None)
    last_error: CapitalSourceError | None = None

    for template in _FUND_JS_URLS:
        try:
            resp = _get(template.format(code=code))
            name, series = _parse_em_nav_bundle(str(code), resp.text)
            _write_cache(path, {"code": str(code), "name": name, "series": series})
            return series
        except CapitalSourceError as exc:
            last_error = exc
            continue

    # Primary JS bundle failed or returned a WAF/empty body — try independent JSON feeds
    # and merge onto any cached historical base so long windows remain intact.
    base_series: dict[str, float] = {}
    cached_name = ""
    if isinstance(stale, dict):
        cached_name = str(stale.get("name") or "")
        if isinstance(stale.get("series"), dict):
            for k, v in stale["series"].items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(fv) and fv > 0:
                    base_series[str(k)] = fv

    for fallback_fn in (_fetch_sina_nav_series, _fetch_em_lsjz_series):
        try:
            recent_series = fallback_fn(str(code))
            merged = dict(base_series)
            merged.update(recent_series)
            _write_cache(path, {"code": str(code), "name": cached_name, "series": merged})
            return merged
        except CapitalSourceError as exc:
            if last_error is None:
                last_error = exc
            continue

    if base_series:
        # Serve an expired on-disk series rather than dropping the fund entirely.
        logger.warning("NAV fetch failed for %s (%s); reusing cached series", code, last_error)
        return base_series

    assert last_error is not None
    raise last_error


def fund_name(code: str) -> str:
    """Full fund name (empty string when unknown)."""
    cached = _read_cache(_cache_path("nav", str(code)), None)
    if isinstance(cached, dict) and cached.get("name"):
        return str(cached["name"])
    return ""


def prefetch_nav(
    codes: Iterable[str],
    workers: int = 4,
    *,
    refresh: bool = False,
) -> dict[str, dict[str, float]]:
    """NAV history for many funds, concurrently."""
    out: dict[str, dict[str, float]] = {}
    unique = [str(c) for c in dict.fromkeys(codes)]
    if not unique:
        return out

    def _fetch_code(code: str) -> dict[str, float]:
        if refresh:
            return fund_nav_history(code, refresh=True)
        return fund_nav_history(code)

    with ThreadPoolExecutor(max_workers=max(1, min(workers, 8))) as pool:
        futures = {pool.submit(_fetch_code, code): code for code in unique}
        for fut in as_completed(futures):
            code = futures[fut]
            try:
                out[code] = fut.result()
            except CapitalSourceError as exc:
                logger.warning("NAV missing for %s: %s", code, exc)
                out[code] = {}
    return out


# ---------------------------------------------------------------------------
# index level
# ---------------------------------------------------------------------------


def index_close_history(symbol: str = INDEX_SINA_SYMBOL, *, refresh: bool = False) -> dict[str, float]:
    """Daily close of the benchmark index, keyed by ``YYYY-MM-DD``."""
    path = _cache_path("index", _compact(symbol if symbol.isalnum() else "index"))
    if not refresh:
        cached = _read_cache(path, _TTL_INDEX)
        if isinstance(cached, dict) and cached:
            return {str(k): float(v) for k, v in cached.items()}

    try:
        import akshare as ak

        frame = ak.stock_zh_index_daily(symbol=symbol)
    except Exception as exc:  # noqa: BLE001
        stale = _read_cache(path, None)
        if isinstance(stale, dict) and stale:
            logger.warning("index history unavailable for %s (%s); reusing cached series", symbol, exc)
            return {str(k): float(v) for k, v in stale.items()}
        raise CapitalSourceError(f"index history unavailable for {symbol}: {exc}") from exc

    if frame is None or getattr(frame, "empty", True):
        stale = _read_cache(path, None)
        if isinstance(stale, dict) and stale:
            return {str(k): float(v) for k, v in stale.items()}
        raise CapitalSourceError(f"index history empty for {symbol}")

    series: dict[str, float] = {}
    for day, close in zip(frame["date"], frame["close"]):
        try:
            value = float(close)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            series[str(day)[:10]] = value
    if not series:
        raise CapitalSourceError(f"index history unparseable for {symbol}")
    _write_cache(path, series)
    return series


# ---------------------------------------------------------------------------
# CSI 300 free-float market cap
# ---------------------------------------------------------------------------


def csi_weights(index_code: str = "000300", *, refresh: bool = False) -> tuple[str, dict[str, float]]:
    """Official constituent weights (percent) and the weight-file date."""
    path = _cache_path("weights", f"csindex_{index_code}")
    if not refresh:
        cached = _read_cache(path, _TTL_WEIGHTS)
        if isinstance(cached, dict) and cached.get("weights"):
            return str(cached.get("date") or ""), {str(k): float(v) for k, v in cached["weights"].items()}

    try:
        import akshare as ak

        frame = ak.index_stock_cons_weight_csindex(symbol=index_code)
    except Exception as exc:  # noqa: BLE001
        stale = _read_cache(path, None)
        if isinstance(stale, dict) and stale.get("weights"):
            logger.warning("CSI weights unavailable (%s); reusing cached weights", exc)
            return str(stale.get("date") or ""), {str(k): float(v) for k, v in stale["weights"].items()}
        raise CapitalSourceError(f"CSI weights unavailable: {exc}") from exc

    if frame is None or getattr(frame, "empty", True):
        stale = _read_cache(path, None)
        if isinstance(stale, dict) and stale.get("weights"):
            return str(stale.get("date") or ""), {str(k): float(v) for k, v in stale["weights"].items()}
        raise CapitalSourceError("CSI weights payload is empty")

    weights: dict[str, float] = {}
    weights_date = ""
    for code, weight, as_of in zip(frame["成分券代码"], frame["权重"], frame["日期"]):
        try:
            value = float(weight)
        except (TypeError, ValueError):
            continue
        code = str(code).zfill(6)
        if math.isfinite(value) and value > 0:
            weights[code] = value
    if not weights:
        raise CapitalSourceError("CSI weights payload has no usable rows")
    try:
        weights_date = str(frame["日期"].iloc[0])[:10]
    except Exception:  # noqa: BLE001 - date column shape varies by provider
        weights_date = ""

    _write_cache(path, {"date": weights_date, "weights": weights})
    return weights_date, weights


def _em_secid(code: str) -> str:
    return ("1." if code.startswith(("5", "6", "9")) else "0.") + code


def constituent_market_caps(codes: Iterable[str]) -> dict[str, dict[str, float]]:
    """Live ``{code: {"total": 总市值, "float": 流通市值}}`` from Eastmoney.

    Chunks of 50 symbols are fetched concurrently so a 300-constituent snapshot
    completes in one network RTT instead of six sequential rounds.
    """
    unique = [str(c).zfill(6) for c in dict.fromkeys(codes)]
    if not unique:
        return {}
    chunks = [unique[start : start + 50] for start in range(0, len(unique), 50)]
    hosts = ("https://push2.eastmoney.com", "https://push2delay.eastmoney.com")

    def _fetch_chunk(chunk: list[str]) -> dict[str, dict[str, float]]:
        params = {
            "fltt": 2,
            "invt": 2,
            "fields": "f12,f14,f20,f21",
            "secids": ",".join(_em_secid(c) for c in chunk),
            "ut": _EM_UT,
        }
        rows: list[dict[str, Any]] = []
        last_error: Exception | None = None
        for host in hosts:
            try:
                resp = _get(
                    f"{host}/api/qt/ulist.np/get",
                    params=params,
                    headers={"Referer": "https://quote.eastmoney.com/"},
                )
                rows = ((resp.json() or {}).get("data") or {}).get("diff") or []
                if rows:
                    break
            except (CapitalSourceError, ValueError) as exc:
                last_error = exc
                continue
        if not rows:
            raise CapitalSourceError(f"constituent market caps unavailable: {last_error}")
        parsed: dict[str, dict[str, float]] = {}
        for row in rows:
            code = str(row.get("f12") or "").zfill(6)
            total = _num(row.get("f20"))
            free = _num(row.get("f21"))
            if code and (total or free):
                parsed[code] = {"total": total or 0.0, "float": free or total or 0.0}
        return parsed

    out: dict[str, dict[str, float]] = {}
    with ThreadPoolExecutor(max_workers=min(3, len(chunks))) as pool:
        futures = [pool.submit(_fetch_chunk, chunk) for chunk in chunks]
        for fut in as_completed(futures):
            out.update(fut.result())
    return out


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def csi300_market_cap(index_close: float, *, refresh: bool = False) -> dict[str, Any]:
    """Estimate the CSI 300 free-float market cap and its per-index-point value.

    Two measurements are taken from the same constituent snapshot:

    * ``circ_mv`` — Σ 流通市值 of all 300 constituents. This is the direct,
      user-facing definition ("ETF 规模 / 沪深300 流通市值").
    * ``weight_implied`` — median of ``流通市值_i / 权重_i``. Because the
      official weights are free-float weights, dividing any constituent's
      market cap by its weight recovers the index's total adjusted market cap;
      the median is robust to individual stocks whose 流通市值 overstates the
      CSI 自由流通市值 (large controlling shareholders).
    """
    path = _cache_path("mcap", "csi300")
    if not refresh:
        cached = _read_cache(path, _TTL_MCAP)
        if isinstance(cached, dict) and cached.get("total_circ_mv") and index_close > 0:
            cached = dict(cached)
            cached["per_point"] = float(cached["total"]) / index_close if cached.get("total") else None
            return cached

    try:
        return _fetch_csi300_market_cap(index_close, path)
    except CapitalSourceError as exc:
        # The share tape does not need a fresh denominator. An expired snapshot
        # still prices OI; the page warns that the level may be a session behind.
        stale = _read_cache(path, None)
        if isinstance(stale, dict) and stale.get("total_circ_mv") and index_close > 0:
            logger.warning("CSI 300 market cap unavailable (%s); reusing snapshot %s", exc, stale.get("as_of"))
            stale = dict(stale)
            stale["stale"] = True
            stale["per_point"] = float(stale["total"]) / index_close if stale.get("total") else None
            return stale
        raise


def _fetch_csi300_market_cap(index_close: float, path: Path) -> dict[str, Any]:
    """Live constituent snapshot. Raises ``CapitalSourceError`` on failure."""
    weights_date, weights = csi_weights()
    caps = constituent_market_caps(weights.keys())

    sum_circ = 0.0
    implied: list[float] = []
    covered = 0
    for code, weight in weights.items():
        cap = caps.get(code)
        if not cap:
            continue
        covered += 1
        sum_circ += cap["float"]
        if weight > 0:
            implied.append(cap["float"] / (weight / 100.0))
    if not covered:
        raise CapitalSourceError("no constituent market caps matched the CSI 300 weights")

    implied.sort()
    implied_median = implied[len(implied) // 2] if implied else 0.0

    payload = {
        "weights_date": weights_date,
        "constituents": len(weights),
        "covered": covered,
        "total_circ_mv": sum_circ,
        "total_weight_implied": implied_median,
        "total": sum_circ,
        "as_of": _today(),
    }
    _write_cache(path, payload)
    payload = dict(payload)
    payload["per_point"] = payload["total"] / index_close if index_close > 0 else None
    return payload


def trading_days(index_series: dict[str, float], window: int) -> list[str]:
    """Last ``window`` trading days present in the index series (ascending)."""
    days = sorted(index_series)
    if window > 0:
        days = days[-(window + 1) :]
    return days


def _trading_day_span(start: str, end: str) -> list[str]:
    """Exchange sessions in a span.

    Delegates to :mod:`src.data.calendar`, which is seeded from the bourse's
    published trade dates and cached under the local lake.  The previous
    implementation only skipped weekends, so every exchange holiday (Spring
    Festival, National Day, Qingming, ...) was treated as a session: the spans
    requested non-existent publications, and any window/percentage built on
    them was off by up to ~15 sessions a year.

    Falls back to the weekday span when the calendar seed is unavailable (fully
    offline dev), which reproduces the old behaviour rather than returning
    nothing.
    """
    try:
        from src.data.calendar import has_calendar, trading_days

        if has_calendar():
            # An empty span is a valid answer here (a whole closed week such as
            # National Day), so branch on the calendar being seeded rather than
            # on the result being non-empty.
            return trading_days(start, end)
    except Exception as exc:  # noqa: BLE001 — calendar is an optimisation, not a gate
        logger.debug("trading calendar unavailable, using weekday span: %s", exc)

    try:
        cur = datetime.strptime(start, "%Y-%m-%d").date()
        last = datetime.strptime(end, "%Y-%m-%d").date()
    except ValueError:
        return []
    out: list[str] = []
    while cur <= last:
        if cur.weekday() < 5:
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def today_str() -> str:
    return _today()


def clamp_window(window: int, low: int = 20, high: int = 500) -> int:
    """Bound a caller-supplied window so a typo cannot trigger 5k requests."""
    try:
        value = int(window)
    except (TypeError, ValueError):
        value = 120
    return max(low, min(high, value))


def describe_sources() -> list[dict[str, str]]:
    """Data-source legend rendered in the methodology panel."""
    return [
        {"name": "上交所 ETF 份额", "url": "https://www.sse.com.cn/assortment/fund/etf/list/scale/"},
        {"name": "深交所 ETF 份额", "url": "https://fund.szse.cn/marketdata/fundslist/index.html"},
        {"name": "基金单位净值", "url": "https://fund.eastmoney.com/"},
        {"name": "中证指数成分权重", "url": "https://www.csindex.com.cn/"},
        {"name": "成分股流通市值", "url": "https://quote.eastmoney.com/"},
        {"name": INDEX_LABEL + "指数点位", "url": "https://finance.sina.com.cn/"},
    ]
