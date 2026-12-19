import { create } from "zustand";
import type { BatchReviewItem } from "@/components/monitor/BatchReviewPanel";
import i18n from "@/i18n";
import { ApiError, api, type MonitorBoard, type RunListItem } from "@/lib/api";
import { dataApi, type Freshness, type IngestJob } from "@/lib/dataClient";
import { invalidateData } from "@/stores/datahub";

export type ReviewStepId =
  | "dataCenter"
  | "capitalFlow"
  | "marketPick"
  | "sectorPick"
  | "monitorBatch";

export type ReviewStepStatus = "pending" | "running" | "done" | "error" | "cancelled";

export interface ReviewStepState {
  id: ReviewStepId;
  status: ReviewStepStatus;
  detail: string;
  warning?: string;
  durationMs?: number;
}

export interface RunReviewOptions {
  /** Only run steps (and strategies) that are not yet "done". */
  onlyIncomplete?: boolean;
  /** Cooldown pause between consecutive network-bound ingests to prevent rate limiting. */
  networkCooldownMs?: number;
  /** Poll interval while waiting on an async Data Center ingest job. */
  pollIntervalMs?: number;
}

export const STEP_ORDER: ReviewStepId[] = [
  "dataCenter",
  "capitalFlow",
  "marketPick",
  "sectorPick",
  "monitorBatch",
];

const DEFAULT_NETWORK_COOLDOWN_MS = 1800;
const DEFAULT_POLL_INTERVAL_MS = 1500;

/**
 * Daily post-close datasets in dependency order.
 *
 * High-frequency full-market feeds (`bars_intraday`, `tick_agg`) are intentionally
 * excluded here: pulling 5,500 per-symbol minute/tick series in one pass takes
 * ~20+ minutes and risks upstream IP rate limits, while none of the daily review
 * boards depend on them.
 */
const DAILY_REVIEW_DATASETS: ReadonlyArray<{
  name: string;
  network: boolean;
  workers?: number;
}> = [
  { name: "calendar", network: true },
  { name: "bars_daily", network: true, workers: 4 },
  { name: "tradability", network: false },
  { name: "market_breadth", network: false },
  { name: "dragon_tiger", network: true },
  { name: "hot_rank", network: true },
];

class ReviewCancelledError extends Error {
  constructor() {
    super("cancelled");
    this.name = "ReviewCancelledError";
  }
}

function createInitialSteps(): ReviewStepState[] {
  return STEP_ORDER.map((id) => ({
    id,
    status: "pending",
    detail: "",
  }));
}

function fmtSignedYi(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "—";
  const yi = value / 1e8;
  const abs = Math.abs(yi).toFixed(1);
  return `${yi >= 0 ? "+" : "−"}${abs}`;
}

export function buildBatchItemFromMonitorResult(
  base: { run_id: string; title: string },
  scannedBoard: MonitorBoard,
  routine?: {
    as_of?: string;
    conviction?: MonitorBoard["conviction"];
    trade_plan?: MonitorBoard["trade_plan"];
    paper_book?: { nav?: number | null; fill_count?: number } | null;
    digest_markdown?: string | null;
  } | null,
): BatchReviewItem {
  const conv = routine?.conviction ?? scannedBoard.conviction ?? null;
  const plan = routine?.trade_plan ?? scannedBoard.trade_plan ?? null;
  const buyFocusSymbols = (plan?.entry_plans || [])
    .filter((p) => p.action === "buy_focus")
    .map((p) => p.symbol);
  const exitPositionSymbols = (plan?.position_actions || [])
    .filter(
      (p) =>
        (p.action === "stop_exit" || p.action === "signal_exit") &&
        (p.matched_strategy_run_id === base.run_id || p.in_strategy_universe !== false),
    )
    .map((p) => p.symbol);

  return {
    run_id: base.run_id,
    title: base.title,
    status: "done",
    asOf: routine?.as_of || scannedBoard.holdings?.[0]?.data_as_of || undefined,
    tradable: scannedBoard.tradable,
    holdingsCount: (scannedBoard.holdings || []).length,
    entered: scannedBoard.ops?.entered || [],
    exited: scannedBoard.ops?.exited || [],
    heldCount: (scannedBoard.ops?.held || []).length,
    focusSymbols: conv?.focus_symbols || [],
    buyFocusSymbols,
    exitPositionSymbols,
    paperNav: routine?.paper_book?.nav ?? null,
    paperFills: routine?.paper_book?.fill_count ?? 0,
    digestMarkdown: routine?.digest_markdown ?? null,
  };
}

