import { useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Calendar, History, Loader2, TrendingDown, TrendingUp, Wind } from "lucide-react";
import {
  api,
  type SectorWindHistorySummary,
  type SectorWindSector,
} from "@/lib/api";
import { cn } from "@/lib/utils";

const ACTIONABLE = new Set(["launch", "main"]);

function anchorBadge(anchorState: string | undefined): { label: string; cls: string } {
  if (anchorState === "strong_leader") {
    return { label: "空间龙领涨锚", cls: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300" };
  }
  if (anchorState === "leader_nuclear") {
    return { label: "空间龙断板核按钮", cls: "bg-rose-500/15 text-rose-700 dark:text-rose-400 font-semibold" };
  }
  if (anchorState === "single_spark") {
    return { label: "首板试错火种", cls: "bg-sky-500/15 text-sky-700 dark:text-sky-300" };
  }
  return { label: "暂无连板锚", cls: "bg-muted text-muted-foreground" };
}

function timelineBlockClass(state: string | undefined, isCurrent: boolean): string {
  const base =
    state === "main"
      ? "bg-emerald-500/80 hover:bg-emerald-500"
      : state === "launch"
        ? "bg-sky-500/75 hover:bg-sky-500"
        : state === "divergence"
          ? "bg-amber-500/75 hover:bg-amber-500"
          : state === "fade"
            ? "bg-rose-500/75 hover:bg-rose-500"
            : "bg-muted-foreground/20 hover:bg-muted-foreground/40";
  return cn("h-3.5 w-2.5 rounded-[2px] transition-all cursor-pointer", base, isCurrent && "ring-1 ring-foreground");
}

function fmt(v: number | null | undefined, digits = 3): string {
  return v == null || Number.isNaN(v) ? "—" : v.toFixed(digits);
}

function fmtSigned(v: number | null | undefined, digits = 2): string {
  if (v == null || Number.isNaN(v)) return "—";
  return v > 0 ? `+${v.toFixed(digits)}` : v.toFixed(digits);
}

type WindFilter = "all" | "tailwind" | "headwind" | "improving";

interface WindSnapshotView {
  asOf: string;
  sectors: SectorWindSector[];
}

export function SectorWindPanel({
  keys,
  selectedAsOf,
}: {
  keys?: string[];
  selectedAsOf?: string | null;
}) {
  const { t } = useTranslation();
  const [latestSnap, setLatestSnap] = useState<WindSnapshotView | null>(null);
  const [historyAsOf, setHistoryAsOf] = useState<string | null>(null);
  const [historySnap, setHistorySnap] = useState<WindSnapshotView | null>(null);
  const [dateInput, setDateInput] = useState<string>("");
  const [history, setHistory] = useState<SectorWindHistorySummary[]>([]);
  const [filter, setFilter] = useState<WindFilter>("all");
  const [running, setRunning] = useState(false);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const manualActionRef = useRef(false);
  const prevSelectedAsOfRef = useRef<string | null | undefined>(selectedAsOf);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const getDay = api.getSectorWindHistoryDay;
      if (typeof getDay === "function") {
        try {
          const res = await getDay("latest");
          if (cancelled || !res) return;
          if (!manualActionRef.current) {
            if (Array.isArray(res.history)) setHistory(res.history);
            if (Array.isArray(res.sectors) && (res.as_of || res.sectors.length > 0)) {
              setLatestSnap({ asOf: res.as_of || "", sectors: res.sectors });
            }
          }
          return;
        } catch {
          // Fall back to listSectorWindHistory below when "latest" is unsupported in mocks
        }
      }
      const listFn = api.listSectorWindHistory;
      if (typeof listFn !== "function") return;
      try {
        const rows = await listFn(20);
        if (cancelled || !Array.isArray(rows)) return;
        if (!manualActionRef.current) setHistory(rows);
        if (rows.length > 0 && typeof getDay === "function" && !manualActionRef.current) {
          const day = await getDay(rows[0].as_of);
          if (!cancelled && day && Array.isArray(day.sectors) && !manualActionRef.current) {
            setLatestSnap({ asOf: day.as_of || rows[0].as_of, sectors: day.sectors });
          }
        }
      } catch {
        /* initial snapshot hydration is best-effort */
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  async function selectHistoryDay(targetAsOf: string | null) {
    manualActionRef.current = true;
    setError(null);
    if (!targetAsOf) {
      setDateInput("");
      setHistoryAsOf(null);
      setHistorySnap(null);
      if (!latestSnap && history.length > 0 && typeof api.getSectorWindHistoryDay === "function") {
        setHistoryLoading(true);
        try {
          const res = await api.getSectorWindHistoryDay(history[0].as_of);
          if (res && Array.isArray(res.sectors)) {
            setLatestSnap({ asOf: res.as_of || history[0].as_of, sectors: res.sectors });
            if (Array.isArray(res.history)) setHistory(res.history);
          }
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e));
        } finally {
          setHistoryLoading(false);
        }
      }
      return;
    }

    setDateInput("");
    const hasSavedSnap = history.some((h) => h.as_of === targetAsOf);
    if (typeof api.getSectorWindHistoryDay === "function" && (hasSavedSnap || history.length === 0)) {
      setHistoryLoading(true);
      try {
        const res = await api.getSectorWindHistoryDay(targetAsOf);
        const resolved = res.as_of || targetAsOf;
        setHistoryAsOf(resolved);
        setHistorySnap({ asOf: resolved, sectors: res.sectors });
        if (Array.isArray(res.history)) setHistory(res.history);
        return;
      } catch {
        // Snapshot for targetAsOf not on disk yet (e.g. parent date or timeline jump) — compute below
      } finally {
        setHistoryLoading(false);
      }
    }
    await runForDate(targetAsOf);
  }

  useEffect(() => {
    if (prevSelectedAsOfRef.current === selectedAsOf) {
      if (selectedAsOf) {
        void selectHistoryDay(selectedAsOf);
      }
      return;
    }
    prevSelectedAsOfRef.current = selectedAsOf;
    void selectHistoryDay(selectedAsOf ?? null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedAsOf]);

  async function runForDate(targetAsOf?: string) {
    manualActionRef.current = true;
    setRunning(true);
    setError(null);
    try {
      const cleanDate = (targetAsOf ?? dateInput).trim();
      const res = cleanDate
        ? await api.getSectorWindCards(keys, cleanDate)
        : await api.getSectorWindCards(keys);
      const resolvedAsOf = res.as_of || cleanDate;
      if (!cleanDate) {
        setLatestSnap({ asOf: resolvedAsOf, sectors: res.sectors });
        setHistoryAsOf(null);
        setHistorySnap(null);
      } else {
        setHistoryAsOf(resolvedAsOf);
        setHistorySnap({ asOf: resolvedAsOf, sectors: res.sectors });
        if (!latestSnap || (resolvedAsOf && resolvedAsOf >= latestSnap.asOf)) {
          setLatestSnap({ asOf: resolvedAsOf, sectors: res.sectors });
        }
      }
      if (Array.isArray(res.history)) setHistory(res.history);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setRunning(false);
    }
  }

  const activeSnap = historyAsOf ? historySnap : latestSnap;
  const activeAsOf = activeSnap?.asOf || historyAsOf || "";

  const sectors = useMemo(() => {
    const raw = activeSnap?.sectors ?? null;
    if (!raw) return null;
    if (keys === undefined) return raw;
    if (keys.length === 0) return [];
    const wanted = new Set(keys);
    return raw.filter((row) => wanted.has(row.sector));
  }, [activeSnap, keys]);

  function stateLabel(st: string | undefined): string {
    if (!st) return "—";
    return t(`sectorWind.state.${st}`, { defaultValue: st });
  }

  const displayedSectors = useMemo(() => {
    if (!sectors) return null;
    const filtered = sectors.filter((row) => {
      const st = row.wind?.state || "";
      const d5 = row.wind?.transitions?.prev_5d?.score_delta;
      if (filter === "tailwind") return ACTIONABLE.has(st);
      if (filter === "headwind") return st === "fade" || st === "divergence";
      if (filter === "improving") return d5 != null && d5 > 0.08;
      return true;
    });
    return [...filtered].sort((a, b) => {
      const sa = a.wind?.score;
      const sb = b.wind?.score;
      const ha = sa != null && Number.isFinite(sa);
      const hb = sb != null && Number.isFinite(sb);
      if (ha && hb) return Number(sb) - Number(sa);
      if (ha) return -1;
      if (hb) return 1;
      return 0;
    });
  }, [sectors, filter]);

  const summaryCounts = useMemo(() => {
    if (!sectors) return null;
    let main = 0;
    let launch = 0;
    let fade = 0;
    let improving = 0;
    for (const r of sectors) {
      const st = r.wind?.state;
      if (st === "main") main += 1;
      else if (st === "launch") launch += 1;
      else if (st === "fade" || st === "divergence") fade += 1;
      const d5 = r.wind?.transitions?.prev_5d?.score_delta;
      if (d5 != null && d5 > 0.08) improving += 1;
    }
    return { total: sectors.length, main, launch, fade, improving };
  }, [sectors]);

  return (
    <section className="rounded-lg border p-4 flex flex-col gap-3" data-testid="sector-wind-panel">
      <div className="flex flex-wrap items-start gap-3">
        <Wind className="h-5 w-5 text-primary mt-0.5" />
        <div className="flex-1 min-w-[220px]">
          <h2 className="text-lg font-semibold inline-flex flex-wrap items-center gap-2">
            <span>{t("sectorWind.title")}</span>
            <span
              className="text-[10px] rounded border border-dashed border-amber-500/70 px-1 py-0.5 font-medium text-amber-800 dark:text-amber-300"
              title={t("sectorWind.notTradableHint")}
            >
              {t("sectorWind.researchOnly")}
            </span>
            {activeAsOf && (
              <span className="text-xs font-mono rounded bg-primary/10 text-primary px-2 py-0.5">
                截面 {activeAsOf}
              </span>
            )}
          </h2>
          <p className="text-xs text-muted-foreground mt-1">{t("sectorWind.hint")}</p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <label className="inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs text-muted-foreground bg-background">
            <Calendar className="h-3.5 w-3.5" />
            <input
              type="date"
              aria-label="风向回溯日期"
              value={dateInput}
              onChange={(e) => setDateInput(e.target.value)}
              className="bg-transparent font-mono text-xs text-foreground focus:outline-none"
            />
          </label>
          <button
            type="button"
            onClick={() => runForDate()}
            disabled={running}
            className="inline-flex items-center gap-2 rounded-md border px-3 py-2 text-sm hover:bg-muted disabled:opacity-50"
          >
            {running && <Loader2 className="h-4 w-4 animate-spin" />}
            {running ? t("sectorWind.running") : t("sectorWind.run")}
          </button>
        </div>
      </div>

      {history.length > 0 && (
        <div className="flex flex-col gap-1.5 rounded-md bg-muted/30 p-2.5" data-testid="wind-history-bar">
          <div className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <History className="h-3.5 w-3.5" />
            <span>历史风向快照对比（点击任意历史截面可回看当日领涨风向、空间龙与近20日节奏演变）：</span>
          </div>
          <div className="flex flex-wrap gap-1.5">
            <button
              type="button"
              onClick={() => {
                void selectHistoryDay(null);
              }}
              disabled={running || historyLoading}
              className={cn(
                "rounded border px-2 py-0.5 text-xs",
                historyAsOf === null
                  ? "border-primary bg-primary/10 text-primary font-medium"
                  : "bg-background hover:bg-muted",
              )}
            >
              最新截面
            </button>
            {history.map((h) => (
              <button
                key={h.as_of}
                type="button"
                onClick={() => {
                  void selectHistoryDay(h.as_of);
                }}
                disabled={running || historyLoading}
                title={`主升 ${h.main_count} · 启动 ${h.launch_count} · 退潮 ${h.fade_count}${h.top_sector ? ` · 榜首 ${h.top_sector}` : ""}`}
                className={cn(
                  "rounded border px-2 py-0.5 text-xs font-mono inline-flex items-center gap-1",
                  historyAsOf === h.as_of
                    ? "border-primary bg-primary/10 text-primary font-medium"
                    : "bg-background hover:bg-muted",
                )}
              >
                <span>{h.as_of}</span>
                <span className="text-[10px] text-muted-foreground">
                  ({h.main_count + h.launch_count}强{h.top_sector ? `·${h.top_sector}` : ""})
                </span>
              </button>
            ))}
          </div>
        </div>
      )}

      {summaryCounts && sectors && sectors.length > 1 && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="flex flex-wrap gap-1.5">
            {(
              [
                ["all", `全部 (${summaryCounts.total})`],
                ["tailwind", `顺风主线·启动/主升 (${summaryCounts.main + summaryCounts.launch})`],
                ["improving", `近5日风向升温 (${summaryCounts.improving})`],
                ["headwind", `分歧/退潮 (${summaryCounts.fade})`],
              ] as [WindFilter, string][]
            ).map(([k, label]) => (
              <button
                key={k}
                type="button"
                onClick={() => setFilter(k)}
                className={cn(
                  "rounded-md border px-2 py-1 text-xs",
                  filter === k ? "border-primary bg-primary/10 text-primary font-medium" : "hover:bg-muted",
                )}
              >
                {label}
              </button>
            ))}
          </div>
          <div className="flex items-center gap-2 text-[11px] text-muted-foreground">
            <span>20日色带图例：</span>
            <span className="inline-flex items-center gap-1"><i className="inline-block h-2.5 w-2.5 rounded-[2px] bg-emerald-500/80" />主升</span>
            <span className="inline-flex items-center gap-1"><i className="inline-block h-2.5 w-2.5 rounded-[2px] bg-sky-500/75" />启动</span>
            <span className="inline-flex items-center gap-1"><i className="inline-block h-2.5 w-2.5 rounded-[2px] bg-amber-500/75" />分歧</span>
            <span className="inline-flex items-center gap-1"><i className="inline-block h-2.5 w-2.5 rounded-[2px] bg-rose-500/75" />退潮</span>
            <span className="inline-flex items-center gap-1"><i className="inline-block h-2.5 w-2.5 rounded-[2px] bg-muted-foreground/20" />休眠</span>
          </div>
        </div>
      )}

      {error && <p className="text-sm text-destructive">{error}</p>}

      {displayedSectors && displayedSectors.length === 0 && (
        <p className="text-sm text-muted-foreground">{t("sectorWind.empty")}</p>
      )}

      {displayedSectors?.map((row) => {
        const state = row.wind?.state;
        const val = row.wind?.validation;
        const leader = row.wind?.spatial_leader || row.wind?.leader_hierarchy?.spatial_leader;
        const coreArmy = row.wind?.leader_hierarchy?.core_army || [];
        const timeline = row.wind?.timeline || [];
        const p5 = row.wind?.transitions?.prev_5d;
        const p10 = row.wind?.transitions?.prev_10d;
        return (
          <div key={row.sector} className="rounded-md border p-3 flex flex-col gap-2">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2.5 text-sm">
                {row.sector_name ? (
                  <span className="inline-flex items-baseline gap-1.5">
                    <span className="font-semibold">{row.sector_name}</span>
                    <span className="font-mono text-xs text-muted-foreground">{row.sector}</span>
                  </span>
                ) : (
                  <span className="font-medium">{row.sector}</span>
                )}
                {state && (
                  <span
                    className={cn(
                      "rounded px-2 py-0.5 text-xs font-medium",
                      ACTIONABLE.has(state) ? "bg-primary/10 text-primary" : "bg-muted text-muted-foreground",
                    )}
                  >
                    {stateLabel(state)}
                  </span>
                )}
                {row.wind?.score != null && (
                  <span className="font-mono text-xs">
                    {t("sectorWind.score")} {fmt(row.wind.score, 2)}
                  </span>
                )}
                {p5 && (
                  <span
                    title={`5个交易日前 (${p5.date})：${stateLabel(p5.state)} · 分数 ${fmt(p5.score, 2)}`}
                    className={cn(
                      "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[11px] font-mono",
                      (p5.score_delta ?? 0) > 0.05
                        ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                        : (p5.score_delta ?? 0) < -0.05
                          ? "border-rose-500/30 bg-rose-500/10 text-rose-700 dark:text-rose-300"
                          : "text-muted-foreground",
                    )}
                  >
                    {(p5.score_delta ?? 0) >= 0 ? (
                      <TrendingUp className="h-3 w-3" />
                    ) : (
                      <TrendingDown className="h-3 w-3" />
                    )}
                    <span>
                      5日前{stateLabel(p5.state)}→{stateLabel(state)} ({fmtSigned(p5.score_delta, 2)})
                    </span>
                  </span>
                )}
                {p10 && p10.score_delta != null && (
                  <span
                    title={`10个交易日前 (${p10.date})：${stateLabel(p10.state)} · 分数 ${fmt(p10.score, 2)}`}
                    className="text-[11px] font-mono text-muted-foreground"
                  >
                    10日Δ{fmtSigned(p10.score_delta, 2)}
                  </span>
                )}
                {leader && (leader.symbol || leader.anchor_state) && (
                  <span
                    className={cn(
                      "rounded px-2 py-0.5 text-xs font-mono",
                      anchorBadge(leader.anchor_state).cls,
                    )}
                  >
                    {anchorBadge(leader.anchor_state).label}
                    {leader.symbol ? ` ${leader.symbol}` : ""}
                    {leader.max_streak ? ` (${leader.max_streak}板)` : ""}
                  </span>
                )}
                {coreArmy.length > 0 && (
                  <span className="rounded bg-muted px-2 py-0.5 text-xs font-mono text-foreground/80">
                    容量中军 {coreArmy.slice(0, 3).map((c) => c.symbol).join(" / ")}
                  </span>
                )}
                {val && (
                  <span className="font-mono text-xs text-muted-foreground">
                    {t("sectorWind.windIc")} {fmt(val.ic)} ·{" "}
                    {val.passed ? t("sectorWind.validated") : t("sectorWind.notValidated")}
                  </span>
                )}
                {(row.error || (row.status && row.status !== "ok" && !row.wind)) && (
                  <span className="text-xs text-destructive">{row.error || row.status}</span>
                )}
              </div>

              {timeline.length > 0 && (
                <div
                  className="inline-flex items-center gap-1"
                  data-testid={`wind-timeline-${row.sector}`}
                  title="近20个交易日风向演变轨迹（点击任意方格可跳转回看当日全板块风向）"
                >
                  <span className="text-[10px] text-muted-foreground mr-0.5 font-mono">
                    {timeline[0]?.date.slice(5)}
                  </span>
                  <div className="inline-flex items-center gap-[2px]">
                    {timeline.map((pt, idx) => {
                      const retStr =
                        pt.ret_1d != null
                          ? ` · 当日${pt.ret_1d >= 0 ? "+" : ""}${(pt.ret_1d * 100).toFixed(2)}%`
                          : "";
                      return (
                        <span
                          key={pt.date}
                          onClick={() => {
                            void selectHistoryDay(pt.date);
                          }}
                          title={`${pt.date} · ${stateLabel(pt.state)} · 分数 ${fmt(pt.score, 2)}${retStr}（点击跳转该日）`}
                          className={timelineBlockClass(pt.state, idx === timeline.length - 1)}
                        />
                      );
                    })}
                  </div>
                  <span className="text-[10px] text-muted-foreground ml-0.5 font-mono">
                    {timeline[timeline.length - 1]?.date.slice(5)}
                  </span>
                </div>
              )}
            </div>

            {row.cards.length === 0 ? (
              <p className="text-xs text-muted-foreground">{t("sectorWind.noCards")}</p>
            ) : (
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-left text-muted-foreground">
                    <th className="py-1 pr-2">{t("sectorWind.factor")}</th>
                    <th className="py-1 pr-2">{t("sectorWind.shrunkIc")}</th>
                    <th className="py-1 pr-2">{t("sectorWind.icOut")}</th>
                    <th className="py-1 pr-2">{t("sectorWind.tOut")}</th>
                    <th className="py-1">{t("sectorWind.retire")}</th>
                  </tr>
                </thead>
                <tbody>
                  {row.cards.map((c) => (
                    <tr key={c.factor} className="border-t">
                      <td className="py-1 pr-2 font-mono">
                        <span>{c.factor}</span>
                        <span
                          className="ml-1 whitespace-nowrap text-[10px] rounded border border-dashed border-amber-500/70 px-1 py-0.5 text-amber-800 dark:text-amber-300"
                          title={t("sectorWind.notTradableHint")}
                        >
                          {t("sectorWind.notTradable")}
                        </span>
                      </td>
                      <td className="py-1 pr-2 font-mono">{fmt(c.shrunk_ic, 4)}</td>
                      <td className="py-1 pr-2 font-mono">{fmt(c.ic_out, 4)}</td>
                      <td className="py-1 pr-2 font-mono">{fmt(c.t_out, 2)}</td>
                      <td className="py-1">
                        {t("sectorWind.retireRule", {
                          window: c.retire_when.rolling_ic_window,
                          states: c.retire_when.wind_states.join("/"),
                        })}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        );
      })}

      <p className="text-xs text-muted-foreground">{t("sectorWind.disclaimer")}</p>
    </section>
  );
}
