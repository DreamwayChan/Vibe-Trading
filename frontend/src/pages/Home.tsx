import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useTranslation } from "react-i18next";
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  Bot,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Clock,
  Coins,
  Compass,
  Crosshair,
  Database,
  FileText,
  Layers,
  Loader2,
  Play,
  RotateCcw,
  Sparkles,
  Square,
  Table2,
  Target,
} from "lucide-react";
import { BatchReviewPanel } from "@/components/monitor/BatchReviewPanel";
import { api } from "@/lib/api";
import { cn } from "@/lib/utils";
import { useDailyReviewStore, type ReviewStepId, type ReviewStepStatus } from "@/stores/dailyReview";

function formatDuration(ms?: number): string | null {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${Math.max(1, Math.round(ms))}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function StepStatusIcon({ status, index }: { status: ReviewStepStatus; index: number }) {
  if (status === "running") {
    return (
      <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-primary/15 text-primary">
        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden />
      </span>
    );
  }
  if (status === "done") {
    return (
      <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-emerald-500/15 text-emerald-600 dark:text-emerald-400">
        <CheckCircle2 className="h-3.5 w-3.5" aria-hidden />
      </span>
    );
  }
  if (status === "error") {
    return (
      <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-destructive/15 text-destructive">
        <AlertTriangle className="h-3.5 w-3.5" aria-hidden />
      </span>
    );
  }
  if (status === "cancelled") {
    return (
      <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-amber-500/15 text-amber-600 dark:text-amber-400">
        <Clock className="h-3.5 w-3.5" aria-hidden />
      </span>
    );
  }
  return (
    <span className="flex h-6 w-6 shrink-0 items-center justify-center rounded-full border bg-muted/40 font-mono text-xs font-medium text-muted-foreground">
      {index + 1}
    </span>
  );
}

export function Home() {
  const { t } = useTranslation();
  const navigate = useNavigate();

  const running = useDailyReviewStore((s) => s.running);
  const steps = useDailyReviewStore((s) => s.steps);
  const batchItems = useDailyReviewStore((s) => s.batchItems);
  const activeMonitorRunId = useDailyReviewStore((s) => s.activeMonitorRunId);
  const finishedAt = useDailyReviewStore((s) => s.finishedAt);
  const startReview = useDailyReviewStore((s) => s.startReview);
  const retryFailedBatchItems = useDailyReviewStore((s) => s.retryFailedBatchItems);
  const stopReview = useDailyReviewStore((s) => s.stopReview);

  const [batchDrawerOpen, setBatchDrawerOpen] = useState(true);

  const doneCount = steps.filter((s) => s.status === "done").length;
  const hasStartedOnce = steps.some((s) => s.status !== "pending") || Boolean(finishedAt);
  const hasIncomplete = steps.some((s) => s.status === "error" || s.status === "cancelled");
  const progressPct = Math.round((doneCount / steps.length) * 100);

  const STEP_META: Record<
    ReviewStepId,
    { title: string; hint: string; to: string }
  > = {
    dataCenter: {
      title: t("home.step1Name"),
      hint: t("home.step1Hint"),
      to: "/data-center",
    },
    capitalFlow: {
      title: t("home.step2Name"),
      hint: t("home.step2Hint"),
      to: "/capital-flow",
    },
    marketPick: {
      title: t("home.step3Name"),
      hint: t("home.step3Hint"),
      to: "/market-pick",
    },
    sectorPick: {
      title: t("home.step4Name"),
      hint: t("home.step4Hint"),
      to: "/sector-pick",
    },
    monitorBatch: {
      title: t("home.step5Name"),
      hint: t("home.step5Hint"),
      to: "/monitor",
    },
  };

  const LOOP_STEPS = [
    t("home.loopLake"),
    t("home.loopHypothesis"),
    t("home.loopBacktest"),
    t("home.loopGate"),
    t("home.loopPlan"),
  ];

  const CORE_MODULES = [
    {
      to: "/data-center",
      icon: Database,
      title: t("home.modDataCenterTitle"),
      desc: t("home.modDataCenterDesc"),
    },
    {
      to: "/capital-flow",
      icon: Coins,
      title: t("home.modCapitalTitle"),
      desc: t("home.modCapitalDesc"),
    },
    {
      to: "/market-pick",
      icon: Compass,
      title: t("home.modMarketTitle"),
      desc: t("home.modMarketDesc"),
    },
    {
      to: "/sector-pick",
      icon: Target,
      title: t("home.modSectorTitle"),
      desc: t("home.modSectorDesc"),
    },
    {
      to: "/monitor",
      icon: Crosshair,
      title: t("home.modMonitorTitle"),
      desc: t("home.modMonitorDesc"),
    },
    {
      to: "/agent",
      icon: Bot,
      title: t("home.modAgentTitle"),
      desc: t("home.modAgentDesc"),
    },
  ];

  const TOOLBOX = [
    {
      to: "/alpha-zoo",
      icon: Layers,
      title: t("home.toolAlphaTitle"),
      desc: t("home.toolAlphaDesc"),
    },
    {
      to: "/reports",
      icon: FileText,
      title: t("home.toolReportsTitle"),
      desc: t("home.toolReportsDesc"),
    },
    {
      to: "/tables",
      icon: Table2,
      title: t("home.toolTablesTitle"),
      desc: t("home.toolTablesDesc"),
    },
    {
      to: "/correlation",
      icon: BarChart3,
      title: t("home.toolCorrelationTitle"),
      desc: t("home.toolCorrelationDesc"),
    },
    {
      to: "/runtime",
      icon: Activity,
      title: t("home.toolRuntimeTitle"),
      desc: t("home.toolRuntimeDesc"),
    },
  ];

  const handleOpenStrategyBoard = async (targetRunId: string) => {
    try {
      await api.updateMonitor({
        strategy: { type: "run_dir", run_id: targetRunId },
      });
    } catch {
      // Navigate to Monitor even if pointer switch encounters a transient error
    }
    navigate("/monitor");
  };

  const completedStamp = finishedAt
    ? new Date(finishedAt).toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      })
    : null;

  return (
    <div className="mx-auto flex max-w-6xl flex-col gap-6 px-6 py-8">
      {/* Compact Hero */}
      <header className="flex flex-col gap-4 rounded-xl border bg-card p-6">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="max-w-3xl space-y-2">
            <span className="inline-flex items-center gap-1.5 rounded-full border border-primary/30 bg-primary/10 px-2.5 py-0.5 text-xs font-medium text-primary">
              <Sparkles className="h-3 w-3" aria-hidden />
              {t("home.badge")}
            </span>
            <h1 className="text-2xl font-bold tracking-tight sm:text-3xl">{t("home.title")}</h1>
            <p className="text-sm leading-relaxed text-muted-foreground">{t("home.subtitle")}</p>
          </div>

          <div className="flex flex-wrap items-center gap-2.5">
            <Link
              to="/agent"
              className="inline-flex items-center gap-2 rounded-lg border bg-background px-4 py-2 text-sm font-medium hover:bg-muted transition-colors"
            >
              <Bot className="h-4 w-4 text-primary" aria-hidden />
              {t("home.startResearch")}
            </Link>
            <Link
              to="/monitor"
              className="inline-flex items-center gap-1.5 rounded-lg border bg-background px-4 py-2 text-sm font-medium hover:bg-muted transition-colors"
            >
              <Crosshair className="h-4 w-4 text-primary" aria-hidden />
              {t("home.openMonitor")}
            </Link>
          </div>
        </div>

        {/* Core Closed-Loop Pipeline Strip */}
        <div className="flex flex-wrap items-center gap-1.5 border-t pt-3.5 text-xs">
          {LOOP_STEPS.map((item, idx) => (
            <span key={item} className="inline-flex items-center gap-1.5">
              <span className="rounded-md bg-muted/70 px-2.5 py-1 font-medium text-foreground/90">
                {item}
              </span>
              {idx < LOOP_STEPS.length - 1 && (
                <ArrowRight className="h-3.5 w-3.5 text-muted-foreground/50 rtl:rotate-180" aria-hidden />
              )}
            </span>
          ))}
        </div>
      </header>

      {/* One-Click Daily Review Card */}
      <section
        data-testid="one-click-review-card"
        className="flex flex-col gap-4 rounded-xl border bg-card p-5 shadow-sm"
      >
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <h2 className="text-lg font-semibold tracking-tight">{t("home.reviewTitle")}</h2>
              <span className="rounded bg-muted px-2 py-0.5 font-mono text-xs text-muted-foreground">
                {doneCount}/{steps.length}
              </span>
              {!running && completedStamp && (
                <span className="text-xs text-muted-foreground">
                  {t("home.reviewCompletedAt", { time: completedStamp })}
                </span>
              )}
            </div>
            <p className="text-xs leading-relaxed text-muted-foreground">
              {t("home.reviewSubtitle")}
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            {!running && hasIncomplete && (
              <button
                type="button"
                data-testid="btn-one-click-review-retry"
                onClick={() => {
                  setBatchDrawerOpen(true);
                  void startReview({ onlyIncomplete: true });
                }}
                className="inline-flex items-center gap-1.5 rounded-lg border border-primary/40 bg-primary/5 px-3 py-2 text-xs font-medium text-primary hover:bg-primary/10 transition-colors"
              >
                <RotateCcw className="h-3.5 w-3.5" aria-hidden />
                {t("home.reviewRetryIncomplete")}
              </button>
            )}

            {running ? (
              <>
                <button
                  type="button"
                  disabled
                  className="inline-flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground opacity-80"
                >
                  <Loader2 className="h-4 w-4 animate-spin" aria-hidden />
                  {t("home.reviewRunning", { done: doneCount, total: steps.length })}
                </button>
                <button
                  type="button"
                  data-testid="btn-one-click-review-stop"
                  onClick={stopReview}
                  className="inline-flex items-center gap-1.5 rounded-lg border border-destructive/40 px-3 py-2 text-sm font-medium text-destructive hover:bg-destructive/5 transition-colors"
                >
                  <Square className="h-3.5 w-3.5 fill-current" aria-hidden />
                  {t("home.reviewStop")}
                </button>
              </>
            ) : (
              <button
                type="button"
                data-testid="btn-one-click-review"
                onClick={() => {
                  setBatchDrawerOpen(true);
                  void startReview();
                }}
                className="inline-flex items-center gap-2 rounded-lg bg-primary px-4 py-2 text-sm font-medium text-primary-foreground hover:opacity-90 transition"
              >
                <Play className="h-4 w-4 fill-current" aria-hidden />
                {hasStartedOnce ? t("home.reviewRestart") : t("home.reviewStart")}
              </button>
            )}
          </div>
        </div>

        {/* Progress Bar */}
        {(running || hasStartedOnce) && (
          <div
            role="progressbar"
            aria-valuemin={0}
            aria-valuemax={steps.length}
            aria-valuenow={doneCount}
            className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
          >
            <div
              className={cn(
                "h-full transition-all duration-300",
                steps.some((s) => s.status === "error") ? "bg-amber-500" : "bg-primary",
              )}
              style={{ width: `${progressPct}%` }}
            />
          </div>
        )}

        {/* 5 Sequential Steps */}
        <ol className="grid grid-cols-1 gap-2">
          {steps.map((step, index) => {
            const meta = STEP_META[step.id];
            const elapsed = formatDuration(step.durationMs);
            return (
              <li
                key={step.id}
                data-testid={`review-step-${step.id}`}
                data-status={step.status}
                className={cn(
                  "flex flex-wrap items-center justify-between gap-3 rounded-lg border px-3.5 py-2.5 transition-colors",
                  step.status === "running" && "border-primary/50 bg-primary/[0.04]",
                  step.status === "done" && "border-emerald-500/30 bg-emerald-500/[0.03]",
                  step.status === "error" && "border-destructive/40 bg-destructive/[0.03]",
                  step.status === "pending" && "bg-background/60",
                )}
              >
                <div className="flex min-w-0 flex-1 items-start gap-3">
                  <StepStatusIcon status={step.status} index={index} />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-sm font-medium">{meta.title}</span>
                      {elapsed && (
                        <span className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                          {elapsed}
                        </span>
                      )}
                    </div>
                    <p
                      className={cn(
                        "mt-0.5 text-xs leading-relaxed",
                        step.status === "error"
                          ? "text-destructive"
                          : step.detail
                            ? "text-foreground/85"
                            : "text-muted-foreground",
                      )}
                    >
                      {step.detail || meta.hint}
                    </p>
                    {step.warning && (
                      <p className="mt-0.5 text-[11px] text-amber-700 dark:text-amber-400">
                        {step.warning}
                      </p>
                    )}
                  </div>
                </div>

                <div className="flex shrink-0 items-center gap-2">
                  {step.id === "monitorBatch" && batchItems.length > 0 && (
                    <button
                      type="button"
                      onClick={() => setBatchDrawerOpen((v) => !v)}
                      className="inline-flex items-center gap-1 rounded-md border px-2 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
                    >
                      {t("home.reviewToggleBatchDetails", { count: batchItems.length })}
                      {batchDrawerOpen ? (
                        <ChevronUp className="h-3 w-3" aria-hidden />
                      ) : (
                        <ChevronDown className="h-3 w-3" aria-hidden />
                      )}
                    </button>
                  )}
                  <Link
                    to={meta.to}
                    className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs font-medium text-primary hover:bg-primary/10 transition-colors"
                  >
                    {t("home.reviewOpenModule")}
                    <ArrowRight className="h-3 w-3 rtl:rotate-180" aria-hidden />
                  </Link>
                </div>
              </li>
            );
          })}
        </ol>

        {/* Expandable Step-5 Strategy Batch Review Results */}
        {batchDrawerOpen && batchItems.length > 0 && (
          <BatchReviewPanel
            items={batchItems}
            running={running}
            activeRunId={activeMonitorRunId}
            onStop={stopReview}
            onRetryFailed={() => {
              void retryFailedBatchItems();
            }}
            onSelectRun={(targetRunId) => {
              void handleOpenStrategyBoard(targetRunId);
            }}
            onClose={() => setBatchDrawerOpen(false)}
          />
        )}
      </section>

      {/* Core Modules Grid */}
      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          {t("home.modulesSectionTitle")}
        </h2>
        <div className="grid grid-cols-1 gap-3.5 sm:grid-cols-2 lg:grid-cols-3">
          {CORE_MODULES.map(({ to, icon: Icon, title, desc }) => (
            <Link
              key={to}
              to={to}
              className="group flex flex-col gap-2 rounded-xl border bg-card p-4 transition-colors hover:border-primary/40 hover:bg-muted/30"
            >
              <div className="flex items-center justify-between">
                <div className="flex items-center gap-2.5">
                  <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-primary/10 text-primary">
                    <Icon className="h-4 w-4" aria-hidden />
                  </span>
                  <h3 className="text-sm font-semibold group-hover:text-primary transition-colors">
                    {title}
                  </h3>
                </div>
                <ArrowRight
                  className="h-3.5 w-3.5 text-muted-foreground/40 transition-transform group-hover:translate-x-0.5 group-hover:text-primary rtl:rotate-180"
                  aria-hidden
                />
              </div>
              <p className="text-xs leading-relaxed text-muted-foreground">{desc}</p>
            </Link>
          ))}
        </div>
      </section>

      {/* Supporting Research & Engineering Toolbox */}
      <section className="space-y-2.5">
        <h2 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
          {t("home.toolboxSectionTitle")}
        </h2>
        <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-5">
          {TOOLBOX.map(({ to, icon: Icon, title, desc }) => (
            <Link
              key={to}
              to={to}
              className="group flex flex-col gap-1 rounded-lg border bg-card/60 px-3.5 py-2.5 transition-colors hover:border-primary/30 hover:bg-muted/30"
            >
              <div className="flex items-center gap-2">
                <Icon className="h-3.5 w-3.5 shrink-0 text-primary" aria-hidden />
                <span className="truncate text-xs font-semibold group-hover:text-primary transition-colors">
                  {title}
                </span>
              </div>
              <p className="text-[11px] leading-snug text-muted-foreground">{desc}</p>
            </Link>
          ))}
        </div>
      </section>
    </div>
  );
}
