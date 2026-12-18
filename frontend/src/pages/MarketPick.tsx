import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import type { TFunction } from "i18next";
import {
  Activity,
  ChevronDown,
  ChevronUp,
  ChevronsUpDown,
  Compass,
  Copy,
  Database,
  Loader2,
  RefreshCw,
  Search,
  Sparkles,
  Users,
  X,
} from "lucide-react";
import {
  ApiError,
  api,
  type MarketPickBoardMembersResponse,
  type MarketPickBoardScore,
  type MarketPickBreadth,
  type MarketPickHistorySummary,
  type MarketPickResult,
  type MarketPickStatus,
  type RealtimeIndustryCrowding,
} from "@/lib/api";
import { HorizonStrip } from "@/components/process/HorizonStrip";
import { cn } from "@/lib/utils";

type BoardSortKey = "rank" | "delta" | "rs" | "knife" | "ret20";
type SortDir = "asc" | "desc";
type BoardTypeFilter = "all" | "industry" | "concept";
type MemberBucketFilter = "all" | "rs" | "dip" | "knife" | "other";

const PAGE_COLLAPSE_LIMIT = 50;

// Provenance badge: a scan that had to go out to a vendor is worth flagging,
// because the same screen served from the data centre is cheaper and settled.
type BarsSourceKey =
  | "marketPick.barsLake"
  | "marketPick.barsLakePlus"
  | "marketPick.barsNetwork";

const BARS_SOURCE_LABEL: Record<string, BarsSourceKey> = {
  lake: "marketPick.barsLake",
  "lake+network": "marketPick.barsLakePlus",
  network: "marketPick.barsNetwork",
};

function finiteOrNull(value: number | null | undefined): number | null {
  if (value == null || Number.isNaN(value) || !Number.isFinite(value)) return null;
  return value;
}

function boardSortValue(row: MarketPickBoardScore, key: BoardSortKey): number | null {
  if (key === "rank") return finiteOrNull(row.rank);
  if (key === "delta") return finiteOrNull(row.rank_delta);
  if (key === "rs") return finiteOrNull(row.rs_share);
  if (key === "knife") return finiteOrNull(row.knife_share);
  return finiteOrNull(row.ret_20d);
}

function compareBoards(
  left: MarketPickBoardScore,
  right: MarketPickBoardScore,
  key: BoardSortKey,
  dir: SortDir,
): number {
  const leftVal = boardSortValue(left, key);
  const rightVal = boardSortValue(right, key);
  const leftHas = leftVal != null;
  const rightHas = rightVal != null;
  // Keep blanks at the bottom in both directions so a missing metric never
  // jumps to the top just because the user asked for high-to-low.
  if (leftHas && rightHas) {
    const delta = leftVal - rightVal;
    if (delta !== 0) return dir === "asc" ? delta : -delta;
  } else if (leftHas) {
    return -1;
  } else if (rightHas) {
    return 1;
  }
  return left.name.localeCompare(right.name);
}

function SortableHeader({
  label,
  column,
  activeKey,
  dir,
  sortByLabel,
  glossary,
  onSort,
}: {
  label: string;
  column: BoardSortKey;
  activeKey: BoardSortKey;
  dir: SortDir;
  sortByLabel: string;
  /** Term gloss shown on hover; kept ahead of the sort hint. */
  glossary?: string;
  onSort: (key: BoardSortKey) => void;
}) {
  const isActive = activeKey === column;
  const title = glossary ? `${glossary}\n\n${sortByLabel}` : sortByLabel;
  return (
    <th
      className="px-3 py-2 font-medium"
      aria-sort={isActive ? (dir === "asc" ? "ascending" : "descending") : "none"}
    >
      <button
        type="button"
        onClick={() => onSort(column)}
        title={title}
        aria-label={sortByLabel}
        className="inline-flex items-center gap-1 whitespace-nowrap cursor-pointer hover:text-foreground"
      >
        {label}
        {isActive ? (
          dir === "asc" ? (
            <ChevronUp className="h-3 w-3" aria-hidden />
          ) : (
            <ChevronDown className="h-3 w-3" aria-hidden />
          )
        ) : (
          <ChevronsUpDown className="h-3 w-3 opacity-40" aria-hidden />
        )}
      </button>
    </th>
  );
}

function formatPct(value: number | null | undefined, digits = 0): string {
  if (value == null || Number.isNaN(value)) return "—";
  return `${(value * 100).toFixed(digits)}%`;
}

function formatSignedPct(value: number | null | undefined, digits = 1): string {
  if (value == null || Number.isNaN(value)) return "—";
  const pct = (value * 100).toFixed(digits);
  return value > 0 ? `+${pct}%` : `${pct}%`;
}

function todayISO(): string {
  const now = new Date();
  const month = String(now.getMonth() + 1).padStart(2, "0");
  const day = String(now.getDate()).padStart(2, "0");
  return `${now.getFullYear()}-${month}-${day}`;
}

function stanceLabel(stance: string | undefined, t: TFunction): string {
  if (stance === "full") return t("marketPick.stanceFull");
  if (stance === "half_watch") return t("marketPick.stanceHalf");
  return t("marketPick.stanceNone");
}

function mpCycleLabel(phase: string | undefined): string | null {
  if (!phase || phase === "neutral") return null;
  const map: Record<string, string> = {
    freezing: "冰点筑底",
    warming: "试错回暖",
    climax: "主升共振",
    divergence: "高位分歧",
    ebbing: "退潮亏钱",
  };
  return map[phase] || null;
}

