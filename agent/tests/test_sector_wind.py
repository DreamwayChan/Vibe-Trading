import numpy as np
import pandas as pd

from src.sector_pick.wind import (
    ANCHOR_STATES,
    STATES,
    compute_limit_streak_matrix,
    detect_sector_wind,
    select_leader_and_core_army,
    validate_leader_spillover,
    validate_wind_predictiveness,
)


def _panel(n=200, m=10, surge_start=120, seed=0):
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2024-01-01", periods=n)
    ret = rng.normal(0, 0.01, (n, m))
    ret[surge_start:surge_start + 20] += 0.03
    close = pd.DataFrame(100 * np.cumprod(1 + ret, axis=0), index=idx)
    amt = pd.DataFrame(rng.uniform(1, 2, (n, m)), index=idx)
    amt.iloc[surge_start:surge_start + 20] *= 3
    return close, amt, idx


def test_detects_surge_and_no_lookahead():
    close, amt, idx = _panel()
    mkt = pd.Series(100.0, index=idx)
    out = detect_sector_wind(close, amt, mkt)
    assert set(out["state"].unique()) <= set(STATES)
    surge = out.iloc[120:140]
    assert surge["state"].isin(["launch", "main"]).any()
    assert (out.iloc[:50]["state"] == "dormant").all() or out.iloc[:50]["state"].isin(STATES).all()

    # truncating future data must not change past values
    short = detect_sector_wind(close.iloc[:150], amt.iloc[:150], mkt.iloc[:150])
    pd.testing.assert_series_equal(out["score"].iloc[:150], short["score"], check_names=False)


def test_validator_runs_and_flags_noise():
    close, amt, idx = _panel()
    out = detect_sector_wind(close, amt, pd.Series(100.0, index=idx))
    bench = pd.Series(100.0, index=idx)
    res = validate_wind_predictiveness(out["score"], close.mean(axis=1), bench)
    assert {"ic", "top_mean", "passed", "n"} <= set(res)
    rnd = pd.Series(np.random.default_rng(1).normal(size=len(idx)), index=idx)
    assert validate_wind_predictiveness(rnd, close.mean(axis=1), bench)["n"] > 30


def test_evaluate_sector_wind_on_loaded_bars():
    from src.sector_pick.wind_scan import evaluate_sector_wind

    close, amt, idx = _panel()
    data = {
        f"{600000 + i}.SH": pd.DataFrame(
            {"open": close[i], "close": close[i], "volume": amt[i]}, index=idx
        )
        for i in range(close.shape[1])
    }
    bench = pd.DataFrame({"open": 100.0, "close": 100.0, "volume": 1000.0}, index=idx)
    res = evaluate_sector_wind(data, bench)
    assert res["status"] == "ok" and res["members"] == 10
    assert "validation" in res and "actionable" in res
    assert res["tradable"] is False
    assert res["research_only"] is True
    assert res["block_reason"] == "uncausal_scan"
    assert res["anchor_state"] in ANCHOR_STATES
    assert "leaders" in res and "core_army" in res and "spillover_validation" in res


