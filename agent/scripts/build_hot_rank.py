"""Capture and inspect the daily settled ``hot_rank`` popularity dataset in the local lake.

Usage::

    python -m scripts.build_hot_rank --refresh --top 20
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_AGENT_ROOT = Path(__file__).resolve().parents[1]
if str(_AGENT_ROOT) not in sys.path:
    sys.path.insert(0, str(_AGENT_ROOT))

from src.data import hot_rank, ingest  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--refresh", action="store_true", help="Re-fetch today's settled snapshot")
    parser.add_argument("--top", type=int, default=20, help="Print top N ranked stocks")
    parser.add_argument("--json", action="store_true", help="Emit raw JSON job report")
    args = parser.parse_args(argv)

    job_res = ingest.run(hot_rank.DATASET, refresh=bool(args.refresh), deadline_s=120.0)
    if args.json:
        print(json.dumps(job_res, ensure_ascii=False, indent=2, default=str))
        return 0 if job_res.get("status") == "done" else 1

    print(f"[status] {job_res.get('status')} — {job_res.get('message')}")
    rep = job_res.get("report") or {}
    for item in rep.get("notes") or []:
        print(f"  note: {item}")

    panel = hot_rank.load_hot_rank_from_lake()
    if panel.empty:
        return 0 if job_res.get("status") == "done" else 1

    latest_date = str(panel["date"].max())
    sub = panel[panel["date"] == latest_date].sort_values("rank")
    print(f"\n[hot_rank {latest_date}] rows={len(sub)} tiers={sub['heat_tier'].value_counts().to_dict()}")
    if args.top > 0:
        cols = ["date", "rank", "rank_change", "symbol", "name", "close", "pct_chg", "heat_tier"]
        print(sub[cols].head(args.top).to_string(index=False))
    return 0 if job_res.get("status") == "done" else 1


if __name__ == "__main__":
    raise SystemExit(main())