function mpHuddleLabel(state: string | undefined): string | null {
  if (!state || state === "neutral") return null;
  const map: Record<string, string> = {
    huddle_active: "主线强抱团",
    bear_huddle: "弱市防守抱团",
    scattered: "散乱电风扇",
    huddle_collapse: "抱团瓦解退潮",
  };
  return map[state] || null;
}

function BreadthThermometer({
  breadth,
  crowding,
  t,
}: {
  breadth: MarketPickBreadth;
  crowding?: RealtimeIndustryCrowding | null;
  t: TFunction;
}) {
  const stateClass =
    breadth.state === "warm"
      ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
      : breadth.state === "cold"
        ? "border-destructive/40 bg-destructive/10 text-destructive"
        : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300";
  const stateLabel =
    breadth.state === "warm"
      ? t("marketPick.breadthWarm")
      : breadth.state === "cold"
        ? t("marketPick.breadthCold")
        : t("marketPick.breadthNeutral");

  return (
    <div
      data-testid="breadth-thermometer"
      className="rounded-lg border bg-muted/20 p-3.5 flex flex-col gap-2.5"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <Activity className="h-4 w-4 text-primary" />
          <span className="text-sm font-semibold">{t("marketPick.breadthTitle")}</span>
          <span className={cn("rounded border px-1.5 py-0.5 text-xs font-medium", stateClass)}>
            {stateLabel}
          </span>
          {mpCycleLabel(breadth.cycle_phase) && (
            <span className="rounded border border-primary/30 bg-primary/10 px-1.5 py-0.5 text-xs font-medium text-primary">
              周期·{mpCycleLabel(breadth.cycle_phase)}
            </span>
          )}
          {mpHuddleLabel(breadth.huddle_state) && (
            <span className="rounded border bg-background px-1.5 py-0.5 text-xs font-medium">
              结构·{mpHuddleLabel(breadth.huddle_state)}
            </span>
          )}
          {breadth.max_streak != null && breadth.max_streak > 0 && (
            <span className="rounded bg-background px-1.5 py-0.5 text-xs font-mono">
              最高 {breadth.max_streak} 连板
            </span>
          )}
          {breadth.top5pct_amount_share != null && (
            <span className="rounded bg-background px-1.5 py-0.5 text-xs font-mono text-muted-foreground">
              前5%吸金 {formatPct(breadth.top5pct_amount_share, 1)}
              {breadth.crowding_pctl_60d != null
                ? ` (分位 ${formatPct(breadth.crowding_pctl_60d, 0)})`
                : ""}
            </span>
          )}
          {crowding?.top3_industry_amount_share != null && (
            <span className="rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 text-xs font-mono text-sky-700 dark:text-sky-300">
              Top3主线吸金 {formatPct(crowding.top3_industry_amount_share, 1)}
            </span>
          )}
        </div>
        <span className="text-xs text-muted-foreground font-mono">
          n={breadth.sample_size}
        </span>
      </div>

      <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 text-xs">
        <div className="rounded border bg-background/60 px-2.5 py-1.5">
          <div className="text-muted-foreground">{t("marketPick.breadthAdv")}</div>
          <div className="font-mono font-semibold text-sm mt-0.5">
            {formatPct(breadth.adv_ratio)}
          </div>
        </div>
        <div className="rounded border bg-background/60 px-2.5 py-1.5">
          <div className="text-muted-foreground">{t("marketPick.breadthMa20")}</div>
          <div className="font-mono font-semibold text-sm mt-0.5">
            {formatPct(breadth.above_ma20_ratio)}
          </div>
        </div>
        <div className="rounded border bg-background/60 px-2.5 py-1.5">
          <div className="text-muted-foreground">{t("marketPick.breadthLimit")}</div>
          <div className="font-mono font-semibold text-sm mt-0.5">
            {breadth.limit_up_count ?? 0}:{breadth.limit_down_count ?? 0}
          </div>
        </div>
        <div className="rounded border bg-background/60 px-2.5 py-1.5">
          <div className="text-muted-foreground">{t("marketPick.breadthRelay")}</div>
          <div className="font-mono font-semibold text-sm mt-0.5">
            {formatSignedPct(breadth.prev_limit_up_premium, 2)}
          </div>
        </div>
        <div className="rounded border bg-background/60 px-2.5 py-1.5">
          <div className="text-muted-foreground">{t("marketPick.breadthVol")}</div>
          <div className="font-mono font-semibold text-sm mt-0.5">
            {breadth.volume_ma20_ratio != null ? `${breadth.volume_ma20_ratio.toFixed(2)}x` : "—"}
          </div>
        </div>
      </div>

      {breadth.summary ? (
        <p className="text-xs text-muted-foreground leading-relaxed">{breadth.summary}</p>
      ) : null}
    </div>
  );
}

function buildHypothesisPrompt(
  board: MarketPickBoardScore,
  asOf: string | undefined,
  members?: MarketPickBoardMembersResponse | null,
): string {
  const rsPct = board.rs_share != null ? `${(board.rs_share * 100).toFixed(0)}%` : "—";
  const knifePct = board.knife_share != null ? `${(board.knife_share * 100).toFixed(0)}%` : "—";
  const ret20 = board.ret_20d != null ? formatSignedPct(board.ret_20d, 1) : "—";
  const topRs = (members?.members || [])
    .filter((m) => m.bucket === "rs" || m.bucket === "dip")
    .slice(0, 12)
    .map((m) => m.symbol);
  const poolLine = topRs.length > 0 ? `\n候选强势/低吸样本：${topRs.join(", ")}` : "";
  return (
    `请基于市场优选（${asOf || "最新"}）的板块观察，帮我为「${board.name}（${board.bk}）」起草一条符合能力圈五栏标准的因果假设，并设计计成本回测与验证门计划：\n` +
    `- 板块类型：${board.board_type === "concept" ? "概念" : "行业"}；排名 #${board.rank ?? "—"}\n` +
    `- 结构数据：强势占比 ${rsPct}、刀口占比 ${knifePct}、可分类 ${board.classified ?? 0} 只、20日等权 ${ret20}` +
    `${poolLine}\n` +
    `请按五栏结构输出：客观观察 / 因果假设（因为…因此…） / 逻辑机制 / 验证计划（数据湖窗口+A股计成本+验证门） / 事前失效条件。`
  );
}