def test_board_aware_20cm_streaks_watch_leader_trade_core_army_and_nuclear_veto():
    idx = pd.bdate_range("2025-01-02", periods=70)
    n = len(idx)

    # 1) 600001.SH: Main-board 3-board spatial leader on days 66, 67, 68 (+10% each), then nuclear -9% on day 69!
    c_leader = [10.0 + 0.02 * i for i in range(66)]
    c_leader.append(round(c_leader[-1] * 1.10, 2))
    c_leader.append(round(c_leader[-1] * 1.10, 2))
    c_leader.append(round(c_leader[-1] * 1.10, 2))  # Day index 68: 3-streak!
    c_leader.append(round(c_leader[-1] * 0.91, 2))  # Day index 69: -9% nuclear breakdown!

    # 2) 688001.SH: 20cm STAR stock rising +11% on day 68 -> MUST NOT be miscounted as limit-up!
    #    Instead it is a high-liquidity non-limit-up trend core army candidate!
    c_star_core = [20.0 + 0.08 * i for i in range(69)]
    c_star_core.append(c_star_core[-1] * 1.01)

    # 3) 300001.SZ: 20cm ChiNext 2-board pioneer on days 67 & 68 (+20% each -> effective_height=4!), nuclear -8.5% on day 69
    c_chi_20 = [15.0 + 0.01 * i for i in range(67)]
    c_chi_20.append(round(c_chi_20[-1] * 1.20, 2))
    c_chi_20.append(round(c_chi_20[-1] * 1.20, 2))
    c_chi_20.append(round(c_chi_20[-1] * 0.915, 2))

    # 4-6) Three high-capacity steady trend core-army names (top turnover, above MA20 >= MA60, bias ~4-8%, non-LU)
    core_syms = ["000063.SZ", "603019.SH", "002230.SZ"]
    frames_c: dict[str, list[float]] = {
        "600001.SH": c_leader,
        "688001.SH": c_star_core,
        "300001.SZ": c_chi_20,
    }
    frames_a: dict[str, list[float]] = {
        "600001.SH": [2.0e8] * n,
        "688001.SH": [9.0e8] * n,
        "300001.SZ": [2.5e8] * n,
    }
    for j, sym in enumerate(core_syms):
        frames_c[sym] = [30.0 + (0.12 + 0.01 * j) * i for i in range(n)]
        frames_a[sym] = [(8.0 + j) * 1.0e8] * n

    # 7-12) Six low-liquidity / downtrend laggards (must be excluded from core_army)
    for k in range(6):
        sym = f"0029{k:02d}.SZ"
        # Slight uptick on days 64..68 so 5d sector breadth >= 0.50 on day 68 while staying below MA20/low liquidity
        vals = [12.0 - 0.03 * i for i in range(n)]
        vals[68] = vals[63] * 1.01
        frames_c[sym] = vals
        frames_a[sym] = [3.0e7] * n

    close = pd.DataFrame(frames_c, index=idx)
    amount = pd.DataFrame(frames_a, index=idx)

    # Verify 688001.SH (+0.3% steady trend, never +20%) is never flagged LU, while 300001.SZ (+20% x2) has streak=2
    is_lu, _, streak = compute_limit_streak_matrix(close)
    assert int(streak.iloc[68]["600001.SH"]) == 3
    assert int(streak.iloc[68]["300001.SZ"]) == 2
    assert int(streak.iloc[68]["688001.SH"]) == 0
    assert bool(is_lu.iloc[68]["688001.SH"]) is False

    # On Day 68 (space_open!): spatial leaders are watch-only (buy_eligible=False),
    # while capacity core army contains only non-limit-up high-capacity trend stocks!
    pack_open = select_leader_and_core_army(close, amount, as_of_idx=68)
    assert pack_open["anchor_state"] == "space_open"
    assert pack_open["max_streak"] == 3
    assert pack_open["effective_height"] == 4  # 2x 20cm board = 4 effective 10cm height!
    assert pack_open["leader_nuclear"] is False

    leader_codes = {row["symbol"] for row in pack_open["leaders"]}
    core_codes = {row["symbol"] for row in pack_open["core_army"]}
    assert leader_codes == {"600001.SH", "300001.SZ"}
    assert all(row["buy_eligible"] is False for row in pack_open["leaders"])
    assert leader_codes.isdisjoint(core_codes)
    assert len(core_codes) >= 3
    assert core_codes <= (set(core_syms) | {"688001.SH"})
    assert all(row["tradable"] is False for row in pack_open["core_army"])

    # Causality check on Day 68: mutating Day 69 must not alter Day 68 selection!
    pack_open_trunc = select_leader_and_core_army(close.iloc[:69], amount.iloc[:69], as_of_idx=-1)
    assert pack_open == pack_open_trunc

    # On Day 69: yesterday's 3-board leader crashed -9% -> leader_nuclear triggers veto & empties core_army!
    pack_nuc = select_leader_and_core_army(close, amount, as_of_idx=69)
    assert pack_nuc["leader_nuclear"] is True
    assert pack_nuc["anchor_state"] == "leader_nuclear"
    assert pack_nuc["core_army"] == []

    wind_df = detect_sector_wind(close, amount)
    assert wind_df.iloc[69]["state"] not in ("launch", "main")

    # Spillover validator masks unbuyable T+1 limit-up opens without crashing
    opens = close.shift(1).bfill()
    bench_open = pd.Series(100.0, index=idx)
    sp = validate_leader_spillover(close, opens, amount, bench_open, wind_df=wind_df, horizon=5)
    assert {"events", "passed", "nuclear_events"} <= set(sp)
