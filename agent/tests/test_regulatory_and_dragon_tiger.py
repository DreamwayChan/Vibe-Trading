"""Offline unit tests for regulatory distance engine and Dragon-Tiger lake pipeline.

Verifies:
1. ``src.data.regulatory``:
   - 12% ST / 20% main / 30% ChiNext & STAR / 40% BSE short-term abnormal thresholds;
   - ``room_to_abn_next`` dodge zone ("绕异动控盘") and ``room_to_severe_10d`` ("逼近10日100%重点监管");
   - 10-session ``in_regulation`` window + 5-session ``post_regulation_strong`` (二波) vs ``post_regulation_broken``;
   - Split / ``adj_factor`` immunity and strict causality (future bars ignored).
2. ``src.data.dragon_tiger`` & ``src.data.ingest.dragon_tiger``:
   - 5-class brokerage seat classifier (机构 / 北向 / 东财拉萨散户营 / 游资量化 / 普通营业部);
   - Same-day 1-day vs 3-day board deduplication and multi-reason seat deduplication (zero double-counting);
   - ``retail_takeover`` vs ``inst_accumulation`` vs ``hotmoney_relay`` vs ``net_distribution``;
   - End-to-end ``ingest.run("dragon_tiger")`` -> ``catalog.rebuild("dragon_tiger")`` with zero schema drift & 0 check violations;
   - Downstream ``assess_event_risks`` + ``build_conviction_summary`` veto & ``info:`` evidence routing + ``DragonTigerTool(use_lake=True)``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.config.accessor import reset_env_config
from src.data import catalog, dragon_tiger, ingest
from src.data.event_risk import assess_event_risks
from src.data.regulatory import (
    assess_batch_regulatory,
    compute_symbol_regulatory_snapshot,
    short_abnormal_threshold,
)
from src.monitor.conviction import build_conviction_summary
from src.monitor.models import HoldingRow, MonitorConfig, MonitorSuggestion, StrategyRef
from src.tools.dragon_tiger_tool import DragonTigerTool


@pytest.fixture
def isolated_lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    lake_dir = tmp_path / "lake"
    monkeypatch.setenv("VIBE_TRADING_LAKE_ROOT", str(lake_dir))
    monkeypatch.setenv("VIBE_TRADING_CALENDAR_OFFLINE", "1")
    reset_env_config()
    ingest._reset_for_tests()
    yield lake_dir
    ingest._reset_for_tests()
    reset_env_config()


def _bars_from_closes(closes: list[float], *, start: str = "2026-03-02", adj_factor: list[float] | None = None) -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=len(closes))
    arr = np.asarray(closes, dtype=float)
    data: dict[str, Any] = {
        "open": arr * 0.99,
        "high": arr * 1.01,
        "low": arr * 0.98,
        "close": arr,
        "volume": 200_000.0,
    }
    if adj_factor is not None:
        data["adj_factor"] = np.asarray(adj_factor, dtype=float)
    return pd.DataFrame(data, index=idx)


class TestRegulatoryEngine:
    def test_board_thresholds(self) -> None:
        assert short_abnormal_threshold("600519.SH") == pytest.approx(0.20)
        assert short_abnormal_threshold("000001.SZ") == pytest.approx(0.20)
        assert short_abnormal_threshold("300750.SZ") == pytest.approx(0.30)
        assert short_abnormal_threshold("688981.SH") == pytest.approx(0.30)
        assert short_abnormal_threshold("830799.BJ") == pytest.approx(0.40)
        assert short_abnormal_threshold("600001.SH", is_st=True) == pytest.approx(0.12)
        assert short_abnormal_threshold("*ST某某") == pytest.approx(0.12)

    def test_dodge_zone_and_near_severe_100pct_line(self) -> None:
        # 1. Main board stock up +14% over prior 2 days (10.0 -> 10.7 -> 11.4):
        # To hit +20% cumulative over 2 or 3 days (12.0), tomorrow needs 12.0/11.4 - 1 = +5.26% (< 10% band -> dodge zone!)
        closes_dodge = [10.0] * 12 + [10.7, 11.4]
        df_dodge = _bars_from_closes(closes_dodge)
        as_of = df_dodge.index[-1].strftime("%Y-%m-%d")
        snap = compute_symbol_regulatory_snapshot("600111.SH", df_dodge, as_of=as_of)
        assert snap is not None
        assert snap.near_abn_dodge_zone is True
        assert snap.room_to_abn_next == pytest.approx(12.0 / 11.4 - 1.0, abs=1e-3)

        # 2. Stock up +86% over 9 sessions (10.0 -> ... -> 18.6): one more 10% limit-up crosses +100%!
        closes_near_sev = [10.0] * 5 + list(np.geomspace(10.0, 18.6, 10))
        df_sev = _bars_from_closes(closes_near_sev)
        snap_sev = compute_symbol_regulatory_snapshot(
            "000888.SZ",
            df_sev,
            as_of=df_sev.index[-1].strftime("%Y-%m-%d"),
        )
        assert snap_sev is not None
        assert snap_sev.near_severe_regulation is True
        assert snap_sev.reg_status == "near_severe"
        assert (snap_sev.room_to_severe_10d or 1.0) <= 0.10

    def test_in_regulation_and_post_regulation_second_wave_vs_broken(self) -> None:
        # Surges from 10.0 to 21.0 in 10 sessions (+110% -> triggers 10-session regulation window at index 14!)
        ramp = [10.0] * 5 + list(np.geomspace(10.0, 21.0, 11))[1:]  # len = 15, ramp[14]/ramp[4] = 2.10 (+110%)
        # Hold strong around 21.2..22.0 for 9 more sessions (inside 10-day window) + 2 post-regulation sessions
        strong_tail = [20.6, 20.8, 21.0, 20.9, 21.1, 21.3, 21.2, 21.5, 21.6, 21.9, 22.4]
        df_strong = _bars_from_closes(ramp + strong_tail)

        # At trigger + 4 sessions -> still inside 10-day regulation window
        in_reg_date = df_strong.index[14 + 4].strftime("%Y-%m-%d")
        snap_in = compute_symbol_regulatory_snapshot("002001.SZ", df_strong, as_of=in_reg_date)
        assert snap_in is not None
        assert snap_in.reg_status == "in_regulation"
        assert snap_in.reg_window_day == 5

        # At trigger + 11 sessions -> exited 10-day window with shallow pullback & above MA10 -> post_regulation_strong!
        post_strong_date = df_strong.index[14 + 11].strftime("%Y-%m-%d")
        snap_post_ok = compute_symbol_regulatory_snapshot("002001.SZ", df_strong, as_of=post_strong_date)
        assert snap_post_ok is not None
        assert snap_post_ok.reg_status == "post_regulation_strong"

        # Contrast: stock collapses -22% during/after regulation -> post_regulation_broken!
        broken_tail = [20.0, 19.2, 18.5, 18.0, 17.5, 17.2, 17.0, 16.8, 16.6, 16.4, 16.2]
        df_broken = _bars_from_closes(ramp + broken_tail)
        snap_post_bad = compute_symbol_regulatory_snapshot("002001.SZ", df_broken, as_of=post_strong_date)
        assert snap_post_bad is not None
        assert snap_post_bad.reg_status == "post_regulation_broken"

    def test_adj_factor_split_immunity_and_strict_causality(self) -> None:
        # 2-for-1 reverse-like raw jump offset by adj_factor halving -> true return is 0%, must NOT trigger severe regulation!
        raw_closes = [10.0] * 12 + [20.5] * 3
        adj = [2.0] * 12 + [1.0] * 3
        df_split = _bars_from_closes(raw_closes, adj_factor=adj)
        as_of_mid = df_split.index[11].strftime("%Y-%m-%d")
        as_of_end = df_split.index[-1].strftime("%Y-%m-%d")

        snap_end = compute_symbol_regulatory_snapshot("600519.SH", df_split, as_of=as_of_end)
        assert snap_end is not None
        assert snap_end.reg_status == "none"
        assert abs(snap_end.dev_10d or 0.0) < 0.05

        # Appending massive future +200% bars after as_of_mid must NOT leak into snapshot at as_of_mid!
        df_future = _bars_from_closes([10.0] * 12 + [25.0, 30.0, 35.0])
        snap_before = compute_symbol_regulatory_snapshot("600000.SH", df_future.iloc[:12], as_of=as_of_mid)
        snap_with_future = compute_symbol_regulatory_snapshot("600000.SH", df_future, as_of=as_of_mid)
        assert snap_before == snap_with_future

        batch = assess_batch_regulatory(["600519.SH", "000300.SH"], {"600519.SH": df_split}, as_of=as_of_end)
        assert "600519.SH" in batch and "000300.SH" not in batch


class TestDragonTigerLakeAndRiskIntegration:
    def test_seat_classification(self) -> None:
        assert dragon_tiger.classify_seat("机构专用") == "institution"
        assert dragon_tiger.classify_seat("深股通专用") == "northbound"
        assert dragon_tiger.classify_seat("沪股通专用") == "northbound"
        assert dragon_tiger.classify_seat("东方财富证券股份有限公司拉萨团结路第二证券营业部") == "retail_lhasa"
        assert dragon_tiger.classify_seat("东方财富证券股份有限公司拉萨东环路第一证券营业部") == "retail_lhasa"
        assert dragon_tiger.classify_seat("国盛证券有限责任公司宁波桑田路证券营业部") == "quant_hotmoney"
        assert dragon_tiger.classify_seat("中国国际金融股份有限公司上海分公司") == "quant_hotmoney"
        assert dragon_tiger.classify_seat("某地方普通证券营业部") == "other_broker"

    def test_deduplicates_1day_vs_3day_and_multi_reason_seats(self) -> None:
        # 000001 triggers TWO 1-day reasons AND ONE 3-day reason on the same session!
        # 600519 triggers ONLY a 1-day institutional buy board.
        appearances = [
            {
                "SECURITY_CODE": "000001",
                "SECURITY_NAME_ABBR": "某热门股",
                "CLOSE_PRICE": 15.0,
                "CHANGE_RATE": -6.5,
                "BILLBOARD_BUY_AMT": 1.0e8,
                "BILLBOARD_SELL_AMT": 1.8e8,
                "BILLBOARD_NET_AMT": -8.0e7,
                "ACCUM_AMOUNT": 9.0e8,
                "EXPLANATION": "日跌幅偏离值达7%",
            },
            {
                "SECURITY_CODE": "000001",
                "SECURITY_NAME_ABBR": "某热门股",
                "CLOSE_PRICE": 15.0,
                "CHANGE_RATE": -6.5,
                "BILLBOARD_BUY_AMT": 1.0e8,
                "BILLBOARD_SELL_AMT": 1.8e8,
                "BILLBOARD_NET_AMT": -8.0e7,
                "ACCUM_AMOUNT": 9.0e8,
                "EXPLANATION": "日换手率达20%",
            },
            {
                "SECURITY_CODE": "000001",
                "SECURITY_NAME_ABBR": "某热门股",
                "CLOSE_PRICE": 15.0,
                "CHANGE_RATE": -6.5,
                "BILLBOARD_BUY_AMT": 3.5e8,
                "BILLBOARD_SELL_AMT": 4.2e8,
                "BILLBOARD_NET_AMT": -7.0e7,
                "ACCUM_AMOUNT": 2.5e9,
                "EXPLANATION": "连续三个交易日内收盘价格跌幅偏离值累计达20%",
            },
            {
                "SECURITY_CODE": "600519",
                "SECURITY_NAME_ABBR": "机构锁仓股",
                "CLOSE_PRICE": 50.0,
                "CHANGE_RATE": 10.0,
                "BILLBOARD_BUY_AMT": 1.2e8,
                "BILLBOARD_SELL_AMT": 4.0e7,
                "BILLBOARD_NET_AMT": 8.0e7,
                "ACCUM_AMOUNT": 6.0e8,
                "EXPLANATION": "日涨幅偏离值达7%",
            },
        ]
        seats = [
            # 000001 1-day Lhasa seats (repeated under both 1-day reasons -> must be counted ONCE!)
            {
                "SECURITY_CODE": "000001",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨东环路第一证券营业部",
                "SIDE": "BUY",
                "BUY": 2.0e7,
                "SELL": 5.0e6,
                "EXPLANATION": "日跌幅偏离值达7%",
            },
            {
                "SECURITY_CODE": "000001",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨团结路第二证券营业部",
                "SIDE": "BUY",
                "BUY": 1.8e7,
                "SELL": 4.0e6,
                "EXPLANATION": "日跌幅偏离值达7%",
            },
            # Duplicate of the exact same seat under the second 1-day reason:
            {
                "SECURITY_CODE": "000001",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨东环路第一证券营业部",
                "SIDE": "BUY",
                "BUY": 2.0e7,
                "SELL": 5.0e6,
                "EXPLANATION": "日换手率达20%",
            },
            # 3-day seat row with huge 9.0e7 Lhasa buy that MUST be ignored because 1-day board exists!
            {
                "SECURITY_CODE": "000001",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨金融城南环路证券营业部",
                "SIDE": "BUY",
                "BUY": 9.0e7,
                "SELL": 1.0e7,
                "EXPLANATION": "连续三个交易日内收盘价格跌幅偏离值累计达20%",
            },
            # 600519 1-day institutional accumulation seats:
            {
                "SECURITY_CODE": "600519",
                "OPERATEDEPT_NAME": "机构专用",
                "SIDE": "BUY",
                "BUY": 4.5e7,
                "SELL": 0.0,
                "EXPLANATION": "日涨幅偏离值达7%",
            },
            {
                "SECURITY_CODE": "600519",
                "OPERATEDEPT_NAME": "深股通专用",
                "SIDE": "BUY",
                "BUY": 2.0e7,
                "SELL": 5.0e6,
                "EXPLANATION": "日涨幅偏离值达7%",
            },
        ]

        df = dragon_tiger.aggregate_session_dragon_tiger(
            appearances,
            seats,
            trade_date="2026-04-10",
            source="eastmoney",
        )
        assert len(df) == 2
        by_sym = {r["symbol"]: r for r in df.to_dict(orient="records")}

        r_lhasa = by_sym["000001.SZ"]
        assert r_lhasa["is_three_day_board"] is False
        # Only 2.0e7 + 1.8e7 = 3.8e7 counted (neither duplicated 2.0e7 nor 3-day 9.0e7 leaked!)
        assert r_lhasa["lhasa_buy"] == pytest.approx(3.8e7)
        assert r_lhasa["lhasa_buy_seat_count"] == 2
        assert r_lhasa["lhasa_buy_ratio"] == pytest.approx(0.38)
        assert r_lhasa["seat_structure"] == "retail_takeover"

        r_inst = by_sym["600519.SH"]
        assert r_inst["inst_net"] == pytest.approx(4.5e7)
        assert r_inst["north_net"] == pytest.approx(1.5e7)
        assert r_inst["seat_structure"] == "inst_accumulation"

    def test_cross_list_t0_branch_not_double_counted_and_trade_id_linked(self) -> None:
        # Simulates real Eastmoney DAILYDETAILSBUY + DAILYDETAILSSELL where a T+0 branch
        # ranks in BOTH top-5 buy and top-5 sell, each carrying full session BUY & SELL.
        apps = [
            {
                "SECURITY_CODE": "000158",
                "SECUCODE": "000158.SZ",
                "TRADE_ID": 100465385,
                "SECURITY_NAME_ABBR": "常山北明",
                "CLOSE_PRICE": 20.39,
                "CHANGE_RATE": -10.02,
                "BILLBOARD_BUY_AMT": 3.0e8,
                "BILLBOARD_SELL_AMT": 4.0e8,
                "BILLBOARD_NET_AMT": -1.0e8,
                "EXPLANATION": "日跌幅偏离值达到7%的前5只证券",
            }
        ]
        seats = [
            {
                "SECURITY_CODE": "000158",
                "TRADE_ID": "100465385",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨东环路第一证券营业部",
                "SIDE": "BUY",
                "BUY": 6.0e7,
                "SELL": 5.0e7,
            },
            {
                "SECURITY_CODE": "000158",
                "TRADE_ID": "100465385",
                "OPERATEDEPT_NAME": "东方财富证券股份有限公司拉萨东环路第一证券营业部",
                "SIDE": "SELL",
                "BUY": 6.0e7,
                "SELL": 5.0e7,
            },
            # Unrelated TRADE_ID row for another board must be ignored via TRADE_ID foreign key:
            {
                "SECURITY_CODE": "000158",
                "TRADE_ID": "999999999",
                "OPERATEDEPT_NAME": "机构专用",
                "SIDE": "BUY",
                "BUY": 9.0e8,
                "SELL": 0.0,
            },
        ]
        df = dragon_tiger.aggregate_session_dragon_tiger(apps, seats, trade_date="2026-12-16")
        row = df.iloc[0].to_dict()
        # Counted ONCE (6.0e7 buy, 5.0e7 sell), NOT 1.2e8 / 1.0e8, and unrelated TRADE_ID ignored!
        assert row["lhasa_buy"] == pytest.approx(6.0e7)
        assert row["lhasa_sell"] == pytest.approx(5.0e7)
        assert row["lhasa_buy_seat_count"] == 1
        assert row["inst_buy"] == 0.0

    def test_ingest_catalog_zero_drift_and_downstream_veto_and_tool(
        self,
        isolated_lake: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "src.data.calendar.trading_days",
            lambda s, e: [d.strftime("%Y-%m-%d") for d in pd.bdate_range(s, e)],
        )
        monkeypatch.setattr(
            "src.data.hub.resolve_as_of",
            lambda **kw: type("AsOfStub", (), {"date": "2026-04-10", "settled": True})(),
        )

        def _fake_fetch(session_iso: str):
            apps = [
                {
                    "ts_code": "300750.SZ",
                    "name": "拉萨接盘股",
                    "close": 22.0,
                    "pct_change": -5.0,
                    "l_buy": 8.0e7,
                    "l_sell": 1.3e8,
                    "net_amount": -5.0e7,
                    "amount": 6.0e8,
                    "reason": "日跌幅偏离值达7%",
                },
                {
                    "ts_code": "688981.SH",
                    "name": "机构主买股",
                    "close": 85.0,
                    "pct_change": 11.2,
                    "l_buy": 2.0e8,
                    "l_sell": 6.0e7,
                    "net_amount": 1.4e8,
                    "amount": 1.2e9,
                    "reason": "日涨幅偏离值达15%",
                },
            ]
            seats = [
                {
                    "ts_code": "300750.SZ",
                    "exalter": "东方财富证券股份有限公司拉萨团结路第一证券营业部",
                    "side": "0",
                    "buy": 1.6e7,
                    "sell": 2.0e6,
                    "reason": "日跌幅偏离值达7%",
                },
                {
                    "ts_code": "300750.SZ",
                    "exalter": "东方财富证券股份有限公司拉萨东环路第二证券营业部",
                    "side": "0",
                    "buy": 1.4e7,
                    "sell": 1.0e6,
                    "reason": "日跌幅偏离值达7%",
                },
                {
                    "ts_code": "688981.SH",
                    "exalter": "机构专用",
                    "side": "0",
                    "buy": 6.0e7,
                    "sell": 0.0,
                    "reason": "日涨幅偏离值达15%",
                },
            ]
            return apps, seats, "tushare"

        monkeypatch.setattr("src.data.ingest.dragon_tiger.fetch_session_raw", _fake_fetch)

        res = ingest.run("dragon_tiger", start="2026-04-09", end="2026-04-10")
        assert res["status"] == "done"
        assert res["report"]["rows"] == 4
        assert res["report"]["sessions"] == 2

        manifest = catalog.rebuild("dragon_tiger")
        assert manifest["rows"] == 4
        assert manifest["quality"]["dup_keys"] == 0
        assert manifest["schema_drift"] == {"missing": [], "extra": []}
        assert all(c["violations"] == 0 for c in manifest["quality"]["checks"])

        # Verify offline DragonTigerTool(use_lake=True) reads from lake with zero network calls:
        tool_out = json.loads(DragonTigerTool().execute(date="2026-04-10", code="688981.SH", use_lake=True))
        assert tool_out["ok"] is True
        assert tool_out["source"] == "lake"
        assert tool_out["data"]["seat_summary"]["seat_structure"] == "inst_accumulation"

        # Verify assess_event_risks + build_conviction_summary vetoes retail_takeover (300750.SZ)
        # while routing inst_accumulation (688981.SH) into positive evidence WITHOUT cutting safety_score!
        monkeypatch.setattr("src.data.event_risk.load_local_events", lambda: [])
        ev_flags = assess_event_risks(["300750.SZ", "688981.SH"], as_of="2026-04-10")
        assert any(f.startswith("veto:龙虎榜拉萨散户团接盘派发") for f in ev_flags["300750.SZ"])
        assert any(f.startswith("info:龙虎榜机构席位净锁仓") for f in ev_flags["688981.SH"])

        closes = [50.0 + 0.2 * i for i in range(25)]
        dm = {"300750.SZ": _bars_from_closes(closes), "688981.SH": _bars_from_closes(closes)}
        cfg = MonitorConfig(
            strategy=StrategyRef(type="run_dir", run_id="run_dt_conv"),
            holdings=[
                HoldingRow(symbol="300750.SZ", weight=0.25, action="enter", price=closes[-1]),
                HoldingRow(symbol="688981.SH", weight=0.25, action="enter", price=closes[-1]),
            ],
            suggestions=[
                MonitorSuggestion(symbol="300750.SZ", action="buy", reason="s", as_of="2026-04-10", price=closes[-1], tradable=True),
                MonitorSuggestion(symbol="688981.SH", action="buy", reason="s", as_of="2026-04-10", price=closes[-1], tradable=True),
            ],
            validation_gate={"passed": True, "reasons": []},
            tradable=True,
        )
        conv = build_conviction_summary(
            cfg,
            as_of="2026-04-10",
            data_map=dm,
            sector_ranks={"300750.SZ": ("电池", 1, 50), "688981.SH": ("半导体", 1, 50)},
            event_flags_by_symbol=ev_flags,
        )
        by_item = {it.symbol: it for it in conv.items}
        assert by_item["300750.SZ"].vetoed is True
        assert by_item["300750.SZ"].safety_score == 0.0
        assert by_item["688981.SH"].vetoed is False
        assert by_item["688981.SH"].safety_score == 1.0
        assert any("龙虎榜机构席位净锁仓" in e for e in by_item["688981.SH"].evidence)
