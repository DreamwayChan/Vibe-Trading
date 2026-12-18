"""Market-pick HTTP routes: cached GET + explicit POST refresh + daily history."""

from __future__ import annotations

import asyncio
import logging
import threading
from datetime import date
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from src.market_pick.boards import clist_status, warm_member_cache, warm_work_pending
from src.market_pick.models import MarketPickResult
from src.market_pick.scan import (
    MarketPickError,
    inspect_board_members,
    run_market_pick_scan,
)
from src.market_pick.store import (
    AlreadyScannedToday,
    list_snapshot_summaries,
    load_day_snapshot,
    load_latest_snapshot,
    require_fresh_scan,
    save_day_snapshot,
)

logger = logging.getLogger(__name__)

# Process-wide single-flight gate for POST /market-pick/scan (see the handler).
_SCAN_LOCK = threading.Lock()
# Background member-cache warm-up: one loop per process, started when a scan
# reports incomplete coverage.
_WARM_LOCK = threading.Lock()
_WARM_RUNNING = False


def _start_warm_up() -> None:
    """Fill missing board members in the background, one gentle pull at a time.

    A cold sweep is ~490 clist calls; Eastmoney bans the IP after roughly 80 in
    a few minutes, so it can only be done slowly (default 8s apart, ~65 min).
    The pending check is cache-only, so a fully warm cache starts no thread and
    touches the network never.
    """
    global _WARM_RUNNING
    with _WARM_LOCK:
        if _WARM_RUNNING:
            return
        _WARM_RUNNING = True

    def _run() -> None:
        global _WARM_RUNNING
        try:
            if warm_work_pending():
                warm_member_cache()
        except Exception:  # noqa: BLE001 — background job must not kill the app
            logger.exception("market-pick member warm-up failed")
        finally:
            with _WARM_LOCK:
                _WARM_RUNNING = False

    threading.Thread(target=_run, name="market-pick-warm", daemon=True).start()


class BoardScoreResponse(BaseModel):
    bk: str
    name: str
    board_type: str
    classified: int = 0
    universe_size: int = 0
    rs_n: int = 0
    dip_n: int = 0
    knife_n: int = 0
    wait_n: int = 0
    sell_n: int = 0
    rs_share: Optional[float] = None
    knife_share: Optional[float] = None
    live_score: Optional[float] = None
    rank: Optional[int] = None
    ret_20d: Optional[float] = None
    timing_mult: Optional[float] = None
    ew_ma20_ratio: Optional[float] = None
    skip_reason: Optional[str] = None
    catalog_key: Optional[str] = None
    catalog_name: Optional[str] = None
    same_stats_as: Optional[str] = None
    rank_delta: Optional[int] = None
    rs_delta: Optional[float] = None


class MarketPickResultResponse(BaseModel):
    as_of: str
    scanned_at: str
    market_regime: Optional[str] = None
    mom120: Optional[float] = None
    stance: str = "none"
    reason: str = ""
    recommended_bk: Optional[str] = None
    map_bk: Optional[str] = None
    unique_symbols: int = 0
    ohlcv_ok: int = 0
    fetch_error_count: int = 0
    member_coverage: Optional[float] = None
    degraded_reason: Optional[str] = None
    # "lake" / "lake+network" / "network" — provenance badge for the screen.
    bars_source: Optional[str] = None
    provisional: bool = False
    price_basis: Optional[str] = None
    delta_baseline_as_of: Optional[str] = None
    horizons: Optional[Dict[str, Any]] = None
    breadth: Optional[Dict[str, Any]] = None
    boards: List[BoardScoreResponse] = Field(default_factory=list)


class MarketPickResponse(BaseModel):
    result: Optional[MarketPickResultResponse] = None
    cached: bool = True


class ScanMarketPickRequest(BaseModel):
    force: bool = False
    refresh_lists: bool = False
    as_of: Optional[str] = None


class MarketPickStatusResponse(BaseModel):
    scanning: bool = False
    warm_running: bool = False
    clist_ready: bool = True
    offline_ready: bool = False
    cooldown_remaining_s: float = 0.0
    trip_count_today: int = 0
    probe_fails_today: int = 0
    max_probes_per_day: int = 4
    board_list_date: Optional[str] = None
    list_ttl_days: int = 7
    total_boards_cached: int = 0
    boards_with_members: int = 0
    member_coverage_cached: float = 0.0
    bulk_checkpoint_pages: int = 0


class BoardMemberRowResponse(BaseModel):
    symbol: str
    bucket: str
    stock_regime: Optional[str] = None
    swing: Optional[str] = None
    action: Optional[str] = None
    close: Optional[float] = None
    ret_20d: Optional[float] = None
    mom120: Optional[float] = None
    bias_ma20: Optional[float] = None


class BoardMembersResponse(BaseModel):
    bk: str
    name: str
    board_type: str = "industry"
    as_of: str
    market_regime: Optional[str] = None
    price_basis: Optional[str] = None
    total_members: int = 0
    classified: int = 0
    counts: Dict[str, int] = Field(default_factory=dict)
    members: List[BoardMemberRowResponse] = Field(default_factory=list)


class HistorySummaryResponse(BaseModel):
    """One calendar-day row for the history date pills (newest first)."""

    as_of: str
    scanned_at: str
    recommended_bk: Optional[str] = None
    recommended_name: Optional[str] = None
    map_bk: Optional[str] = None
    stance: str = "none"
    market_regime: Optional[str] = None
    board_count: int = 0
    unique_symbols: int = 0
    ohlcv_ok: int = 0
    fetch_error_count: int = 0


