import { useMemo, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  AlertTriangle,
  ArrowRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  FileText,
  ListChecks,
  Loader2,
  RotateCcw,
  Square,
  X,
} from "lucide-react";
import { cn } from "@/lib/utils";

export type BatchReviewItemStatus = "pending" | "running" | "done" | "error" | "cancelled";

export interface BatchReviewItem {
  run_id: string;
  title: string;
  status: BatchReviewItemStatus;
  asOf?: string;
  tradable?: boolean;
  holdingsCount?: number;
  entered?: string[];
  exited?: string[];
  heldCount?: number;
  focusSymbols?: string[];
  buyFocusSymbols?: string[];
  exitPositionSymbols?: string[];
  paperNav?: number | null;
  paperFills?: number;
  digestMarkdown?: string | null;
  error?: string;
}

interface BatchReviewPanelProps {
  items: BatchReviewItem[];
  running: boolean;
  activeRunId: string;
  onStop: () => void;
  onRetryFailed: () => void;
  onSelectRun: (runId: string) => void;
  onClose: () => void;
}

function hasHighlightSignal(item: BatchReviewItem): boolean {
  if (item.status === "error") return true;
  return (
    (item.entered?.length ?? 0) > 0 ||
    (item.exited?.length ?? 0) > 0 ||
    (item.buyFocusSymbols?.length ?? 0) > 0 ||
    (item.focusSymbols?.length ?? 0) > 0 ||
    (item.exitPositionSymbols?.length ?? 0) > 0
  );
}

