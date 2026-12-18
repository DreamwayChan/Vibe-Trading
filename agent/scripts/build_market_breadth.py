"""Backfill and inspect the derived ``market_breadth`` dataset in the local lake.

Runs 100% offline against ``bars_daily`` (+ optional ``tradability``) already
stored in ``~/.vibe-trading/lake``.

Usage::

    python -m scripts.build_market_breadth --refresh
    python -m scripts.build_market_breadth --start 2023-01-01 --tail 15
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))

from src.data import breadth  # noqa: E402
from src.data import ingest  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default=None, help="First session YYYY-MM-DD (inclusive)")
    parser.add_argument("--end", default=None, help="Last session YYYY-MM-DD (inclusive)")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Recompute default history window instead of incremental tail",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=10,
        help="Print the most recent N derived sessions for calibration inspection",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit raw JSON job report instead of formatted summary",
    )
    args = parser.parse_args(argv)

    job_res = ingest.run(
        breadth.DATASET,
        start=args.start,
        end=args.end,
        refresh=bool(args.refresh),
        deadline_s=1800.0,
    )
    if args.json:
        print(json.dumps(job_res, ensure_ascii=False, indent=2, default=str))
        return 0 if job_res.get("status") == "done" else 1

    print(f"[status] {job_res.get('status')} — {job_res.get('message')}")
    rep = job_res.get("report") or {}
    for item in rep.get("notes") or []:
        print(f"  note: {item}")

    series = breadth.load_breadth_series_from_lake(start=args.start, end=args.end)
    if series.empty:
        return 0 if job_res.get("status") == "done" else 1

    print(
        f"\n[series] total={len(series)} sessions ({series['date'].iloc[0]} .. {series['date'].iloc[-1]})"
    )
    print(
        "[distribution] cycle_phase:",
        series["cycle_phase"].value_counts().to_dict(),
    )
    print(
        "[distribution] huddle_state:",
        series["huddle_state"].value_counts().to_dict(),
    )

    if args.tail > 0:
        cols = [
            "date",
            "sample_size",
            "adv_ratio",
            "limit_up_count",
            "limit_down_count",
            "broken_board_rate",
            "max_streak",
            "nuclear_rate",
            "top5pct_amount_share",
            "crowding_pctl_60d",
            "huddle_excess_ret",
            "cycle_phase",
            "huddle_state",
            "stance_cap",
        ]
        present = [c for c in cols if c in series.columns]
        print(f"\n[tail {args.tail}]")
        print(series[present].tail(args.tail).to_string(index=False))
    return 0 if job_res.get("status") == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