def _result_response(result: MarketPickResult | None) -> MarketPickResultResponse | None:
    if result is None:
        return None
    return MarketPickResultResponse.model_validate(result.to_dict())


def register_market_pick_routes(
    app: FastAPI,
    require_auth: Any | None = None,
) -> None:
    import sys as _sys

    host = _sys.modules.get("api_server") or _sys.modules.get("agent.api_server")
    if require_auth is None:
        require_auth = host.require_auth

    @app.get(
        "/market-pick",
        response_model=MarketPickResponse,
        dependencies=[Depends(require_auth)],
    )
    async def get_market_pick() -> MarketPickResponse:
        """Read the latest daily snapshot. Never hits Eastmoney or Tushare."""
        return MarketPickResponse(
            result=_result_response(load_latest_snapshot()),
            cached=True,
        )

    @app.post(
        "/market-pick/scan",
        response_model=MarketPickResponse,
        dependencies=[Depends(require_auth)],
    )
    async def post_market_pick_scan(
        body: ScanMarketPickRequest = ScanMarketPickRequest(),
    ) -> MarketPickResponse:
        if body.as_of:
            try:
                target_date = date.fromisoformat(body.as_of.strip()[:10])
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"invalid as_of date: {body.as_of!r}"
                ) from exc
        else:
            target_date = date.today()
        as_of = target_date.isoformat()
        # Single-flight: a scan takes seconds to minutes and pulls Eastmoney/Tushare
        # data. Impatient re-clicks must not stack a second concurrent scan.
        if not _SCAN_LOCK.acquire(blocking=False):
            raise HTTPException(
                status_code=409,
                detail="a market-pick scan is already running; wait for it to finish",
            )
        try:
            try:
                require_fresh_scan(as_of, force=body.force)
            except AlreadyScannedToday as exc:
                raise HTTPException(
                    status_code=409,
                    detail="today's snapshot already exists; pass force=true to rebuild",
                ) from exc
            try:
                # Off the event loop: the scan blocks on I/O and must not freeze
                # other routes meanwhile. Keep zero-arg call when default params
                # are used so existing route tests mocking ``lambda: fake`` pass.
                if body.as_of or body.refresh_lists:
                    result = await asyncio.to_thread(
                        run_market_pick_scan,
                        as_of=target_date,
                        refresh_lists=body.refresh_lists,
                    )
                else:
                    result = await asyncio.to_thread(run_market_pick_scan)
            except MarketPickError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except Exception as exc:  # noqa: BLE001
                logger.exception("market-pick scan failed")
                raise HTTPException(
                    status_code=500, detail=f"market-pick scan failed: {exc}"
                ) from exc
            save_day_snapshot(result)
        finally:
            _SCAN_LOCK.release()
        # Routine scans run 100% offline for board taxonomy and must NEVER spawn
        # background Eastmoney clist traffic. Only trigger background warm-up on
        # an explicit ``refresh_lists=True`` sync or a completely cold install
        # whose board taxonomy resolved zero constituent symbols.
        is_cold_empty = (
            result is not None
            and bool(result.boards)
            and (result.member_coverage is not None and result.member_coverage <= 0.0)
        )
        if body.refresh_lists or is_cold_empty:
            _start_warm_up()
        return MarketPickResponse(result=_result_response(result), cached=False)

    @app.get(
        "/market-pick/status",
        response_model=MarketPickStatusResponse,
        dependencies=[Depends(require_auth)],
    )
    async def get_market_pick_status() -> MarketPickStatusResponse:
        """Cache-only diagnostics: scan/warm-up state, clist cooldown, member coverage."""
        diag = clist_status()
        return MarketPickStatusResponse(
            scanning=_SCAN_LOCK.locked(),
            warm_running=_WARM_RUNNING,
            **diag,
        )

    @app.get(
        "/market-pick/boards/{bk}/members",
        response_model=BoardMembersResponse,
        dependencies=[Depends(require_auth)],
    )
    async def get_market_pick_board_members(
        bk: str,
        as_of: Optional[str] = Query(None),
    ) -> BoardMembersResponse:
        """Offline constituent drill-down (RS / dip / knife breakdown) for one board."""
        target: date | None = None
        if as_of:
            try:
                target = date.fromisoformat(as_of.strip()[:10])
            except ValueError as exc:
                raise HTTPException(
                    status_code=400, detail=f"invalid as_of date: {as_of!r}"
                ) from exc
        try:
            payload = await asyncio.to_thread(inspect_board_members, bk, as_of=target)
        except MarketPickError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return BoardMembersResponse.model_validate(payload)

    @app.get(
        "/market-pick/history",
        response_model=List[HistorySummaryResponse],
        dependencies=[Depends(require_auth)],
    )
    async def get_market_pick_history(
        limit: int = Query(30, ge=1, le=366),
    ) -> List[HistorySummaryResponse]:
        """Newest-first date pills. Same-day refreshes already collapsed to one file."""
        return [HistorySummaryResponse(**row) for row in list_snapshot_summaries(limit=limit)]

    @app.get(
        "/market-pick/history/{as_of}",
        response_model=MarketPickResultResponse,
        dependencies=[Depends(require_auth)],
    )
    async def get_market_pick_history_day(as_of: str) -> MarketPickResultResponse:
        snap = load_day_snapshot(as_of)
        payload = _result_response(snap)
        if payload is None:
            raise HTTPException(status_code=404, detail=f"no snapshot for {as_of}")
        return payload
