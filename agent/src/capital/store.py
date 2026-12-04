"""Persistence for the capital-flow monitor.

Layout under ``~/.vibe-trading/capital/``::

    series.json            # last successfully built ETF-OI report
    cache/shares/*.json    # per-day exchange share snapshots (see sources.py)
    cache/nav/*.json       # per-fund NAV history
    cache/index/*.json     # benchmark index closes
    cache/mcap/*.json      # CSI 300 market-cap anchor
    cache/weights/*.json   # CSI 300 constituent weights

``series.json`` exists so the page can still render the last known reading when
every upstream source is unreachable — a stale chart with a timestamp beats an
error page for a monitoring tool.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from src.capital.models import EtfOiReport

logger = logging.getLogger(__name__)

_SERIES_FILENAME = "series.json"


def capital_dir() -> Path:
    """``~/.vibe-trading/capital`` (created on demand)."""
    path = Path.home() / ".vibe-trading" / "capital"
    path.mkdir(parents=True, exist_ok=True)
    return path


def series_path(window: int | None = None, mcap_mode: str | None = None) -> Path:
    if window is not None and mcap_mode in ("circ_mv", "weight_implied"):
        return capital_dir() / f"series_{int(window)}_{mcap_mode}.json"
    return capital_dir() / _SERIES_FILENAME


def _write_report_file(path: Path, payload: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def save_report(report: EtfOiReport, *, codes: str | None = None) -> None:
    """Persist the report atomically (best effort)."""
    if (codes or "").strip():
        # Custom code overrides should not overwrite the default universe snapshot.
        return
    clean = report.copy_with(cached=False, stale=False)
    payload = {"saved_at": datetime.now(timezone.utc).isoformat(), "report": clean.to_dict()}
    try:
        if clean.window > 0 and clean.mcap.mode in ("circ_mv", "weight_implied"):
            _write_report_file(series_path(clean.window, clean.mcap.mode), payload)
        # Keep ``series.json`` updated as the canonical fallback snapshot.
        _write_report_file(series_path(), payload)
    except OSError as exc:  # pragma: no cover - environmental
        logger.warning("failed to persist capital series: %s", exc)


def _read_report_file(path: Path) -> EtfOiReport | None:
    if not path.exists():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError) as exc:
        logger.warning("failed to read capital series %s: %s", path, exc)
        return None
    raw = payload.get("report") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        return None
    try:
        report = EtfOiReport.from_dict(raw)
    except (TypeError, ValueError) as exc:
        logger.warning("malformed capital series %s: %s", path, exc)
        return None
    report.cached = False
    report.stale = True
    return report


def load_report(
    *,
    window: int | None = None,
    mcap_mode: str | None = None,
    codes: str | None = None,
) -> EtfOiReport | None:
    """Load a persisted report matching parameters, or ``None`` when unavailable."""
    if (codes or "").strip():
        return None
    if window is not None and mcap_mode in ("circ_mv", "weight_implied"):
        keyed = _read_report_file(series_path(window, mcap_mode))
        if keyed is not None:
            return keyed
        fallback = _read_report_file(series_path())
        if fallback is not None and fallback.window == int(window) and fallback.mcap.mode == mcap_mode:
            return fallback
        return None
    return _read_report_file(series_path())
