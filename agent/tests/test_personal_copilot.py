"""Unit and API tests for P1-P3 personal trading copilot modules:
  - Market Breadth thermometer (warm / neutral / cold + ProcessMandate tightening)
  - 5-Dimension Conviction Funnel (Top 2-3 focus cap + safety vetoes)
  - Event Risk filter (earnings window & lockup unlock vetoes)
  - My Real Portfolio store + Next-Session Trade Plan (risk-per-trade sizing, -10% stop cap)
  - Pre-Trade AI Copilot (advisory-only boundary, LLM merge guard, 5-field journal draft)
  - 16:30 Daily Close Routine + FastAPI /monitor/* routes
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

import api_server
from src.daily_routine import run_daily_close_routine
from src.data.breadth import compute_breadth_from_map
from src.data.event_risk import assess_event_risks
from src.monitor.advisory import generate_symbol_advisory
from src.monitor.conviction import build_conviction_summary
from src.monitor.models import HoldingRow, MonitorConfig, MonitorSuggestion, StrategyRef
from src.monitor.my_portfolio import MyPortfolio, RealPosition, load_my_portfolio, normalize_ashare_symbol, save_my_portfolio
from src.monitor.store import save_monitor
from src.monitor.trade_plan import build_trade_plan
from src.process.compose import compose


def _make_ohlcv(closes: list[float], *, start: str = "2026-01-01") -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=len(closes))
    arr = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "open": arr * 0.995,
            "high": arr * 1.015,
            "low": arr * 0.985,
            "close": arr,
            "volume": 100_000.0,
        },
        index=idx,
    )


def test_breadth_thermometer_classifies_warm_and_cold_and_tightens_process() -> None:
    # 35 rising stocks -> warm breadth
    warm_map = {
        f"{600000 + i:06d}.SH": _make_ohlcv([10.0 + 0.1 * d for d in range(25)])
        for i in range(35)
    }
    as_of = warm_map["600000.SH"].index[-1].date().isoformat()
    warm = compute_breadth_from_map(warm_map, as_of=as_of)
    assert warm.sufficient_sample is True
    assert warm.state == "warm"
    assert warm.stance_cap == "full"
    assert (warm.adv_ratio or 0) > 0.9

    # 35 limit-down crashing stocks -> cold breadth -> ProcessMandate blocks new buys!
    cold_map = {
        f"{600100 + i:06d}.SH": _make_ohlcv([20.0] * 24 + [18.0])  # -10% limit down
        for i in range(35)
    }
    cold = compute_breadth_from_map(cold_map, as_of=as_of)
    assert cold.sufficient_sample is True
    assert cold.state == "cold"
    assert cold.stance_cap == "none"

    dec = compose(
        market_regime="chop",
        f0_stance="full",
        holdings=[HoldingRow(symbol="600100.SH", weight=0.3, action="enter")],
        as_of=as_of,
        breadth=cold.to_dict(),
    )
    assert "mandate:breadth_cold" in dec.vetoed_by
    assert dec.per_symbol[0].blocked is True
    assert dec.per_symbol[0].weight == 0.0


def test_conviction_funnel_caps_focus_to_max_3_and_vetoes_earnings_landmine() -> None:
    idx_closes = [10.0 + 0.05 * i for i in range(30)]
    data_map = {
        f"00000{i}.SZ": _make_ohlcv(idx_closes)
        for i in range(1, 7)
    }
    as_of = data_map["000001.SZ"].index[-1].date().isoformat()

    cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_conv"),
        holdings=[
            HoldingRow(symbol=f"00000{i}.SZ", weight=1 / 6, action="enter", price=idx_closes[-1])
            for i in range(1, 7)
        ],
        suggestions=[
            MonitorSuggestion(symbol=f"00000{i}.SZ", action="buy", reason="s", as_of=as_of, price=idx_closes[-1], tradable=True)
            for i in range(1, 7)
        ],
        validation_gate={"passed": True, "reasons": []},
        tradable=True,
    )
    # 000001.SZ has an earnings disclosure tomorrow -> hard veto!
    ev_flags = assess_event_risks(
        [f"00000{i}.SZ" for i in range(1, 7)],
        as_of=as_of,
        events=[{"symbol": "000001.SZ", "type": "earnings", "date": as_of}],
    )
    sector_ranks = {
        f"00000{i}.SZ": ("算力硬件", i, 80)
        for i in range(1, 7)
    }
    conv = build_conviction_summary(
        cfg,
        as_of=as_of,
        data_map=data_map,
        sector_ranks=sector_ranks,
        event_flags_by_symbol=ev_flags,
        max_focus=3,
    )
    assert len(conv.focus_symbols) == 3
    assert "000001.SZ" not in conv.focus_symbols
    assert conv.focus_symbols == ["000002.SZ", "000003.SZ", "000004.SZ"]
    item_1 = next(x for x in conv.items if x.symbol == "000001.SZ")
    assert item_1.vetoed is True
    assert item_1.tier == "avoid"


def test_my_portfolio_and_trade_plan_risk_sizing_and_stop_discipline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert normalize_ashare_symbol("600519") == "600519.SH"
    assert normalize_ashare_symbol("300750") == "300750.SZ"
    assert normalize_ashare_symbol("830799") == "830799.BJ"

    portfolio = save_my_portfolio(
        MyPortfolio(
            total_capital=200_000.0,
            max_positions=3,
            max_stop_loss_pct=0.10,
            risk_per_trade_pct=0.015,  # max ¥3,000 loss per trade
            positions=[
                # Held position down -12% from cost 25.0 -> triggers -10% stop_exit!
                RealPosition(symbol="000009.SZ", shares=1000, cost_price=25.0, buy_date="2026-01-02"),
                # Healthy held position -> kept (uses 1 of 3 slots -> 2 slots left!)
                RealPosition(symbol="000008.SZ", shares=1000, cost_price=20.0, buy_date="2026-01-02"),
            ],
        )
    )
    loaded = load_my_portfolio()
    assert len(loaded.positions) == 2

    closes_up = [30.0 + 0.1 * i for i in range(25)]
    as_of = "2026-02-04"
    data_map = {
        "000009.SZ": _make_ohlcv([25.0] * 24 + [22.0]),  # -12% vs 25.0 cost
        "000008.SZ": _make_ohlcv([20.0] * 24 + [21.5]),  # +7.5% healthy
        "300750.SZ": _make_ohlcv(closes_up),
    }
    cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_plan"),
        holdings=[
            HoldingRow(symbol="000008.SZ", weight=0.33, action="hold", price=21.5),
            HoldingRow(symbol="300750.SZ", weight=0.33, action="enter", price=closes_up[-1]),
        ],
        suggestions=[
            MonitorSuggestion(symbol="300750.SZ", action="buy", reason="s", as_of=as_of, exec_as_of="2026-02-05", price=closes_up[-1], tradable=True)
        ],
        validation_gate={"passed": True, "reasons": []},
        tradable=True,
    )
    conv = build_conviction_summary(
        cfg,
        as_of=as_of,
        data_map=data_map,
        sector_ranks={"300750.SZ": ("电池", 2, 80), "000008.SZ": ("轨交", 10, 80)},
        max_focus=3,
    )
    plan = build_trade_plan(
        cfg,
        as_of=as_of,
        exec_session="2026-02-05",
        conviction=conv,
        portfolio=portfolio,
        data_map=data_map,
    )
    pos_by_sym = {r.symbol: r for r in plan.position_actions}
    assert pos_by_sym["000009.SZ"].action == "stop_exit"
    assert pos_by_sym["000009.SZ"].planned_shares == 1000
    assert pos_by_sym["000008.SZ"].action == "hold_keep"
    assert plan.slots_available == 2

    assert len(plan.entry_plans) == 1
    entry = plan.entry_plans[0]
    assert entry.symbol == "300750.SZ"
    assert entry.action == "buy_focus"
    assert entry.planned_shares >= 100 and entry.planned_shares % 100 == 0
    # Stop distance never exceeds habitual 10%, and max RMB loss stays within 1.5% budget!
    assert (entry.stop_distance_pct or 0) <= 0.1001
    assert (entry.max_loss_rmb or 0) <= 200_000.0 * 0.015 + 1e-3
    assert (entry.chase_stop_above or 0) > entry.ref_close


def test_advisory_copilot_never_mutates_tradable_and_builds_valid_five_field_draft(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_adv"),
        holdings=[HoldingRow(symbol="600519.SH", weight=0.25, action="enter", price=1500.0)],
        suggestions=[
            MonitorSuggestion(
                symbol="600519.SH",
                action="buy",
                reason="s",
                as_of="2026-02-04",
                exec_as_of="2026-02-05",
                price=1500.0,
                tradable=False,
                block_reasons=["missing_journal"],
            )
        ],
        validation_gate={"passed": True, "reasons": []},
        tradable=False,
        tradable_reasons=["missing_journal"],
    )

    # Simulate an overly optimistic LLM trying to say "execute_plan" on a wait/probe setup:
    fake_llm = lambda sys_p, usr_p: json.dumps(
        {
            "verdict": "execute_plan",
            "verdict_label": "可重点关注低吸",
            "supporting_points": ["主线顺风", "回踩MA20支撑"],
            "devil_advocate_risks": ["尚未填写五栏交易日志，需先补齐失效线"],
            "tomorrow_playbook": ["平开低吸，高开超2.5%放弃"],
            "narrative": "结构健康但需先完成日志门禁。",
        }
    )
    report = generate_symbol_advisory(
        cfg,
        "600519",
        user_note="明天高开能追吗？",
        use_llm=True,
        llm_invoker=fake_llm,
    )
    assert report.advisory_only is True
    assert report.mode == "llm"
    assert cfg.tradable is False  # Board state strictly untouched!
    # Check 5-field journal draft passes DecisionJournal field validation!
    from src.hypotheses.journal import assess_journal_fields

    draft = report.journal_draft
    reasons = assess_journal_fields(
        hypothesis_id="",
        thesis=draft["thesis"],
        invalidation=draft["invalidation"],
        planned_position=draft["planned_position"],
        planned_risk=draft["planned_risk"],
        timestamp="2026-02-04T15:30:00Z",
        hypothesis_found=False,
        observation=draft["observation"],
        hypothesis=draft["hypothesis"],
        logic=draft["logic"],
        validation_plan=draft["validation_plan"],
    )
    assert reasons == []


def test_monitor_copilot_http_routes_and_daily_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("API_AUTH_KEY", raising=False)
    monkeypatch.setattr(api_server, "_API_KEY", "")

    run_id = "20260201_000000_00_routetest"
    run_dir = tmp_path / "runs" / run_id
    (run_dir / "code").mkdir(parents=True)
    (run_dir / "code" / "signal_engine.py").write_text(
        "\n".join(
            [
                "import pandas as pd",
                "class SignalEngine:",
                "    def generate(self, data_map):",
                "        return {c: pd.Series(0.5, index=df.index) for c, df in data_map.items()}",
            ]
        ),
        encoding="utf-8",
    )
    (run_dir / "config.json").write_text(
        json.dumps({"source": "auto", "interval": "1D", "codes": ["000001.SZ", "000002.SZ"]}),
        encoding="utf-8",
    )
    monkeypatch.setattr("src.api.helpers.RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr("src.monitor.scan.RUNS_DIR", tmp_path / "runs")

    frame = _make_ohlcv([12.0 + 0.1 * i for i in range(25)])
    monkeypatch.setattr(
        "src.monitor.scan._fetch_universe_ohlcv",
        lambda universe, **kw: ({s: frame.copy() for s in universe}, {}),
    )
    monkeypatch.setattr(
        "src.monitor.scan._apply_same_day_overlay",
        lambda dm, **kw: (dm, {k: False for k in dm}, {}),
    )

    save_monitor(
        MonitorConfig(
            symbols=["000001.SZ"],
            strategy=StrategyRef(type="run_dir", run_id=run_id),
        )
    )

    client = TestClient(api_server.app, client=("127.0.0.1", 50000))

    # 1. Save personal portfolio via PUT /monitor/my-portfolio
    put_res = client.put(
        "/monitor/my-portfolio",
        json={
            "total_capital": 150_000.0,
            "max_positions": 2,
            "max_stop_loss_pct": 0.10,
            "risk_per_trade_pct": 0.015,
            "positions": [{"symbol": "000001", "shares": 1000, "cost_price": 13.5}],
        },
    )
    assert put_res.status_code == 200, put_res.text
    assert put_res.json()["portfolio"]["positions"][0]["symbol"] == "000001.SZ"

    # 2. Run 16:30 daily-close routine via POST /monitor/daily-close
    close_res = client.post(
        "/monitor/daily-close",
        json={"as_of": "2026-02-04", "settle_paper_book": False},
    )
    assert close_res.status_code == 200, close_res.text
    payload = close_res.json()
    assert "次日交易计划" in payload["routine"]["digest_markdown"]
    assert payload["board"]["conviction"] is not None
    assert payload["board"]["trade_plan"] is not None

    # 3. Call Pre-Trade AI Copilot (deterministic offline mode) via POST /monitor/advisory
    adv_res = client.post(
        "/monitor/advisory",
        json={"symbol": "000002.SZ", "user_note": "盈亏比合适吗？", "use_llm": False},
    )
    assert adv_res.status_code == 200, adv_res.text
    adv = adv_res.json()
    assert adv["advisory_only"] is True
    assert adv["symbol"] == "000002.SZ"
    assert adv["journal_draft"]["symbol"] == "000002.SZ"


def test_out_of_universe_positions_and_same_day_t1_unlock_next_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression for cross-strategy combo holdings (e.g. 000100.SZ + 002049.SZ) when switching boards."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    as_of = "2026-11-30"
    exec_session = "2026-12-01"

    # Persist VRAR board that actively holds 000100.SZ at ¥4.88
    save_monitor(
        MonitorConfig(
            strategy=StrategyRef(type="run_dir", run_id="run_vrar"),
            last_scan_at="2026-11-30T02:38:30+00:00",
            holdings=[HoldingRow(symbol="000100.SZ", weight=0.2, action="hold", price=4.88)],
        )
    )

    # User views a completely different strategy (litho_168, universe = [600619.SH])
    litho_cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_litho"),
        last_scan_at="2026-11-30T02:39:30+00:00",
        holdings=[HoldingRow(symbol="600619.SH", weight=1.0, action="hold", price=15.92)],
    )
    portfolio = MyPortfolio(
        total_capital=10_000.0,
        max_positions=2,
        positions=[
            RealPosition(symbol="000100.SZ", shares=900, cost_price=4.97, buy_date="2026-11-30"),
            RealPosition(symbol="002049.SZ", shares=100, cost_price=49.72, buy_date="2026-11-30"),
        ],
    )
    data_map = {
        "600619.SH": _make_ohlcv([15.5] * 24 + [15.92]),
        "000100.SZ": _make_ohlcv([5.04] * 24 + [4.89]),
        "002049.SZ": _make_ohlcv([49.30] * 24 + [49.65]),
    }
    conv = build_conviction_summary(litho_cfg, as_of=as_of, data_map=data_map, max_focus=2)
    plan = build_trade_plan(
        litho_cfg,
        as_of=as_of,
        exec_session=exec_session,
        conviction=conv,
        portfolio=portfolio,
        data_map=data_map,
        universe_symbols={"600619.SH"},
        price_sources={"000100.SZ": "live", "002049.SZ": "live"},
    )

    by_sym = {r.symbol: r for r in plan.position_actions}
    # Neither out-of-universe stock should be falsely marked signal_exit!
    assert by_sym["000100.SZ"].action == "hold_external"
    assert by_sym["000100.SZ"].matched_strategy_run_id == "run_vrar"
    assert by_sym["000100.SZ"].in_strategy_universe is False
    assert by_sym["000100.SZ"].ref_close == 4.89
    assert by_sym["000100.SZ"].prev_close == 5.04
    assert by_sym["000100.SZ"].unrealized_pnl_pct == pytest.approx((4.89 - 4.97) / 4.97, abs=1e-4)
    # T+1 locked today (0), unlocked on target exec_session 2026-12-01 (900)!
    assert by_sym["000100.SZ"].today_sellable_shares == 0
    assert by_sym["000100.SZ"].sellable_shares == 900

    assert by_sym["002049.SZ"].action == "hold_external"
    assert by_sym["002049.SZ"].in_strategy_universe is False
    assert by_sym["002049.SZ"].ref_close == 49.65
    assert by_sym["002049.SZ"].unrealized_pnl_pct == pytest.approx((49.65 - 49.72) / 49.72, abs=1e-4)
    assert by_sym["002049.SZ"].today_sellable_shares == 0
    assert by_sym["002049.SZ"].sellable_shares == 100

    # Both slots are genuinely occupied -> 0 slots available!
    assert plan.slots_available == 0

    # Conversely, if 002049.SZ IS inside the active strategy's universe and scanned flat -> genuine signal_exit!
    mem_cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_memory"),
        last_scan_at="2026-11-30T02:45:00+00:00",
        holdings=[],
    )
    mem_plan = build_trade_plan(
        mem_cfg,
        as_of=as_of,
        exec_session=exec_session,
        conviction=build_conviction_summary(mem_cfg, as_of=as_of, data_map=data_map, max_focus=2),
        portfolio=portfolio,
        data_map=data_map,
        universe_symbols={"002049.SZ", "688008.SH"},
    )
    mem_by_sym = {r.symbol: r for r in mem_plan.position_actions}
    assert mem_by_sym["002049.SZ"].action == "signal_exit"
    assert mem_by_sym["002049.SZ"].planned_shares == 100
    assert mem_by_sym["000100.SZ"].action == "hold_external"


def test_conviction_loads_sector_ranks_from_real_market_pick_member_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: conviction must read members/<YYYY-MM-DD>/<BK>.json written by boards.py."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from src.market_pick.models import BoardScore, MarketPickResult
    from src.market_pick.store import market_pick_dir, save_day_snapshot
    from src.monitor.conviction import _load_cached_sector_ranks

    as_of = "2026-11-24"
    save_day_snapshot(
        MarketPickResult(
            as_of=as_of,
            scanned_at=f"{as_of}T08:00:00+00:00",
            market_regime="chop",
            stance="full",
            boards=[
                BoardScore(bk="BK1715", name="趋势股", board_type="concept", rank=1),
                BoardScore(bk="BK1615", name="金属铜", board_type="industry", rank=2),
                BoardScore(bk="BK0438", name="食品饮料", board_type="industry", rank=3),
            ],
        )
    )
    day_dir = market_pick_dir() / "members" / "2026-11-20"
    day_dir.mkdir(parents=True)
    (day_dir / "BK1715.json").write_text('["600362.SH"]', encoding="utf-8")
    (day_dir / "BK1615.json").write_text('["600362.SH", "000630.SZ"]', encoding="utf-8")
    (day_dir / "BK0438.json").write_text('["600519.SH"]', encoding="utf-8")

    ranks = _load_cached_sector_ranks(as_of)
    # Price-tag board 趋势股 is skipped; 600362.SH maps to 金属铜 (#2 of 2 non-tag boards).
    assert ranks["600362.SH"][0] == "金属铜"
    assert ranks["600362.SH"][1] == 2
    assert ranks["600519.SH"][0] == "食品饮料"


def test_daily_close_targeted_run_preserves_active_board_and_batch_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sequential post-close review scans target run_id while keeping active board synced."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("API_AUTH_KEY", raising=False)
    monkeypatch.setattr(api_server, "_API_KEY", "")

    runs_root = tmp_path / "runs"
    monkeypatch.setattr("src.api.helpers.RUNS_DIR", runs_root)
    monkeypatch.setattr("src.monitor.scan.RUNS_DIR", runs_root)

    def _create_run(rid: str, codes: list[str], *, archived: bool = False) -> None:
        rdir = runs_root / rid
        (rdir / "code").mkdir(parents=True)
        (rdir / "code" / "signal_engine.py").write_text(
            "\n".join(
                [
                    "import pandas as pd",
                    "class SignalEngine:",
                    "    def generate(self, data_map):",
                    "        return {c: pd.Series(0.5, index=df.index) for c, df in data_map.items()}",
                ]
            ),
            encoding="utf-8",
        )
        (rdir / "config.json").write_text(
            json.dumps({"source": "auto", "interval": "1D", "codes": codes}),
            encoding="utf-8",
        )
        if archived:
            (rdir / "ARCHIVED").write_text("retired", encoding="utf-8")

    _create_run("20260201_010000_run_a", ["000001.SZ"])
    _create_run("20260202_010000_run_b", ["300750.SZ"])
    _create_run("20260203_010000_run_arch", ["600519.SH"], archived=True)

    frame = _make_ohlcv([20.0 + 0.2 * i for i in range(25)])
    monkeypatch.setattr(
        "src.monitor.scan._fetch_universe_ohlcv",
        lambda universe, **kw: ({s: frame.copy() for s in universe}, {}),
    )
    monkeypatch.setattr(
        "src.monitor.scan._apply_same_day_overlay",
        lambda dm, **kw: (dm, {k: False for k in dm}, {}),
    )

    from src.daily_routine import list_usable_strategy_run_ids, run_batch_daily_close_routine
    from src.monitor.store import get_active_board_id, load_board

    usable_ids = list_usable_strategy_run_ids(runs_root=runs_root)
    assert usable_ids == ["20260202_010000_run_b", "20260201_010000_run_a"]

    # Active board is run_a
    save_monitor(
        MonitorConfig(
            symbols=["000001.SZ"],
            strategy=StrategyRef(type="run_dir", run_id="20260201_010000_run_a"),
        )
    )
    assert get_active_board_id() == "run_20260201_010000_run_a"

    client = TestClient(api_server.app, client=("127.0.0.1", 50000))
    res_b = client.post(
        "/monitor/daily-close",
        json={
            "as_of": "2026-02-04",
            "run_id": "20260202_010000_run_b",
            "preserve_active": True,
            "settle_paper_book": False,
        },
    )
    assert res_b.status_code == 200, res_b.text
    body = res_b.json()
    assert body["routine"]["run_id"] == "20260202_010000_run_b"
    assert body["scanned_board"]["strategy"]["run_id"] == "20260202_010000_run_b"
    assert body["scanned_board"]["holdings"][0]["symbol"] == "300750.SZ"
    # Active board stayed on run_a!
    assert body["board"]["strategy"]["run_id"] == "20260201_010000_run_a"
    assert get_active_board_id() == "run_20260201_010000_run_a"
    assert load_board("run_20260202_010000_run_b").last_scan_at is not None

    # Batch routine scans all usable runs and is fail-soft on an invalid run_id
    batch = run_batch_daily_close_routine(
        run_ids=["20260201_010000_run_a", "nonexistent_run", "20260202_010000_run_b"],
        as_of="2026-02-04",
        settle_paper_book=False,
        runs_root=runs_root,
    )
    assert batch["total"] == 3
    assert batch["succeeded"] == 2
    assert batch["failed"] == 1


def test_bear_climate_blocks_virtual_hold_from_becoming_new_buy_focus_and_builds_pool_ambush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fixes 600862.SH bear-market penetration + verifies full-pool vanguards & 25d second-wave ambush."""
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("DATA_LAKE_ROOT", str(tmp_path / "lake"))

    from src.data.dragon_tiger import save_dragon_tiger
    from src.data.hot_rank import build_hot_rank_frame, save_hot_rank
    from src.data.registry import spec
    from src.process.models import Decision

    idx = pd.bdate_range("2026-11-02", periods=35)
    as_of = idx[-1].date().isoformat()  # 2026-12-18

    def _df_with_vol(closes: list[float], vols: list[float]) -> pd.DataFrame:
        arr = np.asarray(closes, dtype=float)
        return pd.DataFrame(
            {
                "open": arr * 0.996,
                "high": arr * 1.012,
                "low": arr * 0.988,
                "close": arr,
                "volume": np.asarray(vols, dtype=float),
            },
            index=idx,
        )

    # Quiet virtual holding 600862.SH: gentle uptrend, shrinking volume on last bar
    quiet_c = [24.0 + 0.08 * i for i in range(34)] + [26.6]
    quiet_v = [200_000.0] * 34 + [90_000.0]

    # 300666.SZ: Institutional accumulation 8 sessions ago, now cooled on shrinking volume near MA20 -> ready_ambush!
    amb_c = [50.0 + 0.15 * i for i in range(27)] + [56.5, 56.0, 55.4, 54.8, 54.5, 54.3, 54.4, 54.5]
    amb_v = [300_000.0] * 26 + [900_000.0] + [260_000.0, 220_000.0, 190_000.0, 170_000.0, 150_000.0, 140_000.0, 130_000.0, 120_000.0]

    # 000158.SZ: High-flyer Lhasa retail takeover yesterday -> retreat vanguard!
    ret_c = [15.0] * 30 + [16.5, 18.15, 19.97, 18.0, 16.2]
    ret_v = [400_000.0] * 30 + [1_500_000.0] * 5

    # 600410.SH: Had earlier inst_accumulation, but later retail_takeover -> invalidated from ambush_queue!
    inv_c = [12.0 + 0.05 * i for i in range(35)]
    inv_v = [250_000.0] * 35

    data_map = {
        "600862.SH": _df_with_vol(quiet_c, quiet_v),
        "300666.SZ": _df_with_vol(amb_c, amb_v),
        "000158.SZ": _df_with_vol(ret_c, ret_v),
        "600410.SH": _df_with_vol(inv_c, inv_v),
    }

    anc_date = idx[-9].date().isoformat()
    ret_date = idx[-2].date().isoformat()
    def _dt_row(**overrides: object) -> dict[str, object]:
        base: dict[str, object] = {col: 0.0 for col in spec("dragon_tiger").column_names}
        base.update(
            {
                "symbol": "",
                "date": anc_date,
                "name": "",
                "reason": "涨幅偏离",
                "is_three_day_board": False,
                "seat_count": 10,
                "inst_seat_count": 0,
                "lhasa_buy_seat_count": 0,
                "top_buy_seat": "机构专用",
                "top_sell_seat": "普通营业部",
                "seat_structure": "inst_accumulation",
                "source": "eastmoney",
                "vintage": pd.Timestamp("2026-12-18"),
            }
        )
        base.update(overrides)
        return base

    dt_rows = pd.DataFrame(
        [
            _dt_row(
                symbol="300666.SZ",
                date=anc_date,
                name="江丰电子",
                close=56.5,
                pct_chg=11.2,
                billboard_buy=2.6e8,
                billboard_sell=0.7e8,
                billboard_net=1.9e8,
                inst_buy=2.1e8,
                inst_sell=0.2e8,
                inst_net=1.9e8,
                inst_seat_count=3,
                seat_structure="inst_accumulation",
            ),
            _dt_row(
                symbol="000158.SZ",
                date=ret_date,
                name="常山北明",
                close=18.0,
                pct_chg=-9.86,
                billboard_buy=3.0e8,
                billboard_sell=6.2e8,
                billboard_net=-3.2e8,
                inst_sell=1.2e8,
                inst_net=-1.2e8,
                lhasa_buy=2.1e8,
                lhasa_sell=0.8e8,
                lhasa_net=1.3e8,
                lhasa_buy_ratio=0.70,
                lhasa_buy_seat_count=4,
                seat_structure="retail_takeover",
            ),
            _dt_row(
                symbol="600410.SH",
                date=anc_date,
                name="华胜天成",
                close=13.0,
                pct_chg=10.0,
                billboard_net=0.8e8,
                inst_net=0.8e8,
                seat_structure="inst_accumulation",
            ),
            _dt_row(
                symbol="600410.SH",
                date=ret_date,
                name="华胜天成",
                close=13.5,
                pct_chg=-8.5,
                billboard_net=-2.5e8,
                inst_net=-0.9e8,
                lhasa_buy_ratio=0.73,
                seat_structure="retail_takeover",
            ),
        ]
    )
    save_dragon_tiger(dt_rows)
    save_hot_rank(
        build_hot_rank_frame(
            [{"symbol": "000158.SZ", "rank": 2, "name": "常山北明", "pct_chg": -9.86}],
            trade_date=as_of,
        )
    )

    cfg = MonitorConfig(
        strategy=StrategyRef(type="run_dir", run_id="run_bear_test"),
        holdings=[HoldingRow(symbol="600862.SH", weight=0.10, action="hold", price=26.6)],
        suggestions=[
            MonitorSuggestion(
                symbol="600862.SH",
                action="hold",
                position="long",
                reason="virtual_hold",
                as_of=as_of,
                price=26.6,
                tradable=True,
            )
        ],
        decision=Decision.from_dict(
            {
                "stance": "half",
                "gross_cap": 0.5,
                "overlays_raw": {"market_regime": "bear", "horizons": {"long": "bear"}},
            }
        ),
        validation_gate={"passed": True, "reasons": []},
        tradable=True,
    )

    conv = build_conviction_summary(
        cfg,
        as_of=as_of,
        data_map=data_map,
        sector_ranks={"600862.SH": ("航天航空", 3, 80)},
        max_focus=3,
    )
    assert conv.stance == "defensive"
    assert conv.climate_veto == "market_bear"
    item_862 = next(x for x in conv.items if x.symbol == "600862.SH")
    assert item_862.micro_baseline is not None
    assert "近15日无龙虎榜" in item_862.micro_baseline
    assert "距异动线" in item_862.micro_baseline

    # Check pool_microstructure radar!
    pm = conv.pool_microstructure
    assert pm is not None
    assert pm["pool_mood"] == "retreating"
    assert pm["retreat_count_10d"] == 2
    vg_syms = {v["symbol"]: v for v in pm["vanguards"]}
    assert vg_syms["000158.SZ"]["role"] == "retreat"
    assert vg_syms["000158.SZ"]["hot_rank"] == 2

    # 300666.SZ is ready_ambush, while 600410.SH was invalidated by subsequent retail_takeover!
    amb_syms = {a["symbol"]: a for a in pm["ambush_queue"]}
    assert "300666.SZ" in amb_syms
    assert amb_syms["300666.SZ"]["stage"] == "ready_ambush"
    assert "600410.SH" not in amb_syms

    # Empty real account -> MUST NOT emit buy_focus during climate_veto! Emits climate_wait_watch (0 shares).
    empty_book = MyPortfolio(total_capital=200_000.0, max_positions=3, positions=[])
    plan_empty = build_trade_plan(
        cfg,
        as_of=as_of,
        exec_session="2026-12-21",
        conviction=conv,
        portfolio=empty_book,
        data_map=data_map,
    )
    assert len(plan_empty.entry_plans) == 1
    assert plan_empty.entry_plans[0].symbol == "600862.SH"
    assert plan_empty.entry_plans[0].action == "climate_wait_watch"
    assert plan_empty.entry_plans[0].planned_shares == 0
    assert "大盘气候偏空否决新开仓" in plan_empty.summary_note

    # Advisory also agrees 100%: wait_skip, zero-share watch discipline
    cfg.conviction = conv.to_dict()
    cfg.trade_plan = plan_empty.to_dict()
    adv = generate_symbol_advisory(cfg, "600862.SH", as_of=as_of, use_llm=False, portfolio=empty_book)
    assert adv.verdict == "wait_skip"
    assert "气候禁开" in adv.verdict_label

    # Already held in real account -> managed normally via hold_keep
    held_book = MyPortfolio(
        total_capital=200_000.0,
        max_positions=3,
        positions=[RealPosition(symbol="600862.SH", shares=1000, cost_price=25.5, buy_date="2026-12-10")],
    )
    plan_held = build_trade_plan(
        cfg,
        as_of=as_of,
        exec_session="2026-12-21",
        conviction=conv,
        portfolio=held_book,
        data_map=data_map,
    )
    assert len(plan_held.entry_plans) == 0
    assert len(plan_held.position_actions) == 1
    assert plan_held.position_actions[0].action == "hold_keep"




