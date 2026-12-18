"""Post-close 16:30 daily routine (一键盘后复盘流水线).

Chains the personal trading workflow into one deterministic pass:
  1. Optional market-pick scan (or reuse today's fresh snapshot);
  2. Monitor scan on the active strategy board (computing breadth, 5D conviction
     Top 2-3 focus picks, event risk checks, and personal next-day trade plan);
  3. Paper-book daily settlement for ``as_of`` (filling yesterday's causal signals);
  4. Concise Markdown digest suitable for the Monitor UI or IM push.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import sys
from pathlib import Path
from typing import Any

from src.monitor.models import MonitorConfig, StrategyRef
from src.monitor.scan import run_monitor_scan, validate_strategy_ref
from src.monitor.store import (
    board_id_for_strategy,
    get_active_board_id,
    load_board_for_strategy,
    load_monitor,
    save_board,
    save_monitor,
)

logger = logging.getLogger(__name__)


def list_usable_strategy_run_ids(runs_root: Path | None = None) -> list[str]:
    """Return newest-first non-archived backtest run IDs that carry ``signal_engine.py``."""
    from src.api.helpers import RUNS_DIR

    root = runs_root or RUNS_DIR
    if not root.is_dir():
        return []
    dirs = sorted(
        (d for d in root.iterdir() if d.is_dir()),
        key=lambda d: d.name,
        reverse=True,
    )
    run_ids: list[str] = []
    for d in dirs:
        if (d / "code" / "signal_engine.py").is_file() and not (d / "ARCHIVED").is_file():
            run_ids.append(d.name)
    return run_ids


def run_daily_close_routine(
    *,
    as_of: dt.date | str | None = None,
    run_id: str | None = None,
    config: MonitorConfig | None = None,
    run_market_pick: bool = False,
    refresh_microstructure: bool = False,
    settle_paper_book: bool = True,
    refresh_report: bool = False,
    preserve_active: bool = False,
    runs_root: Path | None = None,
    paper_root: Path | str | None = None,
    strategy_store: Any | None = None,
) -> dict[str, Any]:
    """Execute the post-close pipeline and return a structured summary + digest."""
    target_date = (
        dt.date.fromisoformat(as_of[:10])
        if isinstance(as_of, str) and as_of.strip()
        else (as_of if isinstance(as_of, dt.date) else dt.date.today())
    )
    as_of_iso = target_date.isoformat()
    steps: list[dict[str, Any]] = []

    if refresh_microstructure:
        from src.data import ingest as data_ingest

        for ds_name, ds_kwargs in (
            ("market_breadth", {"end": as_of_iso}),
            ("dragon_tiger", {"end": as_of_iso, "max_sessions": 5}),
            ("hot_rank", {"end": as_of_iso}),
        ):
            try:
                job_payload = data_ingest.run(ds_name, **ds_kwargs)
                rep = job_payload.get("report") or {}
                steps.append(
                    {
                        "step": f"ingest_{ds_name}",
                        "ok": job_payload.get("status") == "done",
                        "rows": rep.get("rows", 0),
                        "sessions": rep.get("sessions", 0),
                    }
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("daily routine %s refresh skipped: %s", ds_name, exc)
                steps.append({"step": f"ingest_{ds_name}", "ok": False, "error": str(exc)})

    if run_market_pick:
        try:
            from src.market_pick.scan import run_market_pick_scan
            from src.market_pick.store import save_day_snapshot as save_mp_snapshot

            mp_res = run_market_pick_scan(as_of=target_date)
            save_mp_snapshot(mp_res)
            steps.append(
                {
                    "step": "market_pick",
                    "ok": True,
                    "stance": mp_res.stance,
                    "recommended_bk": mp_res.recommended_bk,
                }
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily routine market_pick skipped: %s", exc)
            steps.append({"step": "market_pick", "ok": False, "error": str(exc)})

    clean_target_id = str(run_id or "").strip()
    if config is not None:
        board = config
    elif clean_target_id:
        target_ref = StrategyRef(type="run_dir", run_id=clean_target_id)
        validate_strategy_ref(target_ref, runs_root=runs_root)
        board = load_board_for_strategy(target_ref)
    else:
        board = load_monitor()

    updated = run_monitor_scan(
        board,
        as_of=target_date,
        runs_root=runs_root,
        refresh_report=refresh_report,
        strategy_store=strategy_store,
    )
    if config is None:
        if preserve_active and get_active_board_id() != "draft":
            save_board(board_id_for_strategy(updated.strategy), updated)
        else:
            save_monitor(updated)
    steps.append(
        {
            "step": "monitor_scan",
            "ok": True,
            "provisional": any(s.provisional for s in updated.suggestions),
            "focus_symbols": (updated.conviction or {}).get("focus_symbols", []),
        }
    )

    paper_summary: dict[str, Any] | None = None
    is_provisional = any(s.provisional for s in updated.suggestions) or any(
        h.provisional for h in updated.holdings
    )
    resolved_run_id = str(getattr(updated.strategy, "run_id", "") or "").strip()
    if settle_paper_book and resolved_run_id and not is_provisional:
        try:
            from src.paper_book.book import resolve_run_dir
            from src.paper_book.soak import step_range

            r_dir = (
                (runs_root / resolved_run_id)
                if runs_root is not None
                else resolve_run_dir(resolved_run_id)
            )
            win = step_range(
                start=as_of_iso,
                end=as_of_iso,
                config=updated,
                run_dir=r_dir,
                root=paper_root,
                use_snapshots=True,
            )
            paper_summary = {
                "as_of": as_of_iso,
                "nav": win.nav,
                "fill_count": win.fill_count,
                "downgraded": win.downgraded,
            }
            steps.append({"step": "paper_book", "ok": True, **paper_summary})
        except Exception as exc:  # noqa: BLE001
            logger.warning("daily routine paper_book step skipped: %s", exc)
            steps.append({"step": "paper_book", "ok": False, "error": str(exc)})

    digest = render_daily_digest(updated, as_of=as_of_iso, paper_summary=paper_summary)
    return {
        "as_of": as_of_iso,
        "run_id": resolved_run_id or None,
        "steps": steps,
        "tradable": updated.tradable,
        "holdings_count": len(updated.holdings),
        "ops": updated.ops.to_dict(),
        "conviction": updated.conviction,
        "trade_plan": updated.trade_plan,
        "paper_book": paper_summary,
        "digest_markdown": digest,
    }


def run_batch_daily_close_routine(
    *,
    run_ids: list[str] | None = None,
    as_of: dt.date | str | None = None,
    run_market_pick: bool = False,
    refresh_microstructure: bool = False,
    settle_paper_book: bool = True,
    refresh_report: bool = False,
    runs_root: Path | None = None,
    paper_root: Path | str | None = None,
    strategy_store: Any | None = None,
) -> dict[str, Any]:
    """Sequentially scan and review multiple strategy runs (fail-soft per run)."""
    targets = (
        [str(r).strip() for r in run_ids if str(r).strip()]
        if run_ids is not None
        else list_usable_strategy_run_ids(runs_root=runs_root)
    )
    items: list[dict[str, Any]] = []
    succeeded = 0
    failed = 0
    for idx, rid in enumerate(targets):
        try:
            res = run_daily_close_routine(
                as_of=as_of,
                run_id=rid,
                run_market_pick=(run_market_pick and idx == 0),
                refresh_microstructure=(refresh_microstructure and idx == 0),
                settle_paper_book=settle_paper_book,
                refresh_report=refresh_report,
                preserve_active=True,
                runs_root=runs_root,
                paper_root=paper_root,
                strategy_store=strategy_store,
            )
            succeeded += 1
            items.append({"run_id": rid, "ok": True, "routine": res})
        except Exception as exc:  # noqa: BLE001
            logger.warning("batch daily-close failed for %s: %s", rid, exc)
            failed += 1
            items.append({"run_id": rid, "ok": False, "error": str(exc)})
    return {
        "total": len(targets),
        "succeeded": succeeded,
        "failed": failed,
        "items": items,
    }


def render_daily_digest(
    config: MonitorConfig,
    *,
    as_of: str,
    paper_summary: dict[str, Any] | None = None,
) -> str:
    """Format a compact 1-minute Markdown briefing for personal review or IM push."""
    conv = config.conviction or {}
    plan = config.trade_plan or {}
    breadth = conv.get("breadth") or {}
    pool_micro = conv.get("pool_microstructure") or {}

    lines: list[str] = [f"### 📅 {as_of} 盘后复盘与次日交易计划"]
    if breadth.get("summary"):
        lines.append(f"- **市场温度计**：{breadth['summary']}")
    if pool_micro.get("summary"):
        lines.append(f"- **全池风向与二波哨兵**：{pool_micro['summary']}")
    if conv.get("headline"):
        lines.append(f"- **共振漏斗结论**：{conv['headline']}")
    if plan.get("summary_note"):
        lines.append(f"- **账户计划摘要**：{plan['summary_note']}")

    pos_actions = plan.get("position_actions") or []
    if pos_actions:
        lines.append("\n#### 1. 现有实盘持仓处理")
        for row in pos_actions:
            lines.append(f"- **{row['symbol']}**（{row['title']}）：{row['broker_tip']}")

    entries = [r for r in (plan.get("entry_plans") or []) if r.get("action") == "buy_focus"]
    watches = [r for r in (plan.get("entry_plans") or []) if r.get("action") == "climate_wait_watch"]
    if entries:
        lines.append("\n#### 2. 次日高胜率焦点新开仓计划")
        for row in entries:
            lines.append(
                f"- **{row['symbol']}**（{row.get('stars', 0):.1f}★）：{row['broker_tip']}"
            )
    elif watches:
        lines.append("\n#### 2. 次日气候禁开纪律 · 右侧观察锚（严禁新挂买单）")
        for row in watches:
            lines.append(
                f"- **{row['symbol']}**（{row.get('stars', 0):.1f}★）：{row['broker_tip']}"
            )
    else:
        lines.append("\n#### 2. 次日新开仓计划\n- 无满足条件的新开仓买单，守住本金耐心等待。")

    if paper_summary:
        lines.append(
            f"\n> 纸面账本结算：净值 ¥{float(paper_summary.get('nav') or 0):,.2f}，"
            f"今日成交 {int(paper_summary.get('fill_count') or 0)} 笔。"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 16:30 post-close personal trading routine")
    parser.add_argument("--date", default="", help="Session date YYYY-MM-DD (default: today)")
    parser.add_argument("--run-id", default="", help="Specific strategy run_id (default: active board)")
    parser.add_argument("--all", action="store_true", help="Scan and review all usable strategy runs")
    parser.add_argument("--with-market-pick", action="store_true", help="Also run Market Pick scan")
    parser.add_argument(
        "--with-microstructure",
        action="store_true",
        help="Incrementally refresh market_breadth and dragon_tiger lake datasets first",
    )
    parser.add_argument("--no-paper-book", action="store_true", help="Skip paper-book settlement")
    args = parser.parse_args(argv)

    if args.all:
        result = run_batch_daily_close_routine(
            as_of=args.date or None,
            run_market_pick=args.with_market_pick,
            refresh_microstructure=args.with_microstructure,
            settle_paper_book=not args.no_paper_book,
        )
    else:
        result = run_daily_close_routine(
            as_of=args.date or None,
            run_id=args.run_id or None,
            run_market_pick=args.with_market_pick,
            refresh_microstructure=args.with_microstructure,
            settle_paper_book=not args.no_paper_book,
        )
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