interface DailyReviewState {
  running: boolean;
  cancelRequested: boolean;
  activeIngestJobId: string | null;
  timingConfig: {
    networkCooldownMs: number;
    pollIntervalMs: number;
  };
  steps: ReviewStepState[];
  batchItems: BatchReviewItem[];
  usableRunsCache: RunListItem[];
  activeMonitorRunId: string;
  startedAt: string | null;
  finishedAt: string | null;
  startReview: (opts?: RunReviewOptions) => Promise<void>;
  retryFailedBatchItems: (opts?: Omit<RunReviewOptions, "onlyIncomplete">) => Promise<void>;
  stopReview: () => void;
  resetReview: () => void;
}

function isDatasetFresh(
  name: string,
  health: Freshness | undefined,
  asOfDate: string | undefined,
  calendarAvailable: boolean | undefined,
  upstreamBarsUpdated: boolean,
): boolean {
  if (!health || health.status !== "ok") return false;
  if (name === "calendar") {
    return calendarAvailable !== false;
  }
  if (asOfDate && health.date_max && health.date_max < asOfDate) {
    return false;
  }
  if (name === "bars_daily") {
    // Guard against partial single-symbol writes masquerading as a full-market sync.
    return (health.symbols ?? 0) >= 1000;
  }
  if ((name === "tradability" || name === "market_breadth") && upstreamBarsUpdated) {
    return false;
  }
  return true;
}

