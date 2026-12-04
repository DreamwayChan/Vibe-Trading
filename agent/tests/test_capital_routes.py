"""HTTP and caching behaviour of ``/capital/etf-oi``."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api import capital_routes
from src.capital import store
from src.capital.models import CapitalPoint, EtfOiReport, FlowStats, McapReference
from src.capital.sources import CapitalSourceError


def _sample_report(as_of: str, *, window: int = 120, mode: str = "circ_mv") -> EtfOiReport:
    return EtfOiReport(
        as_of=as_of,
        built_at=f"{as_of}T08:00:00+00:00",
        window=window,
        points=[CapitalPoint(date=as_of, aum=4.0e11, index_close=4000.0, index_mcap=5.0e13, oi_pct=0.8)],
        stats=FlowStats(oi_pct=0.8, aum=4.0e11, regime="inflow", observed_days=1),
        mcap=McapReference(date=as_of, mode=mode, total=5.0e13, index_close=4000.0, per_point=1.25e10),  # type: ignore[arg-type]
        universe_size=14,
    )


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "capital_dir", lambda: tmp_path)
    capital_routes._CACHE.clear()
    capital_routes._INFLIGHT.clear()

    app = FastAPI()
    capital_routes.register_capital_routes(app, require_auth=lambda: None)
    with TestClient(app) as test_client:
        yield test_client

    capital_routes._CACHE.clear()
    capital_routes._INFLIGHT.clear()


def test_cold_entry_serves_persisted_snapshot_then_revalidates(client, monkeypatch):
    """First visit with expired memory cache serves persisted data fast and prewarms fresh data."""
    store.save_report(_sample_report("2026-11-26"))

    calls: list[bool] = []
    gate = threading.Event()

    def fake_build(window=120, mcap_mode="circ_mv", codes=None, *, refresh=False):
        calls.append(refresh)
        gate.wait(timeout=2.0)
        return _sample_report("2026-11-30", window=window, mode=mcap_mode)

    monkeypatch.setattr(capital_routes, "build_series", fake_build)

    # 1. Initial GET returns the persisted snapshot immediately without waiting on ``gate``.
    res1 = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv")
    assert res1.status_code == 200
    body1 = res1.json()
    assert body1["as_of"] == "2026-11-26"
    assert body1["stale"] is True
    assert body1["cached"] is False

    # 2. Release the background build; ``revalidate=true`` awaits and returns the fresh report.
    gate.set()
    res2 = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv&revalidate=true")
    assert res2.status_code == 200
    body2 = res2.json()
    assert body2["as_of"] == "2026-11-30"
    assert body2["stale"] is False
    assert calls == [False]


def test_manual_refresh_within_five_minutes_forces_source_rebuild(client, monkeypatch):
    """Manual refresh inside the 5-minute TTL must bypass memory cache and pass refresh=True."""
    calls: list[bool] = []
    versions = iter(["2026-11-27", "2026-11-30"])

    def fake_build(window=120, mcap_mode="circ_mv", codes=None, *, refresh=False):
        calls.append(refresh)
        return _sample_report(next(versions), window=window, mode=mcap_mode)

    monkeypatch.setattr(capital_routes, "build_series", fake_build)

    # Cold start with no persisted file builds once.
    first = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv").json()
    assert first["as_of"] == "2026-11-27"
    assert first["cached"] is False

    # Normal load within 5 minutes hits the in-memory memo.
    second = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv").json()
    assert second["as_of"] == "2026-11-27"
    assert second["cached"] is True
    assert second["stale"] is False

    # Manual refresh within 5 minutes bypasses memo and forwards refresh=True to sources.
    refreshed = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv&refresh=true").json()
    assert refreshed["as_of"] == "2026-11-30"
    assert refreshed["cached"] is False
    assert refreshed["stale"] is False
    assert calls == [False, True]


def test_failed_rebuild_marks_fallback_stale_and_does_not_poison_five_min_cache(client, monkeypatch):
    """A failed build must not mark the persisted fallback as a 5-minute cache hit."""
    store.save_report(_sample_report("2026-11-26"))
    should_fail = True

    def fake_build(window=120, mcap_mode="circ_mv", codes=None, *, refresh=False):
        if should_fail:
            raise CapitalSourceError("upstream timeout")
        return _sample_report("2026-11-30", window=window, mode=mcap_mode)

    monkeypatch.setattr(capital_routes, "build_series", fake_build)

    degraded = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv&refresh=true").json()
    assert degraded["as_of"] == "2026-11-26"
    assert degraded["stale"] is True
    assert degraded["cached"] is False
    assert any("上游数据源暂不可用" in w for w in degraded["warnings"])

    # Immediate retry (<5 minutes later) succeeds because the failure was not memoised.
    should_fail = False
    recovered = client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv&refresh=true").json()
    assert recovered["as_of"] == "2026-11-30"
    assert recovered["stale"] is False


def test_concurrent_requests_coalesce_into_single_flight(client, monkeypatch):
    """Parallel cold loads share one build instead of stamping upstream endpoints."""
    build_count = 0

    def fake_build(window=120, mcap_mode="circ_mv", codes=None, *, refresh=False):
        nonlocal build_count
        build_count += 1
        time.sleep(0.08)
        return _sample_report("2026-11-30", window=window, mode=mcap_mode)

    monkeypatch.setattr(capital_routes, "build_series", fake_build)

    results: list[dict] = []

    def _hit():
        results.append(client.get("/capital/etf-oi?window=120&mcap_mode=circ_mv").json())

    threads = [threading.Thread(target=_hit) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert build_count == 1
    assert all(r["as_of"] == "2026-11-30" for r in results)
