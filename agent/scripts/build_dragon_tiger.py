"""Backfill and inspect the ``dragon_tiger`` seat-structure dataset in the local lake.

Pulls whole-session Dragon-Tiger disclosures (Eastmoney primary, Tushare fallback),
deduplicates 1-day vs 3-day disclosures, classifies brokerage seats into
Institution / Northbound / Quant & Hot-money / Eastmoney Lhasa Retail Camp, and
persists into ``~/.vibe-trading/lake/dragon_tiger``.

Usage::

    python -m scripts.build_dragon_tiger --days 15 --tail 15
    python -m scripts.build_dragon_tiger --start 2026-12-01 --end 2026-12-16 --refresh
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))

from src.data import dragon_tiger  # noqa: E402
from src.data import ingest  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default=None, help="First session YYYY-MM-DD (inclusive)")
    parser.add_argument("--end", default=None, help="Last session YYYY-MM-DD (inclusive)")
    parser.add_argument(
        "--days",
        type=int,
        default=20,
        help="Max trading sessions to fetch in this run (default: 20)",
    )
    parser.add_argument(
        "--from-run-config",
        default=None,
        help="Optional path to a backtest config.json whose 'codes' list will be backfilled over [start, end]",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Re-fetch sessions even if already present in the lake",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=15,
        help="Print the most recent N board rows for inspection",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit raw JSON job report instead of formatted summary",
    )
    args = parser.parse_args(argv)

    symbols: list[str] | None = None
    if args.from_run_config:
        cfg_obj = json.loads(Path(args.from_run_config).read_text(encoding="utf-8"))
        symbols = [str(c) for c in (cfg_obj.get("codes") or []) if str(c).strip()]

    job_res = ingest.run(
        dragon_tiger.DATASET,
        start=args.start,
        end=args.end,
        symbols=symbols,
        max_sessions=max(1, int(args.days)),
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

    panel = dragon_tiger.load_dragon_tiger_from_lake(start=args.start, end=args.end)
    if panel.empty:
        return 0 if job_res.get("status") == "done" else 1

    print(
        f"\n[panel] rows={len(panel)} symbols={panel['symbol'].nunique()} "
        f"sessions={panel['date'].nunique()} ({panel['date'].min()} .. {panel['date'].max()})"
    )
    print(
        "[distribution] seat_structure:",
        panel["seat_structure"].value_counts().to_dict(),
    )

    if args.tail > 0:
        cols = [
            "date",
            "symbol",
            "name",
            "pct_chg",
            "billboard_net",
            "inst_net",
            "lhasa_buy_seat_count",
            "lhasa_buy_ratio",
            "quant_hot_net",
            "is_three_day_board",
            "seat_structure",
        ]
        present = [c for c in cols if c in panel.columns]
        print(f"\n[tail {args.tail}]")
        print(panel[present].tail(args.tail).to_string(index=False))
    return 0 if job_res.get("status") == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