export function MarketPick() {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const [result, setResult] = useState<MarketPickResult | null>(null);
  const [status, setStatus] = useState<MarketPickStatus | null>(null);
  const [loading, setLoading] = useState(true);
  const [scanning, setScanning] = useState(false);
  const [tracking, setTracking] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [history, setHistory] = useState<MarketPickHistorySummary[]>([]);
  const [historyAsOf, setHistoryAsOf] = useState<string | null>(null);
  const [historyDetail, setHistoryDetail] = useState<MarketPickResult | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);

  // Table filtering & pagination state
  const [searchQuery, setSearchQuery] = useState("");
  const [typeFilter, setTypeFilter] = useState<BoardTypeFilter>("all");
  const [hideSkipped, setHideSkipped] = useState(false);
  const [hideDuplicates, setHideDuplicates] = useState(false);
  const [recipeOnly, setRecipeOnly] = useState(false);
  const [showAllRows, setShowAllRows] = useState(false);

  // Board drill-down panel state
  const [inspectBoard, setInspectBoard] = useState<MarketPickBoardScore | null>(null);
  const [inspectData, setInspectData] = useState<MarketPickBoardMembersResponse | null>(null);
  const [inspectLoading, setInspectLoading] = useState(false);
  const [inspectError, setInspectError] = useState<string | null>(null);
  const [bucketFilter, setBucketFilter] = useState<MemberBucketFilter>("all");
  const [copiedCount, setCopiedCount] = useState<number | null>(null);

  // Rank asc matches the scan order; other columns start high-to-low on first click.
  const [sort, setSort] = useState<{ key: BoardSortKey; dir: SortDir }>({
    key: "rank",
    dir: "asc",
  });

  const applyLiveResult = (next: MarketPickResult | null) => {
    setResult(next);
    // A new live scan always returns to "latest"; history pills stay for replay.
    setHistoryAsOf(null);
    setHistoryDetail(null);
  };

  const refreshHistory = async () => {
    try {
      const rows = await api.listMarketPickHistory(30);
      setHistory(Array.isArray(rows) ? rows : []);
    } catch {
      setHistory([]);
    }
  };

  const refreshStatus = async () => {
    if (typeof api.getMarketPickStatus !== "function") return;
    try {
      const diag = await api.getMarketPickStatus();
      setStatus(diag);
    } catch {
      /* status bar is optional telemetry */
    }
  };

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const board = await api.getMarketPick();
        if (cancelled) return;
        applyLiveResult(board.result ?? null);
        await Promise.all([refreshHistory(), refreshStatus()]);
      } catch (e) {
        if (!cancelled) setError(e instanceof Error ? e.message : t("marketPick.loadFailed"));
      } finally {
        if (!cancelled) setLoading(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [t]);

  const liveResult = result;
  const viewResult = historyAsOf && historyDetail ? historyDetail : liveResult;

  const ranked = useMemo(() => {
    const rows = [...(viewResult?.boards || [])];
    rows.sort((left, right) => compareBoards(left, right, sort.key, sort.dir));
    return rows;
  }, [viewResult, sort]);

  const filtered = useMemo(() => {
    const q = searchQuery.trim().toLowerCase();
    return ranked.filter((row) => {
      if (typeFilter !== "all" && row.board_type !== typeFilter) return false;
      if (hideSkipped && Boolean(row.skip_reason)) return false;
      if (hideDuplicates && Boolean(row.same_stats_as)) return false;
      if (recipeOnly && !row.catalog_key) return false;
      if (q) {
        const hitName = row.name.toLowerCase().includes(q);
        const hitBk = row.bk.toLowerCase().includes(q);
        if (!hitName && !hitBk) return false;
      }
      return true;
    });
  }, [ranked, searchQuery, typeFilter, hideSkipped, hideDuplicates, recipeOnly]);

  const visibleRows = useMemo(() => {
    if (showAllRows || filtered.length <= PAGE_COLLAPSE_LIMIT) return filtered;
    return filtered.slice(0, PAGE_COLLAPSE_LIMIT);
  }, [filtered, showAllRows]);

  const toggleSort = (nextKey: BoardSortKey) => {
    setSort((prev) => {
      if (prev.key === nextKey) {
        return { key: nextKey, dir: prev.dir === "asc" ? "desc" : "asc" };
      }
      // Rank 1 is the top pick, so a fresh click restores low-to-high rank.
      // Delta / Strength / knife / 20-day are "higher is stronger", so they open desc.
      return { key: nextKey, dir: nextKey === "rank" ? "asc" : "desc" };
    });
  };

  const recommended = useMemo(() => {
    const bk = viewResult?.recommended_bk;
    if (!bk) return null;
    return ranked.find((row) => row.bk === bk) ?? null;
  }, [viewResult, ranked]);

  const runScan = async (refreshLists = false) => {
    setScanning(true);
    setError(null);
    // Same-day overwrite uses the live snapshot date, not a replayed history day.
    const force = Boolean(refreshLists || (liveResult && liveResult.as_of === todayISO()));
    try {
      const board = await api.scanMarketPick(
        refreshLists ? { force, refresh_lists: true } : { force },
      );
      applyLiveResult(board.result ?? null);
      await Promise.all([refreshHistory(), refreshStatus()]);
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        setError(t("marketPick.alreadyScanned"));
        try {
          const board = await api.getMarketPick();
          applyLiveResult(board.result ?? null);
          await refreshHistory();
        } catch {
          /* keep the 409 copy */
        }
      } else {
        setError(e instanceof Error ? e.message : t("marketPick.scanFailed"));
      }
    } finally {
      setScanning(false);
    }
  };

  const selectHistoryDay = async (asOf: string | null) => {
    if (!asOf) {
      setHistoryAsOf(null);
      setHistoryDetail(null);
      return;
    }
    setHistoryLoading(true);
    setError(null);
    try {
      const detail = await api.getMarketPickHistoryDay(asOf);
      setHistoryAsOf(asOf);
      setHistoryDetail(detail);
    } catch (e) {
      setError(e instanceof Error ? e.message : t("marketPick.historyLoadFailed"));
    } finally {
      setHistoryLoading(false);
    }
  };

  const trackBoard = async (row: MarketPickBoardScore) => {
    const key = row.catalog_key;
    if (!key) return;
    setTracking(key);
    setError(null);
    try {
      const board = await api.getSectorPick();
      const keys = new Set(board.enabled_keys || []);
      keys.add(key);
      await api.updateSectorPick({ enabled_keys: [...keys] });
      navigate(`/sector-pick?key=${encodeURIComponent(key)}`);
    } catch (e) {
      setError(e instanceof Error ? e.message : t("marketPick.trackFailed"));
    } finally {
      setTracking(null);
    }
  };

  const openInspect = async (row: MarketPickBoardScore) => {
    setInspectBoard(row);
    setInspectData(null);
    setInspectError(null);
    setBucketFilter("all");
    setCopiedCount(null);
    if (typeof api.getMarketPickBoardMembers !== "function") return;
    setInspectLoading(true);
    try {
      const detail = await api.getMarketPickBoardMembers(row.bk, viewResult?.as_of);
      setInspectData(detail);
    } catch (e) {
      setInspectError(e instanceof Error ? e.message : t("marketPick.membersFailed"));
    } finally {
      setInspectLoading(false);
    }
  };

  const startHypothesisInAgent = (
    board: MarketPickBoardScore,
    members?: MarketPickBoardMembersResponse | null,
  ) => {
    const prompt = buildHypothesisPrompt(board, viewResult?.as_of, members);
    navigate(`/agent?prefill=${encodeURIComponent(prompt)}`);
  };

  const copyRsSymbols = async () => {
    const list = (inspectData?.members || [])
      .filter((m) => m.bucket === "rs" || m.bucket === "dip")
      .map((m) => m.symbol);
    if (list.length === 0) return;
    try {
      await navigator.clipboard.writeText(list.join(", "));
      setCopiedCount(list.length);
      setTimeout(() => setCopiedCount(null), 2500);
    } catch {
      /* clipboard may be blocked in non-HTTPS contexts */
    }
  };

  const filteredMembers = useMemo(() => {
    const list = inspectData?.members || [];
    if (bucketFilter === "all") return list;
    return list.filter((m) => m.bucket === bucketFilter);
  }, [inspectData, bucketFilter]);

  if (loading) {
    return (
      <div className="flex h-[60vh] items-center justify-center text-muted-foreground gap-2">
        <Loader2 className="h-4 w-4 animate-spin" />
        {t("marketPick.loading")}
      </div>
    );
  }

  const regimeKey = viewResult?.market_regime ? viewResult.market_regime : null;
  const duplicateCount = ranked.filter((row) => Boolean(row.same_stats_as)).length;
  const skippedCount = ranked.filter((row) => Boolean(row.skip_reason)).length;
  const recipeCount = ranked.filter((row) => Boolean(row.catalog_key)).length;
  const cooldownMins =
    status && status.cooldown_remaining_s > 0
      ? Math.max(1, Math.ceil(status.cooldown_remaining_s / 60))
      : 0;

  return (
    <div className="flex flex-col gap-5 p-6 max-w-6xl mx-auto">
      <div className="flex items-start gap-3">
        <Compass className="h-6 w-6 text-primary mt-0.5 shrink-0" />
        <div className="min-w-0 flex-1">
          <h1 className="text-2xl font-bold">{t("marketPick.title")}</h1>
          <p className="text-sm text-muted-foreground mt-1">{t("marketPick.subtitle")}</p>
          <HorizonStrip regime={regimeKey} horizons={viewResult?.horizons} />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-2.5">
        <button
          type="button"
          onClick={() => runScan(false)}
          disabled={scanning}
          className="inline-flex items-center gap-2 rounded-md bg-primary text-primary-foreground px-3 py-2 text-sm hover:opacity-90 disabled:opacity-50"
        >
          {scanning ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
          {scanning ? t("marketPick.scanning") : t("marketPick.refreshToday")}
        </button>
        <button
          type="button"
          onClick={() => runScan(true)}
          disabled={scanning}
          title={t("marketPick.refreshListsHint")}
          className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-2 text-xs hover:bg-muted disabled:opacity-50"
        >
          <Database className="h-3.5 w-3.5" />
          {t("marketPick.refreshLists")}
        </button>
        {viewResult?.scanned_at && (
          <span className="text-xs text-muted-foreground">
            {t("marketPick.lastScan", { time: viewResult.scanned_at })}
            {viewResult.as_of ? ` · ${viewResult.as_of}` : ""}
          </span>
        )}
        {viewResult ? (
          <span className="text-xs text-muted-foreground">
            {t("marketPick.cacheStats", {
              unique: viewResult.unique_symbols ?? 0,
              ok: viewResult.ohlcv_ok ?? 0,
              missing: Math.max(0, (viewResult.unique_symbols ?? 0) - (viewResult.ohlcv_ok ?? 0)),
            })}
          </span>
        ) : null}
        {viewResult?.bars_source && BARS_SOURCE_LABEL[viewResult.bars_source] ? (
          <span
            className={cn(
              "rounded-md border px-2 py-1 text-xs",
              viewResult.bars_source === "network"
                ? "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                : "border-border bg-muted/40 text-muted-foreground",
            )}
            title={t("marketPick.barsSourceHint")}
          >
            {t("marketPick.barsSource", {
              source: t(BARS_SOURCE_LABEL[viewResult.bars_source]),
            })}
          </span>
        ) : null}
        {viewResult?.price_basis ? (
          <span className="rounded-md border border-border bg-muted/40 px-2 py-1 text-xs text-muted-foreground">
            {viewResult.price_basis === "qfq"
              ? t("marketPick.priceBasisQfq")
              : t("marketPick.priceBasisRaw")}
          </span>
        ) : null}
        {viewResult?.provisional ? (
          <span
            className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-xs text-amber-700 dark:text-amber-300"
            title={t("marketPick.provisionalHint")}
          >
            {t("marketPick.provisionalBadge")}
          </span>
        ) : null}
      </div>

      {status && (status.board_list_date || status.boards_with_members > 0 || status.warm_running || cooldownMins > 0 || status.bulk_checkpoint_pages > 0) ? (
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          {status.board_list_date ? (
            <span className="rounded border px-2 py-0.5 bg-muted/30">
              {t("marketPick.statusListDate", { date: status.board_list_date })}
              {status.total_boards_cached > 0
                ? ` · ${status.boards_with_members}/${status.total_boards_cached}`
                : ""}
            </span>
          ) : null}
          {status.warm_running ? (
            <span className="inline-flex items-center gap-1 rounded border border-primary/30 bg-primary/5 px-2 py-0.5 text-primary">
              <Loader2 className="h-3 w-3 animate-spin" />
              {t("marketPick.statusWarming")}
            </span>
          ) : null}
          {cooldownMins > 0 ? (
            <span className="rounded border border-border bg-muted/30 px-2 py-0.5 text-muted-foreground">
              {t("marketPick.statusCooldown", { mins: cooldownMins })}
            </span>
          ) : null}
          {status.bulk_checkpoint_pages > 0 ? (
            <span className="rounded border border-border bg-muted/40 px-2 py-0.5">
              {t("marketPick.statusCheckpoint", { pages: status.bulk_checkpoint_pages })}
            </span>
          ) : null}
        </div>
      ) : null}

      {viewResult?.degraded_reason ? (
        <div className="rounded-md border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
          {viewResult.degraded_reason}
        </div>
      ) : null}

      {viewResult?.breadth && viewResult.breadth.sample_size > 0 ? (
        <BreadthThermometer
          breadth={viewResult.breadth}
          crowding={viewResult.realtime_industry_crowding}
          t={t}
        />
      ) : null}

      {history.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <div className="text-xs font-medium text-muted-foreground">{t("marketPick.history")}</div>
          <div className="flex flex-wrap gap-1.5">
            <button
              type="button"
              onClick={() => selectHistoryDay(null)}
              disabled={historyLoading}
              className={cn(
                "rounded-md border px-2 py-1 text-xs",
                !historyAsOf ? "border-primary bg-primary/10 text-primary" : "hover:bg-muted",
              )}
            >
              {t("marketPick.historyLatest")}
            </button>
            {history.map((row) => (
              <button
                key={row.as_of}
                type="button"
                onClick={() => selectHistoryDay(row.as_of)}
                disabled={historyLoading}
                title={`${row.recommended_name || row.recommended_bk || "—"} · ${row.stance || "none"}`}
                className={cn(
                  "rounded-md border px-2 py-1 text-xs font-mono",
                  historyAsOf === row.as_of
                    ? "border-primary bg-primary/10 text-primary"
                    : "hover:bg-muted",
                )}
              >
                {row.as_of}
              </button>
            ))}
          </div>
          <p className="text-xs text-muted-foreground">{t("marketPick.historyHint")}</p>
        </div>
      )}

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {error}
        </div>
      )}

      <div className="rounded-lg border p-4">
        {recommended ? (
          <div className="flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-baseline gap-2">
                <h2 className="text-lg font-semibold">{recommended.name}</h2>
                <span className="text-xs rounded-md border px-2 py-0.5">
                  {stanceLabel(viewResult?.stance, t)}
                </span>
                <span className="text-xs text-muted-foreground font-mono">{recommended.bk}</span>
              </div>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => openInspect(recommended)}
                  className="inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs hover:bg-muted"
                >
                  <Users className="h-3.5 w-3.5" />
                  {t("marketPick.inspect")}
                </button>
                <button
                  type="button"
                  onClick={() => startHypothesisInAgent(recommended)}
                  className="inline-flex items-center gap-1 rounded-md border border-primary/40 bg-primary/5 text-primary px-2.5 py-1 text-xs hover:bg-primary/10"
                >
                  <Sparkles className="h-3.5 w-3.5" />
                  {t("marketPick.researchInAgent")}
                </button>
              </div>
            </div>
            <p className="text-sm text-muted-foreground">{viewResult?.reason}</p>
          </div>
        ) : viewResult ? (
          <div className="flex flex-col gap-2">
            <h2 className="text-lg font-semibold">{t("marketPick.noPickTitle")}</h2>
            <p className="text-sm text-muted-foreground">{viewResult.reason || t("marketPick.noPickHint")}</p>
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">{t("marketPick.emptyHero")}</p>
        )}
      </div>

      {ranked.length === 0 ? null : (
        <div className="flex flex-col gap-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
              <div className="relative">
                <Search className="h-3.5 w-3.5 text-muted-foreground absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
                <input
                  type="search"
                  value={searchQuery}
                  onChange={(e) => {
                    setSearchQuery(e.target.value);
                    setShowAllRows(false);
                  }}
                  placeholder={t("marketPick.searchPlaceholder")}
                  aria-label={t("marketPick.searchPlaceholder")}
                  className="rounded-md border bg-background pl-8 pr-3 py-1.5 text-xs w-56 focus:outline-none focus:ring-1 focus:ring-primary"
                />
              </div>
              <div className="inline-flex rounded-md border p-0.5 text-xs">
                {(["all", "industry", "concept"] as const).map((kind) => (
                  <button
                    key={kind}
                    type="button"
                    onClick={() => {
                      setTypeFilter(kind);
                      setShowAllRows(false);
                    }}
                    className={cn(
                      "rounded px-2.5 py-1 transition-colors",
                      typeFilter === kind
                        ? "bg-primary text-primary-foreground"
                        : "text-muted-foreground hover:text-foreground",
                    )}
                  >
                    {kind === "all"
                      ? t("marketPick.filterAll")
                      : kind === "industry"
                        ? t("marketPick.industry")
                        : t("marketPick.concept")}
                  </button>
                ))}
              </div>
              <button
                type="button"
                onClick={() => setHideSkipped((prev) => !prev)}
                className={cn(
                  "rounded-md border px-2.5 py-1 text-xs",
                  hideSkipped ? "border-primary bg-primary/10 text-primary" : "hover:bg-muted",
                )}
              >
                {t("marketPick.filterHideSkipped")} ({skippedCount})
              </button>
              {duplicateCount > 0 ? (
                <button
                  type="button"
                  onClick={() => setHideDuplicates((prev) => !prev)}
                  className={cn(
                    "rounded-md border px-2.5 py-1 text-xs",
                    hideDuplicates ? "border-primary bg-primary/10 text-primary" : "hover:bg-muted",
                  )}
                >
                  {t("marketPick.filterHideDup")} ({duplicateCount})
                </button>
              ) : null}
              {recipeCount > 0 ? (
                <button
                  type="button"
                  onClick={() => setRecipeOnly((prev) => !prev)}
                  className={cn(
                    "rounded-md border px-2.5 py-1 text-xs",
                    recipeOnly ? "border-primary bg-primary/10 text-primary" : "hover:bg-muted",
                  )}
                >
                  {t("marketPick.filterRecipeOnly")} ({recipeCount})
                </button>
              ) : null}
            </div>
            <span className="text-xs text-muted-foreground font-mono">
              {t("marketPick.showingCount", {
                shown: visibleRows.length,
                total: filtered.length,
              })}
            </span>
          </div>

          <div className="overflow-x-auto rounded-md border">
            <table className="w-full text-sm">
              <thead className="bg-muted/40 text-left text-xs text-muted-foreground">
                <tr>
                  <SortableHeader
                    label={t("marketPick.colRank")}
                    column="rank"
                    activeKey={sort.key}
                    dir={sort.dir}
                    sortByLabel={t("marketPick.sortBy", { column: t("marketPick.colRank") })}
                    onSort={toggleSort}
                  />
                  <th className="px-3 py-2 font-medium">{t("marketPick.colBoard")}</th>
                  <SortableHeader
                    label={t("marketPick.colDelta")}
                    column="delta"
                    activeKey={sort.key}
                    dir={sort.dir}
                    sortByLabel={t("marketPick.sortBy", { column: t("marketPick.colDelta") })}
                    glossary={
                      viewResult?.delta_baseline_as_of
                        ? t("marketPick.colDeltaHint", { date: viewResult.delta_baseline_as_of })
                        : undefined
                    }
                    onSort={toggleSort}
                  />
                  <SortableHeader
                    label={t("marketPick.colRs")}
                    column="rs"
                    activeKey={sort.key}
                    dir={sort.dir}
                    sortByLabel={t("marketPick.sortBy", { column: t("marketPick.colRs") })}
                    glossary={t("monitor.hintRsShare")}
                    onSort={toggleSort}
                  />
                  <SortableHeader
                    label={t("marketPick.colKnife")}
                    column="knife"
                    activeKey={sort.key}
                    dir={sort.dir}
                    sortByLabel={t("marketPick.sortBy", { column: t("marketPick.colKnife") })}
                    glossary={t("monitor.hintKnifeShare")}
                    onSort={toggleSort}
                  />
                  <th className="px-3 py-2 font-medium">{t("marketPick.colClassified")}</th>
                  <SortableHeader
                    label={t("marketPick.colRet20")}
                    column="ret20"
                    activeKey={sort.key}
                    dir={sort.dir}
                    sortByLabel={t("marketPick.sortBy", { column: t("marketPick.colRet20") })}
                    onSort={toggleSort}
                  />
                  <th className="px-3 py-2 font-medium">{t("marketPick.colRecipe")}</th>
                  <th className="px-3 py-2 font-medium">{t("marketPick.colActions")}</th>
                </tr>
              </thead>
              <tbody>
                {visibleRows.map((row) => {
                  const isHero = row.bk === viewResult?.recommended_bk;
                  const delta = row.rank_delta;
                  return (
                    <tr key={row.bk} className={cn("border-t", isHero && "bg-primary/5")}>
                      <td className="px-3 py-2 font-mono">{row.rank ?? "—"}</td>
                      <td className="px-3 py-2">
                        <button
                          type="button"
                          onClick={() => openInspect(row)}
                          className="text-left hover:underline underline-offset-2"
                        >
                          <div className="font-medium">{row.name}</div>
                        </button>
                        <div className="text-xs text-muted-foreground font-mono flex flex-wrap items-center gap-1.5">
                          <span>
                            {row.bk}
                            {row.board_type === "concept"
                              ? ` · ${t("marketPick.concept")}`
                              : ` · ${t("marketPick.industry")}`}
                          </span>
                          {row.same_stats_as ? (
                            <span className="rounded border px-1 py-0 text-[10px] bg-muted/40">
                              {t("marketPick.duplicateOf", { bk: row.same_stats_as })}
                            </span>
                          ) : null}
                        </div>
                        {row.skip_reason ? (
                          <div className="text-xs text-muted-foreground mt-0.5">{row.skip_reason}</div>
                        ) : null}
                      </td>
                      <td
                        className="px-3 py-2 font-mono text-xs"
                        title={
                          row.rs_delta != null
                            ? `ΔRS: ${formatSignedPct(row.rs_delta, 1)}`
                            : undefined
                        }
                      >
                        {delta == null ? (
                          <span className="text-muted-foreground">—</span>
                        ) : delta > 0 ? (
                          <span className="text-emerald-600 dark:text-emerald-400 font-medium">
                            ▲{delta}
                          </span>
                        ) : delta < 0 ? (
                          <span className="text-rose-600 dark:text-rose-400">▼{Math.abs(delta)}</span>
                        ) : (
                          <span className="text-muted-foreground">0</span>
                        )}
                      </td>
                      <td className="px-3 py-2 cursor-help" title={t("monitor.hintRsShare")}>
                        {formatPct(row.rs_share)}
                      </td>
                      <td className="px-3 py-2 cursor-help" title={t("monitor.hintKnifeShare")}>
                        {formatPct(row.knife_share)}
                      </td>
                      <td className="px-3 py-2 font-mono">
                        {row.classified ?? 0}/{row.universe_size ?? 0}
                      </td>
                      <td className="px-3 py-2 font-mono">{formatPct(row.ret_20d, 1)}</td>
                      <td className="px-3 py-2">
                        {row.catalog_name ? (
                          <span className="inline-flex flex-wrap items-center gap-1">
                            <span>{row.catalog_name}</span>
                            <span
                              className="whitespace-nowrap text-[10px] rounded border border-dashed border-amber-500/70 px-1 py-0.5 text-amber-800 dark:text-amber-300"
                              title={t("marketPick.researchOnlyHint")}
                            >
                              {t("marketPick.researchOnly")}
                            </span>
                          </span>
                        ) : (
                          <span className="text-muted-foreground">{t("marketPick.noRecipe")}</span>
                        )}
                      </td>
                      <td className="px-3 py-2">
                        <div className="flex flex-wrap items-center gap-1.5">
                          <button
                            type="button"
                            onClick={() => openInspect(row)}
                            className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs hover:bg-muted"
                          >
                            {t("marketPick.inspect")}
                          </button>
                          {row.catalog_key ? (
                            <button
                              type="button"
                              onClick={() => trackBoard(row)}
                              disabled={tracking === row.catalog_key || scanning}
                              className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs hover:bg-muted disabled:opacity-50"
                            >
                              {tracking === row.catalog_key ? (
                                <Loader2 className="h-3 w-3 animate-spin" />
                              ) : null}
                              {t("marketPick.track")}
                            </button>
                          ) : (
                            <span className="text-xs text-muted-foreground">{t("marketPick.tapeOnly")}</span>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {filtered.length > PAGE_COLLAPSE_LIMIT ? (
            <div className="flex justify-center">
              <button
                type="button"
                onClick={() => setShowAllRows((prev) => !prev)}
                className="rounded-md border px-4 py-1.5 text-xs hover:bg-muted"
              >
                {showAllRows
                  ? t("marketPick.showLess")
                  : t("marketPick.showMore", { more: filtered.length - PAGE_COLLAPSE_LIMIT })}
              </button>
            </div>
          ) : null}
        </div>
      )}

      {inspectBoard ? (
        <div
          role="dialog"
          aria-modal="true"
          aria-label={t("marketPick.membersTitle", {
            name: inspectBoard.name,
            bk: inspectBoard.bk,
          })}
          className="fixed inset-0 z-50 flex justify-end bg-black/40"
          onClick={() => setInspectBoard(null)}
        >
          <div
            className="w-full max-w-2xl bg-background border-l h-full flex flex-col shadow-xl"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="flex items-start justify-between gap-3 border-b p-4">
              <div>
                <h2 className="text-base font-semibold">
                  {t("marketPick.membersTitle", {
                    name: inspectBoard.name,
                    bk: inspectBoard.bk,
                  })}
                </h2>
                <p className="text-xs text-muted-foreground mt-0.5 font-mono">
                  {inspectData?.as_of || viewResult?.as_of || ""}
                  {inspectData?.price_basis
                    ? ` · ${inspectData.price_basis === "qfq" ? t("marketPick.priceBasisQfq") : t("marketPick.priceBasisRaw")}`
                    : ""}
                  {inspectData ? ` · ${inspectData.classified}/${inspectData.total_members}` : ""}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setInspectBoard(null)}
                aria-label={t("marketPick.close")}
                className="rounded-md border p-1.5 hover:bg-muted"
              >
                <X className="h-4 w-4" />
              </button>
            </div>

            <div className="flex flex-wrap items-center justify-between gap-2 border-b px-4 py-2.5 bg-muted/20">
              <div className="flex flex-wrap gap-1.5 text-xs">
                {(
                  [
                    ["all", t("marketPick.bucketAll"), inspectData?.members.length ?? 0],
                    ["rs", t("marketPick.bucketRs"), inspectData?.counts.rs ?? 0],
                    ["dip", t("marketPick.bucketDip"), inspectData?.counts.dip ?? 0],
                    ["knife", t("marketPick.bucketKnife"), inspectData?.counts.knife ?? 0],
                    ["other", t("marketPick.bucketOther"), inspectData?.counts.other ?? 0],
                  ] as const
                ).map(([key, label, count]) => (
                  <button
                    key={key}
                    type="button"
                    onClick={() => setBucketFilter(key)}
                    className={cn(
                      "rounded-md border px-2 py-1",
                      bucketFilter === key
                        ? "border-primary bg-primary/10 text-primary font-medium"
                        : "hover:bg-muted",
                    )}
                  >
                    {label} ({count})
                  </button>
                ))}
              </div>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={copyRsSymbols}
                  disabled={
                    !inspectData ||
                    (inspectData.counts.rs ?? 0) + (inspectData.counts.dip ?? 0) === 0
                  }
                  className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs hover:bg-muted disabled:opacity-40"
                >
                  <Copy className="h-3 w-3" />
                  {copiedCount != null
                    ? t("marketPick.membersCopied", { count: copiedCount })
                    : t("marketPick.membersCopyRs")}
                </button>
                <button
                  type="button"
                  onClick={() => startHypothesisInAgent(inspectBoard, inspectData)}
                  className="inline-flex items-center gap-1 rounded-md bg-primary text-primary-foreground px-2.5 py-1 text-xs hover:opacity-90"
                >
                  <Sparkles className="h-3 w-3" />
                  {t("marketPick.membersStartHypothesis")}
                </button>
              </div>
            </div>

            <div className="flex-1 overflow-y-auto p-4">
              {inspectLoading ? (
                <div className="flex items-center justify-center py-16 text-sm text-muted-foreground gap-2">
                  <Loader2 className="h-4 w-4 animate-spin" />
                  {t("marketPick.membersLoading")}
                </div>
              ) : inspectError ? (
                <div className="rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
                  {inspectError}
                </div>
              ) : filteredMembers.length === 0 ? (
                <p className="text-sm text-muted-foreground text-center py-12">
                  {t("marketPick.membersEmpty")}
                </p>
              ) : (
                <div className="divide-y rounded-md border text-xs">
                  <div className="grid grid-cols-6 gap-2 bg-muted/40 px-3 py-2 font-medium text-muted-foreground">
                    <span>{t("marketPick.colSymbol")}</span>
                    <span>{t("marketPick.colBucket")}</span>
                    <span className="text-right">{t("marketPick.colClose")}</span>
                    <span className="text-right">{t("marketPick.colRet20")}</span>
                    <span className="text-right">{t("marketPick.colBias20")}</span>
                    <span className="text-right">{t("marketPick.colAction")}</span>
                  </div>
                  {filteredMembers.map((m) => {
                    const badgeClass =
                      m.bucket === "rs"
                        ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                        : m.bucket === "dip"
                          ? "border-sky-500/40 bg-sky-500/10 text-sky-700 dark:text-sky-300"
                          : m.bucket === "knife"
                            ? "border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                            : "border-border bg-muted/40 text-muted-foreground";
                    return (
                      <div key={m.symbol} className="grid grid-cols-6 gap-2 px-3 py-2 items-center">
                        <span className="font-mono font-medium">{m.symbol}</span>
                        <span>
                          <span className={cn("rounded border px-1.5 py-0.5 text-[11px]", badgeClass)}>
                            {m.bucket === "rs"
                              ? t("marketPick.bucketRs")
                              : m.bucket === "dip"
                                ? t("marketPick.bucketDip")
                                : m.bucket === "knife"
                                  ? t("marketPick.bucketKnife")
                                  : m.bucket}
                          </span>
                        </span>
                        <span className="text-right font-mono">
                          {m.close != null ? m.close.toFixed(2) : "—"}
                        </span>
                        <span className="text-right font-mono">{formatSignedPct(m.ret_20d, 1)}</span>
                        <span className="text-right font-mono">{formatSignedPct(m.bias_ma20, 1)}</span>
                        <span className="text-right font-mono text-muted-foreground">
                          {m.action || "—"}
                        </span>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>
          </div>
        </div>
      ) : null}

      <p className="text-xs text-muted-foreground">
        {t("marketPick.disclaimer")}{" "}
        <Link to="/sector-pick" className="underline underline-offset-2">
          {t("layout.sectorPick")}
        </Link>
      </p>
    </div>
  );
}
