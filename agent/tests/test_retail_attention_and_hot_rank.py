"""Offline unit tests for retail attention crowding, volume-price exhaustion, and ``hot_rank`` lake dataset."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from src.config.accessor import reset_env_config
from src.data import bars as bar_store
from src.data import catalog, hot_rank, ingest
from src.data.event_risk import assess_event_risks
from src.data.retail_attention import (
    compute_panel_retail_attention,
    compute_symbol_retail_attention,
)
from src.tools import build_registry
from src.tools.hot_stock_tool import HotStockAttentionTool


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


def _make_bars(
    opens: list[float],
    highs: list[float],
    lows: list[float],
    closes: list[float],
    volumes: list[float],
    *,
    start: str = "2026-03-02",
) -> pd.DataFrame:
    idx = pd.bdate_range(start, periods=len(closes))
    return pd.DataFrame(
        {
            "open": np.asarray(opens, dtype=float),
            "high": np.asarray(highs, dtype=float),
            "low": np.asarray(lows, dtype=float),
            "close": np.asarray(closes, dtype=float),
            "volume": np.asarray(volumes, dtype=float),
        },
        index=idx,
    )


class TestRetailAttentionEngine:
    def test_climax_exhaustion_and_double_trap_with_lhasa_or_hot_rank(self) -> None:
        # 25 quiet sessions around 10.0 on vol 100k, then surge to 13.5 (+35% above MA20)
        # followed by a 4.5x volume wide bearish upper-shadow distribution bar!
        n_base = 25
        c_list = [10.0] * n_base + [11.0, 12.1, 13.3, 13.0]
        o_list = [9.95] * n_base + [10.2, 11.2, 12.3, 13.8]
        h_list = [10.1] * n_base + [11.0, 12.1, 13.3, 14.3]
        l_list = [9.85] * n_base + [10.1, 11.1, 12.2, 12.8]
        v_list = [100_000.0] * n_base + [180_000.0, 220_000.0, 260_000.0, 450_000.0]
        df = _make_bars(o_list, h_list, l_list, c_list, v_list)
        as_of = df.index[-1].strftime("%Y-%m-%d")

        snap = compute_symbol_retail_attention("000158.SZ", df, as_of=as_of)
        assert snap is not None
        assert snap.state == "climax_exhaustion"
        assert snap.abn_vol_ratio == pytest.approx(4.5)
        assert snap.double_retail_trap is False

        # Cross-confirmed by Top-10 popularity rank OR Lhasa retail takeover -> double_retail_trap!
        snap_hr = compute_symbol_retail_attention("000158.SZ", df, as_of=as_of, hot_rank=3)
        assert snap_hr is not None
        assert snap_hr.double_retail_trap is True

        snap_dt = compute_symbol_retail_attention(
            "000158.SZ",
            df,
            as_of=as_of,
            dt_record={"seat_structure": "retail_takeover", "lhasa_buy_ratio": 0.42},
        )
        assert snap_dt is not None
        assert snap_dt.double_retail_trap is True

        # Vectorized panel helper agrees on climax_exhaustion at last row, and ignores future bars
        panel_res = compute_panel_retail_attention(
            pd.DataFrame({"000158.SZ": df["close"]}),
            pd.DataFrame({"000158.SZ": df["open"]}),
            pd.DataFrame({"000158.SZ": df["high"]}),
            pd.DataFrame({"000158.SZ": df["low"]}),
            pd.DataFrame({"000158.SZ": df["volume"]}),
        )
        assert bool(panel_res["climax_exhaustion"].iloc[-1, 0]) is True

        # Strict causality check: appending future crash bars must not alter snapshot at `mid_as_of`
        mid_as_of = df.index[20].strftime("%Y-%m-%d")
        s1 = compute_symbol_retail_attention("000158.SZ", df.iloc[:21], as_of=mid_as_of)
        s2 = compute_symbol_retail_attention("000158.SZ", df, as_of=mid_as_of)
        assert s1 == s2

    def test_attention_ebbing_detects_trapped_5d_fomo_buyers(self) -> None:
        # 25 quiet bars at 10.0 (vol 100k), then 3 huge 5x volume hype bars around 13.0..13.6,
        # then drops sharply to 11.8 (well below 5-day high-volume VWAP ~13.0 -> recent buyers trapped!)
        n_base = 25
        c_list = [10.0] * n_base + [12.5, 13.4, 13.5, 12.6, 11.7]
        o_list = [9.95] * n_base + [11.2, 12.7, 13.3, 13.2, 12.4]
        h_list = [10.1] * n_base + [12.6, 13.5, 13.7, 13.3, 12.5]
        l_list = [9.9] * n_base + [11.1, 12.6, 13.1, 12.5, 11.6]
        v_list = [100_000.0] * n_base + [350_000.0, 500_000.0, 480_000.0, 220_000.0, 180_000.0]
        df = _make_bars(o_list, h_list, l_list, c_list, v_list)
        as_of = df.index[-1].strftime("%Y-%m-%d")

        snap = compute_symbol_retail_attention("300750.SZ", df, as_of=as_of, hot_rank=8)
        assert snap is not None
        assert snap.state == "attention_ebbing"
        assert (snap.avg_5d_buyer_pnl or 0.0) <= -0.05
        assert snap.double_retail_trap is True

        flags = assess_event_risks(
            ["300750.SZ"],
            as_of=as_of,
            data_map={"300750.SZ": df},
            events=[],
            hot_ranks={"300750.SZ": {"rank": 8}},
        )
        assert any(f.startswith("veto:人气过热与散户接盘退潮共振") for f in flags["300750.SZ"])


class TestHotRankLakeAndTool:
    def test_ingest_refuses_historical_backdate_and_writes_clean_catalog(
        self,
        isolated_lake: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "src.data.hub.resolve_as_of",
            lambda **kw: type("AsOfStub", (), {"date": "2026-12-17", "settled": True})(),
        )
        monkeypatch.setattr(
            "src.data.ingest.hot_rank.fetch_live_hot_rank",
            lambda: (
                [
                    {"symbol": "SZ002467", "rank": 1, "rank_change": 0, "name": "二六三", "close": 7.45, "pct_chg": 10.04},
                    {"symbol": "SZ000158", "rank": 2, "rank_change": 5, "name": "常山北明", "close": 18.40, "pct_chg": -9.76},
                    {"symbol": "SH600519", "rank": 35, "rank_change": -3, "name": "贵州茅台", "close": 1480.0, "pct_chg": 0.85},
                ],
                "eastmoney+akshare",
            ),
        )

        # 1. Attempting to backdate live hot_rank onto 2025-01-01 must refuse to write!
        bad = ingest.run("hot_rank", end="2025-01-01")
        assert bad["report"]["rows"] == 0
        assert any("拒绝回写历史日期" in n for n in bad["report"]["notes"])

        # 2. Settled today write succeeds with zero schema drift & zero check violations:
        good = ingest.run("hot_rank", refresh=True)
        assert good["status"] == "done"
        assert good["report"]["rows"] == 3

        manifest = catalog.rebuild("hot_rank")
        assert manifest["rows"] == 3
        assert manifest["quality"]["dup_keys"] == 0
        assert manifest["schema_drift"] == {"missing": [], "extra": []}
        assert all(c["violations"] == 0 for c in manifest["quality"]["checks"])

        # 3. Auto-discovered HotStockAttentionTool lists lake leaderboard & single-symbol 4-way diagnosis:
        reg = build_registry()
        assert reg.get("get_hot_stock_attention") is not None

        tool = HotStockAttentionTool()
        list_out = json.loads(tool.execute(date="2026-12-17", top_n=10, use_lake=True))
        assert list_out["ok"] is True
        assert list_out["source"] == "lake"
        assert list_out["data"]["items"][0]["symbol"] == "002467.SZ"
        assert list_out["data"]["items"][0]["heat_tier"] == "top10_mania"

        # Save bars for 000158.SZ so single-symbol 4-way diagnosis populates retail_attention + regulatory:
        n = 28
        bars_000158 = _make_bars(
            [15.0] * (n - 1) + [19.8],
            [15.3] * (n - 1) + [20.1],
            [14.8] * (n - 1) + [18.4],
            [15.1] * (n - 1) + [18.4],
            [100_000.0] * (n - 1) + [420_000.0],
            start="2026-11-10",
        )
        bar_store.save_bars({"000158.SZ": bars_000158}, "1d")

        diag_out = json.loads(tool.execute(date="2026-12-17", code="000158", use_lake=True))
        assert diag_out["ok"] is True
        assert diag_out["data"]["hot_rank"]["rank"] == 2
        assert diag_out["data"]["retail_attention"] is not None
        assert diag_out["data"]["regulatory"] is not None
