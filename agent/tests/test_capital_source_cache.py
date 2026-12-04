"""Cache behaviour of the capital-flow share adapters.

Regression guard for the "未披露" bug of 2026-11-03: both bourses answer
``200`` with **zero rows** while a day's file is still unpublished. That empty
answer used to be cached under the "settled day = cache forever" rule, so once
the session became a past day the page kept serving "未披露" even after the
exchange had published. These tests pin the rule: an empty snapshot is a
publish gap and must be retried; a non-empty one is final.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta

import pytest

from src.capital import sources


def _settled_day(days_ago: int = 3) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _compact(day: str) -> str:
    return day.replace("-", "")


@pytest.fixture()
def cache_dir(tmp_path, monkeypatch):
    """Point the adapter cache at a temp dir instead of ``~/.vibe-trading``."""
    monkeypatch.setattr(sources, "cache_root", lambda: tmp_path)
    return tmp_path


class _Resp:
    def __init__(self, rows):
        self._rows = rows
        self.status_code = 200
        self.text = ""

    def raise_for_status(self):
        return None

    def json(self):
        return {"result": self._rows}


def _rows(*codes):
    return [{"SEC_CODE": code, "TOT_VOL": "1000"} for code in codes]


def _write_snapshot(cache_dir, day: str, data: dict, *, attempts: int = 1, age_s: float = 0.0) -> None:
    path = cache_dir / "shares" / f"sse_{_compact(day)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"saved_at": "2026-11-05T00:00:00+00:00", "data": data, "attempts": attempts}),
        encoding="utf-8",
    )
    if age_s:
        stamp = time.time() - age_s
        os.utime(path, (stamp, stamp))


def test_settled_empty_snapshot_is_refetched(cache_dir, monkeypatch):
    """The 2026-11-03 case: an empty settled day must not be permanent."""
    day = _settled_day(2)
    _write_snapshot(cache_dir, day, {}, attempts=1, age_s=6 * 3600)

    calls: list[str] = []

    def fake_get(url, params=None, headers=None):
        calls.append(params["STAT_DATE"])
        return _Resp(_rows("510300", "510310"))

    monkeypatch.setattr(sources, "_get", fake_get)

    out = sources.sse_etf_shares(day)

    assert calls == [day], "an empty settled day must be asked again"
    assert out == {"510300": 1000 * sources._SSE_SHARE_UNIT, "510310": 1000 * sources._SSE_SHARE_UNIT}


def test_settled_full_snapshot_is_final(cache_dir, monkeypatch):
    """The normal path: a published day is never re-requested."""

    def fake_get(*_a, **_k):  # pragma: no cover - must not run
        raise AssertionError("settled non-empty snapshot should be served from cache")

    monkeypatch.setattr(sources, "_get", fake_get)
    day = _settled_day(10)
    _write_snapshot(cache_dir, day, {"510300": 1.0e9}, age_s=48 * 3600)

    assert sources.sse_etf_shares(day) == {"510300": 1.0e9}


def test_fresh_empty_snapshot_is_reused(cache_dir, monkeypatch):
    """Within the empty TTL, no second request (page reloads stay cheap)."""

    def fake_get(*_a, **_k):  # pragma: no cover - must not run
        raise AssertionError("fresh empty snapshot should be reused")

    monkeypatch.setattr(sources, "_get", fake_get)
    day = _settled_day(1)
    _write_snapshot(cache_dir, day, {}, attempts=2, age_s=60)

    assert sources.sse_etf_shares(day) == {}


def test_recent_empty_snapshot_is_never_frozen(cache_dir, monkeypatch):
    """The latest sessions keep asking. Eight empty replies must not bury a real day."""
    day = _settled_day(1)
    _write_snapshot(cache_dir, day, {}, attempts=sources._MAX_EMPTY_ATTEMPTS, age_s=6 * 3600)
    monkeypatch.setattr(sources, "_is_recent_share_day", lambda _day: True)

    calls: list[str] = []

    def fake_get(url, params=None, headers=None):
        calls.append(params["STAT_DATE"])
        return _Resp(_rows("510300"))

    monkeypatch.setattr(sources, "_get", fake_get)

    out = sources.sse_etf_shares(day)

    assert calls == [day]
    assert out["510300"] == 1000 * sources._SSE_SHARE_UNIT


def test_empty_snapshot_stops_after_max_attempts(cache_dir, monkeypatch):
    """A genuine gap (holiday, pre-listing day) is not re-asked forever."""

    def fake_get(*_a, **_k):  # pragma: no cover - must not run
        raise AssertionError("gave up after _MAX_EMPTY_ATTEMPTS retries")

    monkeypatch.setattr(sources, "_get", fake_get)
    day = _settled_day(30)
    _write_snapshot(cache_dir, day, {}, attempts=sources._MAX_EMPTY_ATTEMPTS, age_s=48 * 3600)

    assert sources.sse_etf_shares(day) == {}


def test_attempt_counter_increments_on_refetch(cache_dir, monkeypatch):
    """Each retry is recorded so the give-up rule is reachable."""
    day = _settled_day(2)
    _write_snapshot(cache_dir, day, {}, attempts=3, age_s=6 * 3600)
    monkeypatch.setattr(sources, "_get", lambda *a, **k: _Resp([]))

    sources.sse_etf_shares(day)

    payload = json.loads((cache_dir / "shares" / f"sse_{_compact(day)}.json").read_text(encoding="utf-8"))
    assert payload["attempts"] == 4
    assert payload["data"] == {}


def test_szse_empty_day_is_retried(cache_dir, monkeypatch):
    """Same rule for the SZSE workbook: a lagged day heals on the next build."""
    import sys

    import pandas as pd

    day = _settled_day(2)
    path = cache_dir / "shares" / f"szse_{_compact(day)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"data": {}, "attempts": 1}), encoding="utf-8")
    stamp = time.time() - 6 * 3600
    os.utime(path, (stamp, stamp))

    frame = pd.DataFrame({"日期": [day], "基金代码": ["159919"], "基金份额": [5.0e8]})

    class _Ak:
        @staticmethod
        def fund_scale_daily_szse(**_kwargs):
            return frame

    monkeypatch.setitem(sys.modules, "akshare", _Ak)
    monkeypatch.setattr(sources, "_trading_day_span", lambda start, end: [day])

    out = sources.szse_etf_shares(day, day)

    assert out[day] == {"159919": 5.0e8}
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["data"] == {"159919": 5.0e8}
    assert payload["attempts"] == 2


def test_mcap_reuses_expired_snapshot_when_live_fails(cache_dir, monkeypatch):
    """A dead constituent feed must not throw away an already-built share tape."""
    path = cache_dir / "mcap" / "csi300.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "saved_at": "2026-11-24T00:00:00+00:00",
                "data": {
                    "weights_date": "2026-10-30",
                    "constituents": 300,
                    "covered": 300,
                    "total_circ_mv": 4.8e13,
                    "total_weight_implied": 4.1e13,
                    "total": 4.8e13,
                    "as_of": "2026-11-24",
                },
            }
        ),
        encoding="utf-8",
    )
    stamp = time.time() - 24 * 3600
    os.utime(path, (stamp, stamp))
    def _boom(*_a, **_k):
        raise sources.CapitalSourceError("eastmoney down")

    monkeypatch.setattr(sources, "csi_weights", _boom)

    out = sources.csi300_market_cap(4000.0)

    assert out["stale"] is True
    assert out["total_circ_mv"] == 4.8e13
    assert out["as_of"] == "2026-11-24"
    assert out["per_point"] == pytest.approx(4.8e13 / 4000.0)


def test_nav_reuses_expired_snapshot_when_live_fails(cache_dir, monkeypatch):
    """Expired NAV cache must still serve on network failure instead of dropping all funds."""
    path = cache_dir / "nav" / "510300.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "saved_at": "2026-11-24T00:00:00+00:00",
                "data": {"code": "510300", "name": "沪深300ETF华泰柏瑞", "series": {"2026-11-24": 4.12}},
            }
        ),
        encoding="utf-8",
    )
    stamp = time.time() - 48 * 3600
    os.utime(path, (stamp, stamp))

    def _boom(*_a, **_k):
        raise sources.CapitalSourceError("pingzhongdata timeout")

    monkeypatch.setattr(sources, "_get", _boom)

    assert sources.fund_nav_history("510300") == {"2026-11-24": 4.12}


def test_index_and_weights_reuse_expired_snapshot_when_live_fails(cache_dir, monkeypatch):
    """Expired index and weight caches must degrade gracefully when akshare fails."""
    import sys

    idx_path = cache_dir / "index" / "sh000300.json"
    idx_path.parent.mkdir(parents=True, exist_ok=True)
    idx_path.write_text(
        json.dumps({"saved_at": "2026-11-24T00:00:00+00:00", "data": {"2026-11-24": 4010.5}}),
        encoding="utf-8",
    )
    wt_path = cache_dir / "weights" / "csindex_000300.json"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    wt_path.write_text(
        json.dumps(
            {
                "saved_at": "2026-10-01T00:00:00+00:00",
                "data": {"date": "2026-09-30", "weights": {"600519": 4.5}},
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 30 * 24 * 3600
    os.utime(idx_path, (old, old))
    os.utime(wt_path, (old, old))

    class _BrokenAk:
        @staticmethod
        def stock_zh_index_daily(**_kwargs):
            raise RuntimeError("sina unavailable")

        @staticmethod
        def index_stock_cons_weight_csindex(**_kwargs):
            raise RuntimeError("csindex unavailable")

    monkeypatch.setitem(sys.modules, "akshare", _BrokenAk)

    assert sources.index_close_history() == {"2026-11-24": 4010.5}
    assert sources.csi_weights() == ("2026-09-30", {"600519": 4.5})


def test_szse_partial_failure_preserves_cached_days(cache_dir, monkeypatch):
    """An SSL/network failure on recent pending SZSE days must not wipe cached history."""
    import sys

    from src.capital.etf_oi import build_series

    d1, d2 = "2026-11-26", "2026-11-27"
    sz_path = cache_dir / "shares" / f"szse_{_compact(d1)}.json"
    sz_path.parent.mkdir(parents=True, exist_ok=True)
    sz_path.write_text(json.dumps({"data": {"159919": 50e8}, "attempts": 1}), encoding="utf-8")

    class _BrokenAk:
        @staticmethod
        def fund_scale_daily_szse(**_kwargs):
            raise RuntimeError("SSLEOFError")

    monkeypatch.setitem(sys.modules, "akshare", _BrokenAk)
    monkeypatch.setattr(sources, "_trading_day_span", lambda start, end: [d1, d2])
    monkeypatch.setattr(sources, "index_close_history", lambda **_k: {d1: 4000.0, d2: 4020.0})
    monkeypatch.setattr(
        sources,
        "prefetch_sse_shares",
        lambda days, **_k: {d1: {"510300": 100e8}, d2: {"510300": 102e8}},
    )
    monkeypatch.setattr(
        sources,
        "prefetch_nav",
        lambda codes, **_k: {
            "510300": {d1: 4.0, d2: 4.1},
            "159919": {d1: 1.5, d2: 1.55},
        },
    )
    monkeypatch.setattr(
        sources,
        "csi300_market_cap",
        lambda close, **_k: {
            "as_of": d2,
            "weights_date": "2026-10-30",
            "constituents": 300,
            "covered": 300,
            "total_circ_mv": 5.0e13,
            "total_weight_implied": 4.5e13,
        },
    )

    report = build_series(window=20, codes="510300,159919")
    sz_fund = next(f for f in report.funds if f.code == "159919")
    assert sz_fund.shares == pytest.approx(50e8)
    assert sz_fund.stale is True
    assert report.provisional is True
    assert any("深交所份额不可用" in w for w in report.warnings)


def test_refresh_bypasses_fresh_empty_share_snapshot(cache_dir, monkeypatch):
    """Explicit manual refresh must re-ask recent empty snapshots without waiting 20 minutes."""
    day = _settled_day(1)
    _write_snapshot(cache_dir, day, {}, attempts=1, age_s=30)
    monkeypatch.setattr(sources, "_is_recent_share_day", lambda _day: True)

    calls: list[str] = []

    def fake_get(url, params=None, headers=None):
        calls.append(params["STAT_DATE"])
        return _Resp(_rows("510300"))

    monkeypatch.setattr(sources, "_get", fake_get)

    assert sources.sse_etf_shares(day, refresh=False) == {}
    assert calls == []
    out = sources.sse_etf_shares(day, refresh=True)
    assert calls == [day]
    assert out == {"510300": 1000 * sources._SSE_SHARE_UNIT}


def test_nav_waf_200_without_trend_falls_back_to_cached_series(cache_dir, monkeypatch):
    """Regression for 2026-12-01..03: HTTP 200 WAF/empty body must fall back to disk cache."""
    path = cache_dir / "nav" / "510300.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "saved_at": "2026-11-30T00:00:00+00:00",
                "data": {"code": "510300", "name": "沪深300ETF华泰柏瑞", "series": {"2026-11-30": 4.192}},
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 48 * 3600
    os.utime(path, (old, old))

    class _WafResp:
        status_code = 200
        text = "<html><body>WAF challenge</body></html>"

        def json(self):
            raise ValueError("not json")

    monkeypatch.setattr(sources, "_get", lambda *a, **k: _WafResp())

    assert sources.fund_nav_history("510300", refresh=True) == {"2026-11-30": 4.192}


def test_nav_waf_200_uses_sina_fallback_and_merges_cached_history(cache_dir, monkeypatch):
    """When Eastmoney pingzhongdata returns a WAF page, Sina NAV updates recent days without losing old history."""
    path = cache_dir / "nav" / "510300.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "saved_at": "2026-11-30T00:00:00+00:00",
                "data": {"code": "510300", "name": "沪深300ETF华泰柏瑞", "series": {"2023-01-03": 3.88, "2026-11-30": 4.192}},
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 48 * 3600
    os.utime(path, (old, old))

    class _FakeResp:
        def __init__(self, text="", payload=None):
            self.status_code = 200
            self.text = text
            self._payload = payload

        def json(self):
            if self._payload is None:
                raise ValueError("not json")
            return self._payload

    def fake_get(url, params=None, headers=None):
        if "pingzhongdata" in url:
            return _FakeResp(text="/* empty waf */")
        if "sina.com.cn" in url:
            return _FakeResp(
                payload={
                    "result": {
                        "status": {"code": 0},
                        "data": {
                            "data": [
                                {"fbrq": "2026-12-02 00:00:00", "jjjz": "4.1529"},
                                {"fbrq": "2026-12-01 00:00:00", "jjjz": "4.1591"},
                            ]
                        },
                    }
                }
            )
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(sources, "_get", fake_get)

    series = sources.fund_nav_history("510300", refresh=True)
    assert series["2023-01-03"] == pytest.approx(3.88)
    assert series["2026-12-01"] == pytest.approx(4.1591)
    assert series["2026-12-02"] == pytest.approx(4.1529)
    assert sources.fund_name("510300") == "沪深300ETF华泰柏瑞"


def test_sse_partial_failure_preserves_cached_days_and_warns(cache_dir, monkeypatch):
    """ConnectionResetError on recent SSE day must keep cached history and surface an explicit SSE warning."""
    from src.capital.etf_oi import build_series

    d1, d2 = "2026-12-01", "2026-12-02"
    _write_snapshot(cache_dir, d1, {"510300": 100e8}, attempts=1, age_s=3600)

    def fake_get(url, params=None, headers=None):
        raise sources.CapitalSourceError("ConnectionResetError(10054)")

    monkeypatch.setattr(sources, "_get", fake_get)
    monkeypatch.setattr(sources, "index_close_history", lambda **_k: {d1: 4082.27, d2: 4076.09})
    monkeypatch.setattr(sources, "szse_etf_shares", lambda start, end, **_k: {d1: {"159919": 50e8}, d2: {"159919": 51e8}})
    monkeypatch.setattr(
        sources,
        "prefetch_nav",
        lambda codes, **_k: {
            "510300": {d1: 4.1591, d2: 4.1529},
            "159919": {d1: 4.31, d2: 4.30},
        },
    )
    monkeypatch.setattr(
        sources,
        "csi300_market_cap",
        lambda close, **_k: {
            "as_of": d2,
            "weights_date": "2026-11-28",
            "constituents": 300,
            "covered": 300,
            "total_circ_mv": 5.0e13,
            "total_weight_implied": 4.5e13,
        },
    )

    report = build_series(window=20, codes="510300,159919")
    assert report.as_of == d2
    sh_fund = next(f for f in report.funds if f.code == "510300")
    assert sh_fund.shares == pytest.approx(100e8)
    assert sh_fund.stale is True
    assert any("上交所份额不可用" in w and d2 in w for w in report.warnings)


def test_get_falls_back_to_direct_session_when_system_proxy_fails(monkeypatch):
    """When a system proxy fails on initial attempts, final retry bypasses proxy via trust_env=False."""
    seen_trust_env: list[bool] = []

    class _DummySession:
        def __init__(self, trust_env: bool):
            self.trust_env = trust_env

        def get(self, url, params=None, headers=None, timeout=None):
            seen_trust_env.append(self.trust_env)
            if self.trust_env:
                raise RuntimeError("ProxyError: RemoteDisconnected")
            return _Resp(_rows("510300"))

        def close(self):
            pass

    monkeypatch.setattr(sources, "_has_system_proxy", lambda: True)
    monkeypatch.setattr(sources, "_BACKOFF_S", 0.0)
    monkeypatch.setattr(sources._HOST_GATE, "wait", lambda _url: None)
    monkeypatch.setattr(sources, "_http_session", lambda *, trust_env=True: _DummySession(trust_env))
    monkeypatch.setattr(sources, "_reset_http_session", lambda **_k: None)

    resp = sources._get("https://query.sse.com.cn/commonQuery.do")
    assert resp.status_code == 200
    assert seen_trust_env == [True, True, False]