export const useDailyReviewStore = create<DailyReviewState>((set, get) => {
  const updateStep = (id: ReviewStepId, patch: Partial<ReviewStepState>) => {
    set((state) => ({
      steps: state.steps.map((step) => (step.id === id ? { ...step, ...patch } : step)),
    }));
  };

  const ensureNotCancelled = () => {
    if (get().cancelRequested) {
      throw new ReviewCancelledError();
    }
  };

  const sleepCooperatively = async (ms: number) => {
    if (ms <= 0) {
      ensureNotCancelled();
      return;
    }
    const slice = 100;
    let remaining = ms;
    while (remaining > 0) {
      ensureNotCancelled();
      const wait = Math.min(slice, remaining);
      await new Promise((resolve) => setTimeout(resolve, wait));
      remaining -= wait;
    }
    ensureNotCancelled();
  };

  const awaitIngestJob = async (initialJob: IngestJob, label: string, idx: number, total: number, pollMs: number): Promise<IngestJob> => {
    let current = initialJob;
    set({ activeIngestJobId: current.id });
    try {
      while (current.status === "queued" || current.status === "running") {
        if (get().cancelRequested) {
          try {
            await dataApi.cancelIngest(current.id);
          } catch {
            // Best-effort cooperative cancel
          }
          throw new ReviewCancelledError();
        }
        const pct = Math.round(Math.max(0, Math.min(1, current.progress || 0)) * 100);
        const msg = current.message ? ` · ${current.message}` : "";
        updateStep("dataCenter", {
          detail: i18n.t("home.reviewStep1Syncing", {
            current: idx,
            total,
            dataset: label,
            pct,
            msg,
          }),
        });
        await sleepCooperatively(pollMs);
        current = await dataApi.getIngestJob(current.id);
      }
      return current;
    } finally {
      set({ activeIngestJobId: null });
    }
  };

  const runStep1DataCenter = async (cooldownMs: number, pollMs: number): Promise<boolean> => {
    ensureNotCancelled();
    updateStep("dataCenter", {
      detail: i18n.t("home.reviewStep1Checking"),
      warning: undefined,
    });

    const [overview, ingestStatus] = await Promise.all([
      dataApi.getOverview({ refresh: false }).catch(() => null),
      dataApi.getIngestStatus().catch(() => null),
    ]);

    ensureNotCancelled();

    const freshnessMap = new Map<string, Freshness>();
    for (const item of overview?.freshness ?? []) {
      freshnessMap.set(item.name, item);
    }
    const optionMap = new Map<string, { label: string; runnable: boolean }>();
    for (const opt of ingestStatus?.datasets ?? []) {
      optionMap.set(opt.name, { label: opt.label, runnable: opt.runnable });
    }

    const asOfDate = overview?.as_of?.date;
    const calendarAvailable = overview?.calendar?.available;

    let updatedCount = 0;
    let skippedCount = 0;
    let addedRows = 0;
    let networkCallsMade = 0;
    let barsUpdated = false;
    const warnings: string[] = [];

    const total = DAILY_REVIEW_DATASETS.length;

    for (let i = 0; i < total; i += 1) {
      ensureNotCancelled();
      const target = DAILY_REVIEW_DATASETS[i];
      const opt = optionMap.get(target.name);
      const health = freshnessMap.get(target.name);
      const label = opt?.label || health?.label || target.name;

      if (opt && !opt.runnable) {
        skippedCount += 1;
        continue;
      }

      if (isDatasetFresh(target.name, health, asOfDate, calendarAvailable, barsUpdated)) {
        skippedCount += 1;
        continue;
      }

      // Rate-limit protection: insert a cooldown gap between consecutive network pulls
      if (target.network && networkCallsMade > 0 && cooldownMs > 0) {
        updateStep("dataCenter", {
          detail: i18n.t("home.reviewStep1Cooldown", {
            dataset: label,
          }),
        });
        await sleepCooperatively(cooldownMs);
      }

      updateStep("dataCenter", {
        detail: i18n.t("home.reviewStep1Starting", {
          current: i + 1,
          total,
          dataset: label,
        }),
      });

      let job: IngestJob | null =
        (ingestStatus?.active ?? []).find((a) => a.dataset === target.name) ?? null;

      if (!job) {
        try {
          job = await dataApi.startIngest({
            dataset: target.name,
            ...(target.workers ? { workers: target.workers } : {}),
          });
        } catch (err) {
          if (err instanceof ApiError && err.status === 409) {
            const latestStatus = await dataApi.getIngestStatus().catch(() => null);
            job = (latestStatus?.active ?? []).find((a) => a.dataset === target.name) ?? null;
          }
          if (!job) {
            const msg = err instanceof Error ? err.message : String(err);
            if (target.name === "bars_daily" && !health?.rows) {
              throw new Error(`${label}: ${msg}`);
            }
            warnings.push(`${label}: ${msg}`);
            continue;
          }
        }
      }

      if (target.network) {
        networkCallsMade += 1;
      }

      const finished = await awaitIngestJob(job, label, i + 1, total, pollMs);
      if (finished.status === "cancelled") {
        throw new ReviewCancelledError();
      }
      if (finished.status === "failed") {
        const errMsg = finished.error || finished.message || i18n.t("home.reviewFailedTag");
        if (target.name === "bars_daily" && !health?.rows) {
          throw new Error(`${label}: ${errMsg}`);
        }
        warnings.push(`${label}: ${errMsg}`);
        continue;
      }

      const jobRows = finished.rows ?? finished.report?.rows ?? 0;
      updatedCount += 1;
      addedRows += jobRows;
      if (target.name === "bars_daily" && jobRows > 0) {
        barsUpdated = true;
      }
    }

    invalidateData();

    updateStep("dataCenter", {
      detail: i18n.t("home.reviewStep1Done", {
        updated: updatedCount,
        skipped: skippedCount,
        rows: addedRows.toLocaleString("en-US"),
      }),
      warning: warnings.length > 0 ? warnings.join("；") : undefined,
    });

    return networkCallsMade > 0;
  };

  const runStep2CapitalFlow = async (hadPriorNetworkPull: boolean, cooldownMs: number) => {
    ensureNotCancelled();
    if (hadPriorNetworkPull && cooldownMs > 0) {
      updateStep("capitalFlow", { detail: i18n.t("home.reviewStep2Cooldown") });
      await sleepCooperatively(Math.min(1200, cooldownMs));
    }
    updateStep("capitalFlow", {
      detail: i18n.t("home.reviewStep2Running"),
      warning: undefined,
    });
    const report = await api.getEtfOi({
      window: 120,
      mcap_mode: "circ_mv",
      refresh: true,
    });
    const scoreText =
      typeof report.stats?.score === "number" && Number.isFinite(report.stats.score)
        ? report.stats.score.toFixed(0)
        : "—";
    updateStep("capitalFlow", {
      detail: i18n.t("home.reviewStep2Done", {
        asOf: report.as_of || "—",
        flow: fmtSignedYi(report.stats?.net_flow),
        score: scoreText,
      }),
      warning: report.stale ? i18n.t("home.reviewStep2StaleWarn") : undefined,
    });
  };

  const runStep3MarketPick = async () => {
    ensureNotCancelled();
    updateStep("marketPick", {
      detail: i18n.t("home.reviewStep3Running"),
      warning: undefined,
    });
    // Explicitly local scan (`force: true` without `refresh_lists`), avoiding Eastmoney clist sweeps.
    const board = await api.scanMarketPick({ force: true });
    const res = board.result;
    const recBoard = res?.recommended_bk
      ? (res.boards || []).find((b) => b.bk === res.recommended_bk)
      : null;
    const recLabel = recBoard?.name || res?.recommended_bk || i18n.t("home.reviewWatchStance");
    updateStep("marketPick", {
      detail: i18n.t("home.reviewStep3Done", {
        asOf: res?.as_of || "—",
        boards: res?.boards?.length ?? 0,
        pick: recLabel,
      }),
      warning: res?.degraded_reason || undefined,
    });
  };

  const runStep4SectorPick = async () => {
    ensureNotCancelled();
    updateStep("sectorPick", {
      detail: i18n.t("home.reviewStep4ScanningSectors"),
      warning: undefined,
    });
    const current = await api.getSectorPick();
    const keys =
      current.enabled_keys && current.enabled_keys.length > 0
        ? current.enabled_keys
        : (current.catalog || []).map((c) => c.key);

    const scanned = await api.scanSectorPick(keys.length > 0 ? { enabled_keys: keys } : {});
    ensureNotCancelled();

    updateStep("sectorPick", {
      detail: i18n.t("home.reviewStep4ScanningWind"),
    });
    const wind = await api.getSectorWindCards(keys.length > 0 ? keys : undefined);

    const recKey = scanned.result?.recommended_key;
    const recSector = recKey
      ? (scanned.result?.sectors || []).find((s) => s.key === recKey)?.name ||
        (scanned.catalog || []).find((c) => c.key === recKey)?.name ||
        recKey
      : i18n.t("home.reviewWatchStance");

    const windList = wind.sectors || [];
    const tailwindCount = windList.filter((row) => {
      const st = row.wind?.state;
      return st === "main" || st === "launch";
    }).length;

    updateStep("sectorPick", {
      detail: i18n.t("home.reviewStep4Done", {
        sectors: scanned.result?.sectors?.length ?? keys.length,
        pick: recSector,
        windTotal: windList.length,
        tailwind: tailwindCount,
      }),
    });
  };

  const runStep5MonitorBatch = async (keepCompletedBatchItems: boolean) => {
    ensureNotCancelled();
    updateStep("monitorBatch", {
      detail: i18n.t("home.reviewStep5LoadingRuns"),
      warning: undefined,
    });

    const [monitorBoard, runList] = await Promise.all([
      api.getMonitor().catch(() => null),
      api
        .listRuns(100, { strategyReady: true })
        .catch(() => api.listRuns(100).catch(() => [] as RunListItem[])),
    ]);

    ensureNotCancelled();

    const usableRuns = (Array.isArray(runList) ? runList : []).filter(
      (run) => run.has_signal_engine !== false && !run.archived,
    );
    const initialActiveRunId = (monitorBoard?.strategy?.run_id || "").trim();
    set({
      usableRunsCache: usableRuns,
      activeMonitorRunId: initialActiveRunId,
    });

    if (usableRuns.length === 0) {
      set({ batchItems: [] });
      updateStep("monitorBatch", {
        detail: i18n.t("home.reviewStep5NoRuns"),
      });
      return;
    }

    let refreshReport = false;
    try {
      refreshReport = window.localStorage.getItem("vibe.monitor.refreshReport") === "1";
    } catch {
      refreshReport = false;
    }

    const existingItems = get().batchItems;
    let targets: RunListItem[] = usableRuns;

    if (keepCompletedBatchItems && existingItems.length > 0) {
      const doneIds = new Set(
        existingItems.filter((it) => it.status === "done").map((it) => it.run_id),
      );
      targets = usableRuns.filter((r) => !doneIds.has(r.run_id));
      const targetIds = new Set(targets.map((r) => r.run_id));
      set({
        batchItems: existingItems.map((it) =>
          targetIds.has(it.run_id) ? { ...it, status: "pending", error: undefined } : it,
        ),
      });
    } else {
      set({
        batchItems: usableRuns.map((r) => ({
          run_id: r.run_id,
          title: (r.title || r.prompt || r.run_id).replace(/\n/g, " ").trim(),
          status: "pending",
        })),
      });
    }

    const targetIds = new Set(targets.map((r) => r.run_id));

    for (let idx = 0; idx < targets.length; idx += 1) {
      if (get().cancelRequested) {
        set((state) => ({
          batchItems: state.batchItems.map((it) =>
            it.status === "pending" && targetIds.has(it.run_id)
              ? { ...it, status: "cancelled" }
              : it,
          ),
        }));
        throw new ReviewCancelledError();
      }

      const r = targets[idx];
      const displayTitle = (r.title || r.prompt || r.run_id).replace(/\n/g, " ").trim();

      set((state) => ({
        batchItems: state.batchItems.map((it) =>
          it.run_id === r.run_id ? { ...it, status: "running", error: undefined } : it,
        ),
      }));

      updateStep("monitorBatch", {
        detail: i18n.t("home.reviewStep5RunningItem", {
          current: idx + 1,
          total: targets.length,
          title: displayTitle,
        }),
      });

      try {
        if (typeof api.runMonitorDailyClose === "function") {
          const preserveActive = Boolean(initialActiveRunId) || idx > 0;
          const res = await api.runMonitorDailyClose({
            run_id: r.run_id,
            refresh_report: refreshReport,
            settle_paper_book: true,
            preserve_active: preserveActive,
          });
          const scannedBoard = res.scanned_board ?? res.board;
          const nextItem = buildBatchItemFromMonitorResult(
            { run_id: r.run_id, title: displayTitle },
            scannedBoard,
            res.routine,
          );
          set((state) => ({
            batchItems: state.batchItems.map((it) => (it.run_id === r.run_id ? nextItem : it)),
            activeMonitorRunId: res.board?.strategy?.run_id || state.activeMonitorRunId,
          }));
        } else {
          await api.updateMonitor({
            strategy: { type: "run_dir", run_id: r.run_id },
          });
          const scannedBoard = await api.scanMonitor({ refresh_report: refreshReport });
          const nextItem = buildBatchItemFromMonitorResult(
            { run_id: r.run_id, title: displayTitle },
            scannedBoard,
            null,
          );
          set((state) => ({
            batchItems: state.batchItems.map((it) => (it.run_id === r.run_id ? nextItem : it)),
          }));
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : i18n.t("monitor.scanFailed");
        set((state) => ({
          batchItems: state.batchItems.map((it) =>
            it.run_id === r.run_id ? { ...it, status: "error", error: msg } : it,
          ),
        }));
      }
    }

    const finalItems = get().batchItems;
    const doneItems = finalItems.filter((it) => it.status === "done");
    const failedItems = finalItems.filter((it) => it.status === "error");
    const changedCount = doneItems.filter(
      (it) => (it.entered?.length ?? 0) > 0 || (it.exited?.length ?? 0) > 0,
    ).length;
    const focusCount = doneItems.filter(
      (it) => (it.buyFocusSymbols?.length ?? 0) > 0 || (it.focusSymbols?.length ?? 0) > 0,
    ).length;

    if (doneItems.length === 0 && failedItems.length > 0) {
      throw new Error(failedItems[0].error || i18n.t("monitor.scanFailed"));
    }

    updateStep("monitorBatch", {
      detail: i18n.t("home.reviewStep5Done", {
        done: doneItems.length,
        total: finalItems.length,
        changed: changedCount,
        focus: focusCount,
      }),
      warning:
        failedItems.length > 0
          ? i18n.t("home.reviewStep5PartialWarn", { failed: failedItems.length })
          : undefined,
    });
  };

  return {
    running: false,
    cancelRequested: false,
    activeIngestJobId: null,
    timingConfig: {
      networkCooldownMs: DEFAULT_NETWORK_COOLDOWN_MS,
      pollIntervalMs: DEFAULT_POLL_INTERVAL_MS,
    },
    steps: createInitialSteps(),
    batchItems: [],
    usableRunsCache: [],
    activeMonitorRunId: "",
    startedAt: null,
    finishedAt: null,

    startReview: async (opts: RunReviewOptions = {}) => {
      if (get().running) return;
      const defaults = get().timingConfig;
      const {
        onlyIncomplete = false,
        networkCooldownMs = defaults.networkCooldownMs,
        pollIntervalMs = defaults.pollIntervalMs,
      } = opts;

      const prevSteps = get().steps;
      const nextSteps: ReviewStepState[] = onlyIncomplete
        ? prevSteps.map((s) =>
            s.status === "done"
              ? s
              : { id: s.id, status: "pending", detail: "", warning: undefined, durationMs: undefined },
          )
        : createInitialSteps();

      set({
        running: true,
        cancelRequested: false,
        activeIngestJobId: null,
        steps: nextSteps,
        ...(onlyIncomplete ? {} : { batchItems: [] }),
        startedAt: new Date().toISOString(),
        finishedAt: null,
      });

      let hadNetworkPull = false;

      try {
        for (const stepId of STEP_ORDER) {
          const currentStep = get().steps.find((s) => s.id === stepId);
          if (onlyIncomplete && currentStep?.status === "done") {
            continue;
          }

          if (get().cancelRequested) {
            throw new ReviewCancelledError();
          }

          const t0 = Date.now();
          updateStep(stepId, {
            status: "running",
            warning: undefined,
            durationMs: undefined,
          });

          try {
            if (stepId === "dataCenter") {
              hadNetworkPull = await runStep1DataCenter(networkCooldownMs, pollIntervalMs);
            } else if (stepId === "capitalFlow") {
              await runStep2CapitalFlow(hadNetworkPull, networkCooldownMs);
              hadNetworkPull = false;
            } else if (stepId === "marketPick") {
              await runStep3MarketPick();
            } else if (stepId === "sectorPick") {
              await runStep4SectorPick();
            } else if (stepId === "monitorBatch") {
              await runStep5MonitorBatch(onlyIncomplete);
            }

            updateStep(stepId, {
              status: "done",
              durationMs: Date.now() - t0,
            });
          } catch (err) {
            if (err instanceof ReviewCancelledError || get().cancelRequested) {
              updateStep(stepId, {
                status: "cancelled",
                detail: i18n.t("home.reviewCancelledDetail"),
                durationMs: Date.now() - t0,
              });
              throw new ReviewCancelledError();
            }
            const msg = err instanceof Error ? err.message : String(err);
            updateStep(stepId, {
              status: "error",
              detail: msg,
              durationMs: Date.now() - t0,
            });
            // Stop the sequential pipeline when an upstream step fails hard so
            // downstream scans do not silently operate on broken state; user can
            // click "重试未完成步骤" once resolved.
            break;
          }
        }
      } catch (err) {
        if (err instanceof ReviewCancelledError) {
          set((state) => ({
            steps: state.steps.map((s) =>
              s.status === "pending" || s.status === "running"
                ? { ...s, status: "cancelled", detail: s.detail || i18n.t("home.reviewCancelledDetail") }
                : s,
            ),
          }));
        }
      } finally {
        set({
          running: false,
          activeIngestJobId: null,
          finishedAt: new Date().toISOString(),
        });
      }
    },

    retryFailedBatchItems: async (opts = {}) => {
      if (get().running) return;
      const {
        networkCooldownMs = DEFAULT_NETWORK_COOLDOWN_MS,
        pollIntervalMs = DEFAULT_POLL_INTERVAL_MS,
      } = opts;
      void networkCooldownMs;
      void pollIntervalMs;

      set({
        running: true,
        cancelRequested: false,
        finishedAt: null,
      });
      const t0 = Date.now();
      updateStep("monitorBatch", {
        status: "running",
        warning: undefined,
      });
      try {
        await runStep5MonitorBatch(true);
        updateStep("monitorBatch", {
          status: "done",
          durationMs: Date.now() - t0,
        });
      } catch (err) {
        if (err instanceof ReviewCancelledError || get().cancelRequested) {
          updateStep("monitorBatch", {
            status: "cancelled",
            detail: i18n.t("home.reviewCancelledDetail"),
            durationMs: Date.now() - t0,
          });
        } else {
          updateStep("monitorBatch", {
            status: "error",
            detail: err instanceof Error ? err.message : String(err),
            durationMs: Date.now() - t0,
          });
        }
      } finally {
        set({
          running: false,
          finishedAt: new Date().toISOString(),
        });
      }
    },

    stopReview: () => {
      const activeJobId = get().activeIngestJobId;
      set({ cancelRequested: true });
      if (activeJobId) {
        void dataApi.cancelIngest(activeJobId).catch(() => {});
      }
    },

    resetReview: () => {
      if (get().running) return;
      set({
        cancelRequested: false,
        activeIngestJobId: null,
        steps: createInitialSteps(),
        batchItems: [],
        startedAt: null,
        finishedAt: null,
      });
    },
  };
});
