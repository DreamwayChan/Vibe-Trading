"""Curated 「最优」 sector recipes used by the sector-pick board.

Research-only. Every row here must point at a backtest that still exists under
``agent/runs/<run_id>``. The shelf is rebuilt from the report library (runs
that carry ``artifacts/metrics.csv``), because a row whose run directory was
deleted only ever renders 「回测缺失」 on the board — it cannot be scored, and
it teaches nothing about the sector.

When a theme has more than one surviving report, the row keeps the current
price basis (``qfq``) and the full window; the archived duplicate is not
resurrected. Three rows (创新药 / 食品饮料 / 存储芯片) only have an archived
report left — they stay on the shelf as research references and are marked as
such in the row comment.

This is not the default path. That path is lake → hypothesis → cost-aware
backtest → validation gate → tradable → paper book (see ``CAPABILITY.md``).

Missing run directories still fail soft at scan time instead of being dropped
from this list; ``missing_run_keys`` reports those keys so a deletion surfaces
in the server log instead of silently rotting the board.

Because rows follow the surviving reports, a row can end up pointing at a run a
monitor board is bound to. That does not demote the board: the shelf is a
display index, and admission only treats a row as a frozen recipe when the run
carries no decision record of its own (``src.monitor.uncausal``).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Variant = Literal["f0_prime", "f1_max"]


@dataclass(frozen=True)
class SectorRecipe:
    """One historically validated sector strategy.

    Attributes:
        key: Stable id used in APIs and persisted enabled-set.
        name: Display name (Chinese board label).
        panel: Eastmoney board / universe description.
        confirm_ids: Hard-confirm factor ids (IR-weighted when 2+; empty =
            momentum-only recipe, confirm coverage reads 1.0).
        use_max_veto: True when the published winner is F1 (+ custom_max_inv).
        run_id: ``agent/runs/<run_id>`` that holds signal_engine.py + universe.
        prop_file: Research prompt markdown that named this winner.
        variant: ``f0_prime`` (sector-specific confirms) or ``f1_max``.
    """

    key: str
    name: str
    panel: str
    confirm_ids: tuple[str, ...]
    use_max_veto: bool
    run_id: str
    prop_file: str
    variant: Variant

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "name": self.name,
            "panel": self.panel,
            "confirm_ids": list(self.confirm_ids),
            "use_max_veto": self.use_max_veto,
            "run_id": self.run_id,
            "prop_file": self.prop_file,
            "variant": self.variant,
            "research_only": True,
        }

    def annotated_dict(self, *, runs_root: Path | None = None) -> dict:
        """Catalog row plus the Monitor-style run title for cross-checking."""
        payload = self.to_dict()
        title, present = load_run_display_title(self.run_id, runs_root=runs_root)
        payload["run_title"] = title
        payload["run_missing"] = not present
        return payload


# Confirm legs and run ids are copied from the matching 最优 markdown / formal
# rerun scripts. Do not "upgrade" a row to a newer run without updating the prop,
# and do not add a row whose run directory does not exist.
CATALOG: tuple[SectorRecipe, ...] = (
    # 硬核国产替代80: 唯一五门全过且进入监控可交易池的跨支柱硬科技主版（+220.50% / 超额 +91.05%）。
    SectorRecipe(
        key="domsub80",
        name="硬核国产替代80",
        panel="硬核国产替代四大支柱80股",
        confirm_ids=("gtja191_002",),
        use_max_veto=False,
        run_id="run_20261217_H_dt1_domsub80_seat_reg_pullback_qfq",
        prop_file="prop_国泰君安_硬核国产替代80_最优.md",
        variant="f0_prime",
    ),
    # 光刻机 BK0884: qfq 全窗至 2026-12-17 + 四维微观排雷（+168.47% / 超额 +44.00%，四项基础门全过）。
    SectorRecipe(
        key="litho",
        name="光刻机",
        panel="光刻机 BK0884",
        confirm_ids=("gtja191_168",),
        use_max_veto=False,
        run_id="run_20261218_H_litho1_bk0884_164_168_micro_qfq",
        prop_file="prop_国泰君安_光刻机_最优.md",
        variant="f0_prime",
    ),
    # 半导体 BK1036: 对照研究板（164 + 168/185 确认）。
    SectorRecipe(
        key="semi",
        name="半导体",
        panel="半导体 BK1036",
        confirm_ids=("gtja191_168", "gtja191_185"),
        use_max_veto=False,
        run_id="20261124_174200_05_semi_168_185_qfq",
        prop_file="prop_国泰君安_半导体设备材料_最优.md",
        variant="f0_prime",
    ),
    # 存储芯片 BK1137: qfq 全窗至 2026-12-17 重做（046+133+005+微观排雷，+162.14%）。
    SectorRecipe(
        key="memory",
        name="存储芯片",
        panel="存储芯片 BK1137",
        confirm_ids=("gtja191_005",),
        use_max_veto=False,
        run_id="run_20261218_H_mem1_bk1137_bbi_aroon_micro_qfq",
        prop_file="prop_国泰君安_存储芯片_最优.md",
        variant="f0_prime",
    ),
    # 算力硬件（光模块∪PCB∪液冷）: 77 股研究参照回测。
    SectorRecipe(
        key="compute",
        name="算力硬件",
        panel="算力硬件（光模块∪PCB∪液冷）",
        confirm_ids=("gtja191_178", "gtja191_156"),
        use_max_veto=False,
        run_id="20260731_tech3_05_F0_compute_178_156",
        prop_file="prop_国泰君安_算力硬件_最优.md",
        variant="f0_prime",
    ),
    # AI应用: 209 股研究参照回测。
    SectorRecipe(
        key="aiapp",
        name="AI应用",
        panel="AI应用 BK1128",
        confirm_ids=("gtja191_171",),
        use_max_veto=False,
        run_id="20260725_193311_05_F0_aiapp_171",
        prop_file="prop_国泰君安_AI应用_最优.md",
        variant="f0_prime",
    ),
    # 人形机器人 BK1184: qfq 全窗至 2026-12-17 重做（容量核心趋势回踩+四维微观排雷，+60.65%）。
    SectorRecipe(
        key="robot",
        name="人形机器人",
        panel="人形机器人 BK1184",
        confirm_ids=(),
        use_max_veto=False,
        run_id="run_20261218_H_rob1_bk1184_cap_pullback_micro_qfq",
        prop_file="prop_国泰君安_人形机器人_最优.md",
        variant="f0_prime",
    ),
    # 虚拟现实 BK0722: qfq 全窗至 2026-12-17 重做（容量核心 048+168+002+微观排雷，+126.49% / 超额 +102.05%）。
    SectorRecipe(
        key="vrar",
        name="虚拟现实",
        panel="虚拟现实 BK0722",
        confirm_ids=("gtja191_002",),
        use_max_veto=False,
        run_id="run_20261218_H_vrar1_bk0722_cap_048_168_002_micro_qfq",
        prop_file="prop_国泰君安_虚拟现实_最优.md",
        variant="f0_prime",
    ),
    # 工业母机 BK1004: 78 股研究参照回测。
    SectorRecipe(
        key="machine",
        name="工业母机",
        panel="工业母机 BK1004",
        confirm_ids=("gtja191_171", "gtja191_054"),
        use_max_veto=False,
        run_id="20260726_084500_03_F0_machine_171_054",
        prop_file="prop_国泰君安_工业母机_最优.md",
        variant="f0_prime",
    ),
    # 其他专用设备 BK1405: 78 股研究参照回测。
    SectorRecipe(
        key="speceq",
        name="其他专用设备",
        panel="其他专用设备 BK1405",
        confirm_ids=("gtja191_127", "gtja191_111"),
        use_max_veto=False,
        run_id="20260730_162800_03_F0_speceq_127_111",
        prop_file="prop_国泰君安_其他专用设备_最优.md",
        variant="f0_prime",
    ),
    # 其他汽车零部件 BK1528: 52 股研究参照回测。
    SectorRecipe(
        key="autoparts",
        name="其他汽车零部件",
        panel="其他汽车零部件 BK1528",
        confirm_ids=("gtja191_100", "gtja191_081"),
        use_max_veto=False,
        run_id="20260730_162800_03_F0_autoparts_100_081",
        prop_file="prop_国泰君安_其他汽车零部件_最优.md",
        variant="f0_prime",
    ),
    # 医疗研发外包 BK1600: qfq 全窗至 2026-12-17 重做（纯原版 164+171+微观排雷，+114.22% / 超额 +81.17%）。
    SectorRecipe(
        key="cro",
        name="医疗研发外包",
        panel="医疗研发外包 BK1600",
        confirm_ids=("gtja191_171",),
        use_max_veto=False,
        run_id="run_20261218_H_cro1600_bk1600_164_171_micro_qfq",
        prop_file="prop_国泰君安_医疗研发外包_最优.md",
        variant="f0_prime",
    ),
    # 广义 CRO BK0899: qfq 全窗至 2026-12-17 重做（45 股，048+168+002+微观排雷，+99.07% / 超额 +70.44%）。
    SectorRecipe(
        key="cro0899",
        name="CRO",
        panel="CRO BK0899",
        confirm_ids=("gtja191_002",),
        use_max_veto=False,
        run_id="run_20261218_H_cro0899_bk0899_048_168_002_micro_qfq",
        prop_file="prop_国泰君安_CRO_最优.md",
        variant="f0_prime",
    ),
    # 创新药 BK1106: 研究参照回测。
    SectorRecipe(
        key="drug",
        name="创新药",
        panel="创新药 BK1106",
        confirm_ids=("gtja191_129",),
        use_max_veto=False,
        run_id="20260725_184000_05_F0_drug_129",
        prop_file="prop_国泰君安_创新药_最优.md",
        variant="f0_prime",
    ),
    # 金属铜 BK1615: qfq 全窗至 2026-12-17 重做（纯原版 164+081+微观排雷）。
    SectorRecipe(
        key="copper",
        name="金属铜",
        panel="金属铜 BK1615",
        confirm_ids=("gtja191_081",),
        use_max_veto=False,
        run_id="run_20261218_H_copper1_bk1615_164_081_micro_qfq",
        prop_file="prop_国泰君安_金属铜_最优.md",
        variant="f0_prime",
    ),
    # 炼焦煤 BK1494: 10 股研究参照回测。
    SectorRecipe(
        key="coking",
        name="炼焦煤",
        panel="炼焦煤 BK1494",
        confirm_ids=("gtja191_093", "gtja191_171"),
        use_max_veto=False,
        run_id="20260827_085000_05_F0_coking_093_171",
        prop_file="prop_国泰君安_焦煤_最优.md",
        variant="f0_prime",
    ),
    # 食品饮料 BK0438: 研究参照回测。
    SectorRecipe(
        key="foodbev",
        name="食品饮料",
        panel="食品饮料 BK0438",
        confirm_ids=("gtja191_127",),
        use_max_veto=False,
        run_id="20260730_162800_03_F0_foodbev_127",
        prop_file="prop_国泰君安_食品饮料_最优.md",
        variant="f0_prime",
    ),
    # 趋势股 BK1715: qfq 全窗至 2026-12-17 重做（纯原版 017+164+012+微观排雷，2026 OOS 夏普 1.07）。
    SectorRecipe(
        key="trendstock",
        name="趋势股",
        panel="趋势股 BK1715",
        confirm_ids=("gtja191_012",),
        use_max_veto=False,
        run_id="run_20261218_H_trend1_bk1715_017_164_012_micro_qfq",
        prop_file="prop_gtja191_趋势股_最优.md",
        variant="f0_prime",
    ),
)

_BY_KEY = {row.key: row for row in CATALOG}

_BK_RE = re.compile(r"BK\d{4}", re.IGNORECASE)


def catalog_key_for_board(bk: str, name: str = "") -> str | None:
    """Map an Eastmoney board onto a researched catalog key, if any.

    Matches ``BKxxxx`` tokens in ``panel`` (a ``∪`` union lists several) or the
    row's display name. First catalog row wins.
    """
    code = str(bk or "").strip().upper()
    label = str(name or "").strip()
    for row in CATALOG:
        panel_codes = {token.upper() for token in _BK_RE.findall(row.panel)}
        if code and code in panel_codes:
            return row.key
        if label and label == row.name:
            return row.key
    return None


def recipe_by_key(key: str) -> SectorRecipe | None:
    """Return the catalog row for ``key``, or None when unknown."""
    return _BY_KEY.get(str(key or "").strip())


def _runs_root(runs_root: Path | None) -> Path:
    if runs_root is not None:
        return Path(runs_root)
    from src.api.helpers import RUNS_DIR

    return Path(RUNS_DIR)


def load_run_display_title(
    run_id: str,
    *,
    runs_root: Path | None = None,
) -> tuple[str | None, bool]:
    """Read the Monitor picker title for ``run_id``.

    Same source as the strategy-source list: ``req.json`` ``title`` (the
    rename the user saved on the Monitor page), then the prompt first line.
    ``present`` is True only when ``code/signal_engine.py`` exists.

    Returns:
        ``(title, present)``. Title is None when the run dir is missing or
        has no usable label.
    """
    rid = str(run_id or "").strip()
    if not rid:
        return None, False
    run_dir = _runs_root(runs_root) / rid
    present = (run_dir / "code" / "signal_engine.py").is_file()
    req_path = run_dir / "req.json"
    if not req_path.is_file():
        return None, present
    try:
        raw = json.loads(req_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, present
    if not isinstance(raw, dict):
        return None, present
    stored = raw.get("title")
    if isinstance(stored, str) and stored.strip():
        return stored.strip(), present
    prompt = raw.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        return prompt.strip().splitlines()[0][:200], present
    return None, present


def missing_run_keys(*, runs_root: Path | None = None) -> list[str]:
    """Catalog keys whose run directory (or signal engine) is gone.

    A deleted backtest cannot be scored: the row only renders 「回测缺失」.
    Callers log this instead of letting the board rot silently.
    """
    root = _runs_root(runs_root)
    missing: list[str] = []
    for row in CATALOG:
        engine = root / row.run_id / "code" / "signal_engine.py"
        if not engine.is_file():
            missing.append(row.key)
    return missing


def default_enabled_keys() -> list[str]:
    """All catalog keys, in catalog order (page default = fully opted in)."""
    return [row.key for row in CATALOG]


def validate_enabled_keys(keys: list[str] | None) -> list[str]:
    """Deduplicate, drop blanks, reject unknown keys.

    Returns:
        Catalog keys in catalog order.

    Raises:
        ValueError: A key is not in the curated catalog.
    """
    if keys is None:
        return default_enabled_keys()
    wanted: set[str] = set()
    for raw in keys:
        key = str(raw or "").strip()
        if not key:
            continue
        if key not in _BY_KEY:
            raise ValueError(f"unknown sector key: {key!r}")
        wanted.add(key)
    return [row.key for row in CATALOG if row.key in wanted]