export function BatchReviewPanel({
  items,
  running,
  activeRunId,
  onStop,
  onRetryFailed,
  onSelectRun,
  onClose,
}: BatchReviewPanelProps) {
  const { t } = useTranslation();
  const [onlyHighlights, setOnlyHighlights] = useState(false);
  const [expandedDigestId, setExpandedDigestId] = useState<string | null>(null);

  const stats = useMemo(() => {
    const total = items.length;
    let done = 0;
    let failed = 0;
    let cancelled = 0;
    let changed = 0;
    let withBuyFocus = 0;
    let currentTitle = "";

    for (const it of items) {
      if (it.status === "running" && !currentTitle) {
        currentTitle = it.title;
      }
      if (it.status === "done") {
        done += 1;
        if ((it.entered?.length ?? 0) > 0 || (it.exited?.length ?? 0) > 0) {
          changed += 1;
        }
        if ((it.buyFocusSymbols?.length ?? 0) > 0 || (it.focusSymbols?.length ?? 0) > 0) {
          withBuyFocus += 1;
        }
      } else if (it.status === "error") {
        failed += 1;
      } else if (it.status === "cancelled") {
        cancelled += 1;
      }
    }
    const processed = done + failed;
    const progressPct = total > 0 ? Math.min(100, Math.round((processed / total) * 100)) : 0;
    const highlightCount = items.filter(hasHighlightSignal).length;
    return {
      total,
      done,
      failed,
      cancelled,
      processed,
      changed,
      withBuyFocus,
      progressPct,
      currentTitle,
      highlightCount,
    };
  }, [items]);

  const visibleItems = useMemo(
    () => (onlyHighlights ? items.filter(hasHighlightSignal) : items),
    [items, onlyHighlights],
  );

  if (items.length === 0) return null;

  return (
    <section
      data-testid="batch-review-panel"
      className="rounded-lg border bg-card p-4 flex flex-col gap-3"
    >
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="flex flex-col gap-1 min-w-0 flex-1">
          <div className="flex flex-wrap items-center gap-2">
            <ListChecks className="h-4 w-4 text-primary shrink-0" />
            <h2 className="text-sm font-semibold">{t("monitor.batchPanelTitle")}</h2>
            <span className="rounded bg-muted px-2 py-0.5 font-mono text-xs text-muted-foreground">
              {stats.processed}/{stats.total}
            </span>
          </div>
          <p className="text-xs text-muted-foreground truncate">
            {running
              ? t("monitor.batchRunningCurrent", {
                  title: stats.currentTitle || "…",
                })
              : t("monitor.batchSummaryStats", {
                  done: stats.done,
                  total: stats.total,
                  changed: stats.changed,
                  focus: stats.withBuyFocus,
                })}
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {!running && stats.total > 1 && (
            <button
              type="button"
              onClick={() => setOnlyHighlights((v) => !v)}
              aria-pressed={onlyHighlights}
              className={cn(
                "inline-flex items-center gap-1 rounded-md border px-2.5 py-1 text-xs",
                onlyHighlights
                  ? "border-primary bg-primary/10 text-primary font-medium"
                  : "text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
            >
              {onlyHighlights
                ? t("monitor.batchFilterHighlightsOn", { count: stats.highlightCount })
                : t("monitor.batchFilterHighlights", { count: stats.highlightCount })}
            </button>
          )}
          {!running && (stats.failed > 0 || stats.cancelled > 0) && (
            <button
              type="button"
              onClick={onRetryFailed}
              className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1 text-xs font-medium hover:bg-muted"
            >
              <RotateCcw className="h-3.5 w-3.5" />
              {t("monitor.batchRetryFailed", { count: stats.failed + stats.cancelled })}
            </button>
          )}
          {running ? (
            <button
              type="button"
              onClick={onStop}
              className="inline-flex items-center gap-1.5 rounded-md border border-destructive/40 px-2.5 py-1 text-xs font-medium text-destructive hover:bg-destructive/5"
            >
              <Square className="h-3 w-3 fill-current" />
              {t("monitor.batchStop")}
            </button>
          ) : (
            <button
              type="button"
              onClick={onClose}
              aria-label={t("monitor.strategyClose")}
              className="rounded-md p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              <X className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>

      {/* Progress Bar */}
      <div
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={stats.total}
        aria-valuenow={stats.processed}
        className="h-2 w-full overflow-hidden rounded-full bg-muted"
      >
        <div
          className={cn(
            "h-full transition-all duration-300",
            stats.failed > 0 ? "bg-amber-500" : "bg-primary",
          )}
          style={{ width: `${stats.progressPct}%` }}
        />
      </div>

      {/* Per-strategy result list */}
      {visibleItems.length === 0 ? (
        <p className="text-xs text-muted-foreground py-2">{t("monitor.batchNoHighlights")}</p>
      ) : (
        <ul className="flex flex-col gap-1.5 max-h-96 overflow-y-auto pr-0.5">
          {visibleItems.map((item) => {
            const isActive = activeRunId.trim() === item.run_id;
            const digestOpen = expandedDigestId === item.run_id;
            const entered = item.entered || [];
            const exited = item.exited || [];
            const buySyms = item.buyFocusSymbols || [];
            const focusSyms = item.focusSymbols || [];
            const exitPosSyms = item.exitPositionSymbols || [];

            return (
              <li
                key={item.run_id}
                data-testid={`batch-review-row-${item.run_id}`}
                className={cn(
                  "rounded-md border px-3 py-2 text-xs flex flex-col gap-2",
                  isActive ? "border-primary/40 bg-primary/[0.04]" : "bg-background",
                )}
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2 min-w-0 flex-1">
                    {item.status === "running" && (
                      <Loader2 className="h-3.5 w-3.5 animate-spin text-primary shrink-0" />
                    )}
                    {item.status === "done" && (
                      <CheckCircle2 className="h-3.5 w-3.5 text-emerald-600 dark:text-emerald-400 shrink-0" />
                    )}
                    {item.status === "error" && (
                      <AlertTriangle className="h-3.5 w-3.5 text-destructive shrink-0" />
                    )}
                    {(item.status === "pending" || item.status === "cancelled") && (
                      <Clock className="h-3.5 w-3.5 text-muted-foreground shrink-0" />
                    )}

                    <span className="font-medium text-foreground truncate max-w-md" title={item.title}>
                      {item.title}
                    </span>

                    {isActive && (
                      <span className="rounded bg-primary/15 px-1.5 py-0.5 text-[10px] font-medium text-primary">
                        {t("monitor.maintainRunsActive")}
                      </span>
                    )}

                    {item.status === "done" && typeof item.tradable === "boolean" && (
                      <span
                        className={cn(
                          "rounded px-1.5 py-0.5 text-[10px] font-medium",
                          item.tradable
                            ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-400"
                            : "border border-dashed border-amber-500/70 text-amber-800 dark:text-amber-300",
                        )}
                      >
                        {item.tradable ? t("monitor.laneTradable") : t("monitor.researchOnly")}
                      </span>
                    )}

                    {item.status === "cancelled" && (
                      <span className="text-muted-foreground">{t("monitor.batchCancelledTag")}</span>
                    )}
                  </div>

                  {item.status === "done" && (
                    <div className="flex flex-wrap items-center gap-1.5 shrink-0">
                      {item.digestMarkdown && (
                        <button
                          type="button"
                          onClick={() =>
                            setExpandedDigestId((prev) => (prev === item.run_id ? null : item.run_id))
                          }
                          className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px] text-muted-foreground hover:bg-muted hover:text-foreground"
                        >
                          <FileText className="h-3 w-3" />
                          {t("monitor.batchDigestToggle")}
                          {digestOpen ? (
                            <ChevronUp className="h-3 w-3" />
                          ) : (
                            <ChevronDown className="h-3 w-3" />
                          )}
                        </button>
                      )}
                      {!isActive && (
                        <button
                          type="button"
                          disabled={running}
                          onClick={() => onSelectRun(item.run_id)}
                          className="inline-flex items-center gap-1 rounded border px-2 py-0.5 text-[11px] font-medium text-primary hover:bg-muted disabled:opacity-40"
                        >
                          {t("monitor.batchOpenBoard")}
                          <ArrowRight className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                  )}
                </div>

                {/* Metrics & Signal Chips */}
                {item.status === "done" && (
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                    <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-muted-foreground">
                      {t("monitor.batchHoldingsChip", { count: item.holdingsCount ?? 0 })}
                    </span>
                    {entered.length > 0 && (
                      <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-emerald-700 dark:text-emerald-400">
                        +{t("monitor.opsEntered")} {entered.slice(0, 4).join(", ")}
                        {entered.length > 4 ? ` +${entered.length - 4}` : ""}
                      </span>
                    )}
                    {exited.length > 0 && (
                      <span className="rounded bg-rose-500/15 px-1.5 py-0.5 font-mono text-rose-700 dark:text-rose-400">
                        -{t("monitor.opsExited")} {exited.slice(0, 4).join(", ")}
                        {exited.length > 4 ? ` +${exited.length - 4}` : ""}
                      </span>
                    )}
                    {buySyms.length > 0 ? (
                      <span className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono font-semibold text-emerald-700 dark:text-emerald-400">
                        ★ {t("monitor.batchBuyPlanChip", { symbols: buySyms.join(", ") })}
                      </span>
                    ) : focusSyms.length > 0 ? (
                      <span className="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-sky-700 dark:text-sky-400">
                        {t("monitor.batchFocusChip", { symbols: focusSyms.join(", ") })}
                      </span>
                    ) : null}
                    {exitPosSyms.length > 0 && (
                      <span className="rounded bg-rose-500/15 px-1.5 py-0.5 font-mono font-semibold text-rose-700 dark:text-rose-400">
                        ⚠ {t("monitor.batchExitAlertChip", { symbols: exitPosSyms.join(", ") })}
                      </span>
                    )}
                    {(item.paperFills ?? 0) > 0 && (
                      <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-muted-foreground">
                        {t("monitor.batchPaperFillsChip", { count: item.paperFills ?? 0 })}
                      </span>
                    )}
                  </div>
                )}

                {item.status === "error" && item.error && (
                  <p className="text-[11px] text-destructive break-words">{item.error}</p>
                )}

                {digestOpen && item.digestMarkdown && (
                  <pre className="mt-1 whitespace-pre-wrap rounded border bg-muted/20 p-2.5 font-sans text-xs leading-relaxed text-foreground/90">
                    {item.digestMarkdown}
                  </pre>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </section>
  );
}
