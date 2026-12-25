"use client";

/**
 * Equity Delivery (CNC) advanced-upgrade sections (Layer 7 frontend).
 *
 * Each section fetches its own endpoint with zod validation and renders
 * honest loading / empty / error states — an API failure shows a
 * PanelError with Retry, never fabricated zeros. Paper evidence is
 * always labelled paper; live CNC stays visibly locked until the
 * backend reports paper proof met.
 */

import React, { useCallback, useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  BookOpenCheck,
  CheckCircle2,
  FlaskConical,
  Gauge,
  Lock,
  Play,
  RefreshCw,
  ShieldCheck,
  Target,
  XCircle,
} from "lucide-react";
import { Button, PanelError, SkeletonRows, StatusPill, StatCard } from "@/components/common/ui";
import { EmptyState, NoticeBanner } from "@/components/common/TerminalUI";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { describeApiError, getStoredAccessToken } from "@/lib/api";
import {
  apiRequestParsed,
  DeliveryJournalResponseSchema,
  DeliveryPaperProofSchema,
  DeliveryPlansResponseSchema,
  DeliveryPortfolioRiskSchema,
  DeliveryUniverseSchema,
  DeliveryWalkForwardSchema,
} from "@/lib/schemas";
import { formatInr } from "@/lib/format";
import {
  barWidthPct,
  distanceCopy,
  expectancyHeadline,
  formatPct,
  formatR,
  formatRsRank,
  heatTone,
  isPlanMuted,
  ladderProgress,
  ladderStateCopy,
  ladderStateTone,
  paperProofHeadline,
  planStatusLabel,
  planStatusTone,
  planSummary,
  proofProgressPct,
  provenCopy,
  rTone,
  rsTone,
  sampleCaveat,
  sessionsWaitingCopy,
  sortPlans,
  tierLabel,
  tierTone,
  validUntilCopy,
  type DeliveryPlan,
  type JournalResponse,
  type PaperProof,
  type PlanStatusFilter,
  type PortfolioRisk,
  type UniverseResponse,
  type WalkForwardResult,
} from "@/lib/delivery-advance";
import type { DeliveryPosition, DeliverySettings, DeliverySignal } from "@/components/equity-delivery/types";

/* ------------------------------------------------------------- fetching */

interface FetchState<T> {
  data: T | null;
  error: string | null;
  loading: boolean;
}

function useAdvanceFetch<T>(path: string | null, schema: Parameters<typeof apiRequestParsed>[1]): FetchState<T> & { retry: () => void } {
  const [state, setState] = useState<FetchState<T>>({ data: null, error: null, loading: path !== null });
  const [nonce, setNonce] = useState(0);
  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => {
    if (path === null) {
      setState({ data: null, error: null, loading: false });
      return;
    }
    if (!getStoredAccessToken()) {
      setState({ data: null, error: "Sign in at /login to load this panel.", loading: false });
      return;
    }
    const controller = new AbortController();
    abortRef.current = controller;
    setState((s) => ({ ...s, loading: true, error: null }));
    apiRequestParsed<T>(path, schema, { signal: controller.signal })
      .then((data) => {
        if (!controller.signal.aborted) setState({ data, error: null, loading: false });
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setState({ data: null, error: describeApiError(err, "This panel could not be loaded.").message, loading: false });
      });
    return () => controller.abort();
    // schema identity is stable (module-level constants)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [path, nonce]);

  const retry = useCallback(() => setNonce((n) => n + 1), []);
  return { ...state, retry };
}

function SectionShell({
  title,
  icon,
  children,
  actions,
}: {
  title: string;
  icon: React.ReactNode;
  children: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <section className="terminal-card overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border px-4 py-3">
        <div className="flex items-center gap-2">
          {icon}
          <h2 className="text-sm font-semibold text-terminal-text">{title}</h2>
        </div>
        {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
      </div>
      <div className="p-4 space-y-4">{children}</div>
    </section>
  );
}

function MeterBar({
  label,
  valueText,
  widthPct,
  tone,
}: {
  label: string;
  valueText: string;
  widthPct: number;
  tone: "profit" | "loss" | "warn" | "info" | "neutral" | "paper";
}) {
  const fill =
    tone === "loss"
      ? "bg-loss-solid"
      : tone === "warn"
        ? "bg-warn-solid"
        : tone === "profit"
          ? "bg-profit-solid"
          : tone === "info"
            ? "bg-info-solid"
            : "bg-terminal-muted";
  return (
    <div>
      <div className="flex items-center justify-between gap-2 text-data">
        <span className="text-terminal-muted">{label}</span>
        <span className="font-mono font-semibold text-terminal-text tabular-nums">{valueText}</span>
      </div>
      <div
        className="mt-1 h-2 rounded-full bg-terminal-surface border border-terminal-border overflow-hidden"
        role="meter"
        aria-label={label}
        aria-valuenow={Math.round(widthPct)}
        aria-valuemin={0}
        aria-valuemax={100}
      >
        <div className={`h-full ${fill}`} style={{ width: `${widthPct}%` }} />
      </div>
    </div>
  );
}

/* ------------------------------------------------------- signal badges */

/** Tier / RS / regime / accumulation / actionable badges for a scanner row. */
export function SignalAdvanceBadges({ signal }: { signal: DeliverySignal }) {
  const hasAdvance =
    signal.universe_tier != null ||
    signal.rs_rank_pct != null ||
    signal.regime_state != null ||
    signal.accumulation_flag != null ||
    signal.actionable != null;
  if (!hasAdvance) return null;
  const vetoes = signal.veto_reasons ?? [];
  return (
    <div className="mt-1 space-y-1">
      <div className="flex flex-wrap items-center gap-1">
        {signal.universe_tier != null && (
          <StatusPill tone={tierTone(signal.universe_tier)}>{tierLabel(signal.universe_tier)}</StatusPill>
        )}
        {signal.rs_rank_pct != null && (
          <StatusPill tone={rsTone(signal.rs_rank_pct)}>{formatRsRank(signal.rs_rank_pct)}</StatusPill>
        )}
        {signal.regime_state && <StatusPill tone="neutral">{signal.regime_state}</StatusPill>}
        {signal.accumulation_flag && <StatusPill tone="info">Accumulation</StatusPill>}
        {signal.actionable === true && <StatusPill tone="profit">Actionable</StatusPill>}
        {signal.actionable === false && <StatusPill tone="warn">Watch only</StatusPill>}
        {signal.plan_id && <StatusPill tone="paper">Plan linked</StatusPill>}
      </div>
      {signal.actionable === false && vetoes.length > 0 && (
        <ul className="list-disc pl-4 text-meta text-warn space-y-0.5" aria-label={`Why ${signal.symbol} is not actionable`}>
          {vetoes.map((v, i) => (
            <li key={i}>{v}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** Open-R + ladder progress + MAE/MFE for a position row. */
export function PositionAdvanceCell({ position }: { position: DeliveryPosition }) {
  const ladder = ladderProgress(position.ladder ?? null);
  const hasAny =
    position.open_r != null || ladder !== null || position.mae_pct != null || position.mfe_pct != null;
  if (!hasAny) return null;
  return (
    <div className="mt-1 space-y-1">
      <div className="flex flex-wrap items-center gap-1">
        {position.open_r != null && (
          <StatusPill tone={rTone(position.open_r)}>Open {formatR(position.open_r)}</StatusPill>
        )}
        {position.mae_pct != null && (
          <span className="text-meta font-mono text-terminal-muted">MAE {formatPct(position.mae_pct)}</span>
        )}
        {position.mfe_pct != null && (
          <span className="text-meta font-mono text-terminal-muted">MFE {formatPct(position.mfe_pct)}</span>
        )}
      </div>
      {ladder && (
        <div>
          <div
            className="h-1.5 rounded-full bg-terminal-surface border border-terminal-border overflow-hidden"
            role="meter"
            aria-label={`Ladder progress for ${position.symbol}: ${ladder.label}`}
            aria-valuenow={ladder.pct}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <div className="h-full bg-info-solid" style={{ width: `${ladder.pct}%` }} />
          </div>
          <div className={`text-meta font-mono mt-0.5 ${ladder.timeStopUrgent ? "text-warn font-semibold" : "text-terminal-muted"}`}>
            {ladder.label}
            {position.ladder ? ` · Held ${position.ladder.sessions_held} session${position.ladder.sessions_held === 1 ? "" : "s"}` : ""}
          </div>
        </div>
      )}
    </div>
  );
}

/* ------------------------------------------------------------ universe */

export function UniverseStrip() {
  const { data, error, loading, retry } = useAdvanceFetch<UniverseResponse>(
    "/equity-delivery/universe",
    DeliveryUniverseSchema
  );
  if (loading) return <SkeletonRows rows={2} />;
  if (error || !data) {
    return <PanelError message={error ?? "Universe data unavailable."} onRetry={retry} />;
  }
  const vetoed = data.candidates.filter((c) => c.veto_reasons.length > 0);
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center gap-2 text-data">
        <StatusPill tone="profit">Core {data.tiers.CORE}</StatusPill>
        <StatusPill tone="info">Momentum {data.tiers.MOMENTUM}</StatusPill>
        <StatusPill tone="warn">Watch only {data.tiers.WATCH_ONLY}</StatusPill>
        <span className="text-terminal-muted">
          Surveillance source: <strong className="text-terminal-text">{data.surveillance_source_status}</strong>
        </span>
        <span className="text-terminal-muted">{data.candidates.length} candidates screened</span>
      </div>
      {vetoed.length > 0 && (
        <details className="rounded-md border border-terminal-border bg-terminal-surface/50 px-3 py-2">
          <summary className="cursor-pointer text-data font-semibold text-terminal-text">
            {vetoed.length} candidate{vetoed.length === 1 ? "" : "s"} vetoed — reasons
          </summary>
          <ul className="mt-2 space-y-1 text-data text-terminal-muted">
            {vetoed.slice(0, 12).map((c) => (
              <li key={c.symbol}>
                <span className="font-mono font-semibold text-terminal-text">{c.symbol}</span> ({c.sector},{" "}
                {tierLabel(c.tier)}): {c.veto_reasons.join("; ")}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

/* --------------------------------------------------------------- plans */

const PLAN_FILTERS: Array<{ id: PlanStatusFilter; label: string }> = [
  { id: "ALL", label: "All" },
  { id: "WAITING", label: "Waiting" },
  { id: "TRIGGERED", label: "Triggered" },
  { id: "ENTERED", label: "Entered" },
  { id: "EXPIRED", label: "Expired" },
  { id: "INVALIDATED", label: "Invalidated" },
];

function PlanCard({ plan }: { plan: DeliveryPlan }) {
  const muted = isPlanMuted(plan.status);
  return (
    <article
      aria-label={planSummary(plan)}
      className={`rounded-lg border p-3.5 space-y-2.5 ${
        muted
          ? "border-terminal-border bg-terminal-surface/40 opacity-70"
          : plan.actionable
            ? "border-info-border bg-terminal-panel"
            : "border-warn-border bg-terminal-panel"
      }`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="font-mono font-bold text-terminal-text">{plan.symbol}</span>
            <StatusPill tone={planStatusTone(plan.status)}>{planStatusLabel(plan.status)}</StatusPill>
            <StatusPill tone={tierTone(plan.universe_tier)}>{tierLabel(plan.universe_tier)}</StatusPill>
            <StatusPill tone={rsTone(plan.rs_rank_pct)}>{formatRsRank(plan.rs_rank_pct)}</StatusPill>
            {plan.regime_state && <StatusPill tone="neutral">{plan.regime_state}</StatusPill>}
            {plan.accumulation_flag && <StatusPill tone="info">Accumulation</StatusPill>}
            {plan.actionable ? (
              <StatusPill tone="profit">Actionable</StatusPill>
            ) : (
              <StatusPill tone="warn">Not actionable</StatusPill>
            )}
          </div>
          <div className="text-data text-terminal-muted mt-0.5">
            {plan.sector} · {plan.horizon} · {sessionsWaitingCopy(plan.sessions_waiting)} · {validUntilCopy(plan.valid_until)}
          </div>
        </div>
        <div className="text-right">
          <div className="font-mono font-semibold text-terminal-text tabular-nums">
            {plan.live_ltp !== null ? formatInr(plan.live_ltp) : "LTP n/a"}
          </div>
          <div className="text-meta font-mono text-terminal-muted">{distanceCopy(plan.distance_to_trigger_pct)}</div>
        </div>
      </div>

      <dl className="grid grid-cols-2 sm:grid-cols-4 gap-x-3 gap-y-1.5 text-data tabular-nums">
        <div>
          <dt className="text-terminal-muted">Trigger</dt>
          <dd className="font-mono font-semibold text-terminal-text">{formatInr(plan.trigger_price)}</dd>
        </div>
        <div>
          <dt className="text-terminal-muted">Entry zone</dt>
          <dd className="font-mono text-terminal-text">
            {formatInr(plan.entry_zone_low)} – {formatInr(plan.entry_zone_high)}
          </dd>
        </div>
        <div>
          <dt className="text-terminal-muted">No-chase cap</dt>
          <dd className="font-mono font-semibold text-warn">{formatInr(plan.no_chase_price)}</dd>
        </div>
        <div>
          <dt className="text-terminal-muted">Stop-loss</dt>
          <dd className="font-mono font-semibold text-loss">{formatInr(plan.stop_loss)}</dd>
        </div>
        <div>
          <dt className="text-terminal-muted">Target 1 / 2</dt>
          <dd className="font-mono text-terminal-text">
            {formatInr(plan.target_1)} / {formatInr(plan.target_2)}
          </dd>
        </div>
        <div>
          <dt className="text-terminal-muted">Qty · Risk</dt>
          <dd className="font-mono text-terminal-text">
            {plan.suggested_qty} · <span className="text-loss font-semibold">{formatInr(plan.risk_inr, 0)}</span>
          </dd>
        </div>
        <div>
          <dt className="text-terminal-muted">Reward : risk</dt>
          <dd className="font-mono text-terminal-text">
            T1 {plan.reward_risk_t1.toFixed(2)} · T2 {plan.reward_risk_t2.toFixed(2)}
          </dd>
        </div>
        <div>
          <dt className="text-terminal-muted">ATR(14)</dt>
          <dd className="font-mono text-terminal-text">{formatInr(plan.atr_14)}</dd>
        </div>
      </dl>

      {!plan.actionable && plan.veto_reasons.length > 0 && (
        <div className="rounded-md border border-warn-border bg-warn-bg px-2.5 py-1.5">
          <div className="flex items-center gap-1.5 text-data font-semibold text-warn">
            <AlertTriangle className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Why this plan is not actionable</span>
          </div>
          <ul className="list-disc pl-4 mt-1 text-data text-warn space-y-0.5">
            {plan.veto_reasons.map((v, i) => (
              <li key={i}>{v}</li>
            ))}
          </ul>
        </div>
      )}
    </article>
  );
}

export function PlansSection() {
  const [filter, setFilter] = useState<PlanStatusFilter>("ALL");
  const { data, error, loading, retry } = useAdvanceFetch<{ plans: DeliveryPlan[]; count: number }>(
    `/equity-delivery/plans?status=${filter}`,
    DeliveryPlansResponseSchema
  );
  const plans = data ? sortPlans(data.plans) : [];
  const waiting = plans.filter((p) => p.status === "WAITING" && p.actionable).length;

  return (
    <SectionShell
      title="Trade Plans — trigger-based, no chasing"
      icon={<Target className="w-4 h-4 text-info" aria-hidden="true" />}
      actions={
        <div className="flex flex-wrap items-center gap-1.5">
          <div className="flex rounded border border-terminal-border bg-terminal-bg p-0.5" role="group" aria-label="Filter plans by status">
            {PLAN_FILTERS.map((f) => (
              <Button key={f.id} variant="tab" size="sm" pressed={filter === f.id} onClick={() => setFilter(f.id)}>
                {f.label}
              </Button>
            ))}
          </div>
          <Button variant="outline" className="text-data" onClick={retry} disabled={loading}>
            <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} aria-hidden="true" />
            Refresh
          </Button>
        </div>
      }
    >
      <p className="text-data text-terminal-muted">
        Plans wait for their trigger — entry only inside the entry zone, never above the no-chase cap. Risk is sized
        before entry; a plan that is not actionable shows exactly why.
      </p>
      <UniverseStrip />
      {loading && !data ? (
        <SkeletonRows rows={4} />
      ) : error ? (
        <PanelError message={error} onRetry={retry} />
      ) : plans.length === 0 ? (
        <EmptyState
          icon={Target}
          title={filter === "ALL" ? "No trade plans yet" : `No ${filter.toLowerCase()} plans`}
          description="Run an AI scan from the Scanner tab — qualifying setups become trigger-based plans here. Nothing is fabricated when the scanner finds nothing."
        />
      ) : (
        <>
          <p className="text-data text-terminal-muted" role="status">
            {data?.count ?? plans.length} plan{(data?.count ?? plans.length) === 1 ? "" : "s"}
            {waiting > 0 ? ` · ${waiting} waiting & actionable` : ""}
          </p>
          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            {plans.map((plan) => (
              <PlanCard key={plan.id} plan={plan} />
            ))}
          </div>
        </>
      )}
    </SectionShell>
  );
}

/* ------------------------------------------------------- portfolio risk */

export function PortfolioRiskSection() {
  const { data, error, loading, retry } = useAdvanceFetch<PortfolioRisk>(
    "/equity-delivery/portfolio-risk",
    DeliveryPortfolioRiskSchema
  );
  if (loading && !data) {
    return (
      <SectionShell title="Portfolio Risk" icon={<Gauge className="w-4 h-4 text-info" aria-hidden="true" />}>
        <SkeletonRows rows={3} />
      </SectionShell>
    );
  }
  if (error || !data) {
    return (
      <SectionShell title="Portfolio Risk" icon={<Gauge className="w-4 h-4 text-info" aria-hidden="true" />}>
        <PanelError message={error ?? "Portfolio risk unavailable."} onRetry={retry} />
      </SectionShell>
    );
  }
  const heat = heatTone(data.heat_pct, data.heat_cap_pct);
  return (
    <SectionShell
      title="Portfolio Risk — heat, reserves & drawdown ladder"
      icon={<Gauge className="w-4 h-4 text-info" aria-hidden="true" />}
      actions={
        <Button variant="outline" className="text-data" onClick={retry} disabled={loading}>
          <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} aria-hidden="true" />
          Refresh
        </Button>
      }
    >
      <div
        role="status"
        className={`rounded-lg border px-3.5 py-2.5 text-xs font-semibold ${
          data.ladder_state === "PAUSED"
            ? "bg-loss-bg text-loss border-loss-border"
            : data.ladder_state === "HALF_SIZE"
              ? "bg-warn-bg text-warn border-warn-border"
              : "bg-profit-bg text-profit border-profit-border"
        }`}
      >
        {ladderStateCopy(data.ladder_state, data.size_multiplier)} Drawdown {formatPct(data.drawdown_pct, 1, false)}.
      </div>

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatCard
          label="Capital"
          value={formatInr(data.capital_inr, 0)}
          sub={data.capital_is_example ? "Example capital — set yours in settings" : "Configured capital"}
          tone={data.capital_is_example ? "warn" : "neutral"}
        />
        <StatCard
          label="Portfolio heat"
          value={`${data.heat_pct.toFixed(1)}%`}
          sub={`Cap ${data.heat_cap_pct.toFixed(1)}%`}
          tone={heat === "loss" ? "loss" : heat === "warn" ? "warn" : "profit"}
        />
        <StatCard
          label="Open positions"
          value={`${data.open_positions} / ${data.max_positions}`}
          sub={`Regime ${data.regime.state} · size ${data.regime.size_multiplier.toFixed(2)}×`}
        />
        <StatCard
          label="Drawdown"
          value={formatPct(data.drawdown_pct, 1, false)}
          sub={ladderStateCopy(data.ladder_state, data.size_multiplier).split("—")[0].trim()}
          tone={ladderStateTone(data.ladder_state) === "loss" ? "loss" : ladderStateTone(data.ladder_state) === "warn" ? "warn" : "profit"}
        />
      </div>

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        <MeterBar
          label="Heat vs cap"
          valueText={`${data.heat_pct.toFixed(1)}% / ${data.heat_cap_pct.toFixed(1)}%`}
          widthPct={barWidthPct(data.heat_pct, data.heat_cap_pct)}
          tone={heat}
        />
        <MeterBar
          label="Deployed"
          valueText={`${data.deployed_pct.toFixed(1)}%`}
          widthPct={barWidthPct(data.deployed_pct, 100)}
          tone="info"
        />
        <MeterBar
          label="Cash reserve"
          valueText={`${data.cash_reserve_pct.toFixed(1)}% (min ${data.cash_reserve_min_pct.toFixed(1)}%)`}
          widthPct={barWidthPct(data.cash_reserve_pct, 100)}
          tone={data.cash_reserve_pct < data.cash_reserve_min_pct ? "loss" : "profit"}
        />
      </div>

      {data.sector_risk.length > 0 && (
        <div className="space-y-2">
          <h3 className="text-xs font-semibold text-terminal-text">Sector risk vs cap</h3>
          <div className="grid grid-cols-1 md:grid-cols-2 gap-x-6 gap-y-2">
            {data.sector_risk.map((s) => (
              <MeterBar
                key={s.sector}
                label={s.sector}
                valueText={`${s.risk_pct.toFixed(1)}% / ${s.cap_pct.toFixed(1)}%`}
                widthPct={barWidthPct(s.risk_pct, s.cap_pct)}
                tone={heatTone(s.risk_pct, s.cap_pct)}
              />
            ))}
          </div>
        </div>
      )}

      {data.correlation_warnings.length > 0 && (
        <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2">
          <div className="flex items-center gap-1.5 text-data font-semibold text-warn">
            <AlertTriangle className="w-3.5 h-3.5" aria-hidden="true" />
            <span>Correlation warnings</span>
          </div>
          <ul className="list-disc pl-4 mt-1 text-data text-warn space-y-0.5">
            {data.correlation_warnings.map((w, i) => (
              <li key={i}>{w}</li>
            ))}
          </ul>
        </div>
      )}

      {data.regime.reasons.length > 0 && (
        <p className="text-data text-terminal-muted">
          Regime {data.regime.state}: {data.regime.reasons.join(" · ")}
        </p>
      )}
    </SectionShell>
  );
}

/* -------------------------------------------------------------- journal */

export function JournalSection() {
  const { data, error, loading, retry } = useAdvanceFetch<JournalResponse>(
    "/equity-delivery/journal",
    DeliveryJournalResponseSchema
  );
  if (loading && !data) {
    return (
      <SectionShell title="Trade Journal" icon={<BookOpenCheck className="w-4 h-4 text-info" aria-hidden="true" />}>
        <SkeletonRows rows={4} />
      </SectionShell>
    );
  }
  if (error || !data) {
    return (
      <SectionShell title="Trade Journal" icon={<BookOpenCheck className="w-4 h-4 text-info" aria-hidden="true" />}>
        <PanelError message={error ?? "Journal unavailable."} onRetry={retry} />
      </SectionShell>
    );
  }
  const s = data.summary;
  const caveat = sampleCaveat(s.total_trades);
  return (
    <SectionShell
      title="Trade Journal — expectancy in R first"
      icon={<BookOpenCheck className="w-4 h-4 text-info" aria-hidden="true" />}
      actions={
        <Button variant="outline" className="text-data" onClick={retry} disabled={loading}>
          <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} aria-hidden="true" />
          Refresh
        </Button>
      }
    >
      <p className="text-data text-terminal-muted">
        Paper journal — simulated fills, not live results. Expectancy in R is the headline; win rate alone proves
        nothing without payoff size.
      </p>
      {caveat && <NoticeBanner tone="warning" message={caveat} />}
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatCard
          label="Expectancy (primary)"
          value={formatR(s.expectancy_r)}
          sub={expectancyHeadline(s.expectancy_r, s.total_trades)}
          tone={s.expectancy_r > 0 ? "profit" : s.expectancy_r < 0 ? "loss" : "neutral"}
        />
        <StatCard label="Profit factor" value={s.profit_factor.toFixed(2)} sub={`Max drawdown ${formatPct(s.max_drawdown_pct, 1, false)}`} />
        <StatCard
          label="Avg win / avg loss (R)"
          value={`${formatR(s.avg_r_win)} / ${formatR(s.avg_r_loss)}`}
          sub="Payoff shape per trade"
        />
        <StatCard label="Win rate (secondary)" value={formatPct(s.win_rate_pct, 1, false)} sub="Context only — R decides" />
      </div>

      {s.by_setup.length > 0 && (
        <div className="overflow-x-auto">
          <Table caption="Journal expectancy by setup type">
            <TableHead>
              <Tr>
                <Th scope="col">Setup</Th>
                <Th scope="col">Trades</Th>
                <Th scope="col">Expectancy</Th>
              </Tr>
            </TableHead>
            <tbody>
              {s.by_setup.map((row) => (
                <Tr key={row.setup_type}>
                  <Td>{row.setup_type}</Td>
                  <Td>{row.trades}</Td>
                  <Td>
                    <span className={row.expectancy_r > 0 ? "text-profit font-semibold" : row.expectancy_r < 0 ? "text-loss font-semibold" : "text-terminal-text"}>
                      {formatR(row.expectancy_r)}
                    </span>
                  </Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}

      {data.trades.length === 0 ? (
        <EmptyState
          icon={BookOpenCheck}
          title="No journal trades yet"
          description="Closed paper trades land here with R multiple, MAE/MFE and plan-vs-actual slippage. An empty journal is honest — it means no evidence yet."
        />
      ) : (
        <div className="overflow-x-auto">
          <Table caption="Paper journal trades with R multiple, MAE, MFE and slippage" className="min-w-[900px]">
            <TableHead>
              <Tr>
                <Th scope="col">Symbol</Th>
                <Th scope="col">Setup</Th>
                <Th scope="col">Entry → Exit</Th>
                <Th scope="col">R</Th>
                <Th scope="col">Return</Th>
                <Th scope="col">P&amp;L</Th>
                <Th scope="col">MAE / MFE</Th>
                <Th scope="col">Slippage</Th>
                <Th scope="col">Exit reason</Th>
              </Tr>
            </TableHead>
            <tbody>
              {data.trades.map((t) => (
                <Tr key={t.id}>
                  <Td>
                    <span className="font-semibold text-terminal-text">{t.symbol}</span>
                    <span className="block text-meta text-terminal-muted">
                      {t.sector} · {t.qty} sh · {t.hold_sessions} sessions
                    </span>
                  </Td>
                  <Td>{t.setup_type}</Td>
                  <Td>
                    {formatInr(t.entry_price)} → {t.exit_price !== null ? formatInr(t.exit_price) : "open"}
                    <span className="block text-meta text-terminal-muted">
                      {t.entry_date} → {t.exit_date ?? "—"}
                    </span>
                  </Td>
                  <Td>
                    <StatusPill tone={rTone(t.r_multiple)}>{formatR(t.r_multiple)}</StatusPill>
                  </Td>
                  <Td>{formatPct(t.return_pct)}</Td>
                  <Td>
                    <span className={t.pnl_inr > 0 ? "text-profit font-semibold" : t.pnl_inr < 0 ? "text-loss font-semibold" : "text-terminal-text"}>
                      {formatInr(t.pnl_inr, 0, { signed: true })}
                    </span>
                  </Td>
                  <Td>
                    {formatPct(t.mae_pct)} / {formatPct(t.mfe_pct)}
                  </Td>
                  <Td>{formatPct(t.plan_vs_actual_slippage_pct)}</Td>
                  <Td>{t.exit_reason ?? "—"}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </div>
      )}
    </SectionShell>
  );
}

/* ----------------------------------------------------------- paper proof */

export function PaperProofSection() {
  const { data, error, loading, retry } = useAdvanceFetch<PaperProof>(
    "/equity-delivery/paper-proof",
    DeliveryPaperProofSchema
  );
  if (loading && !data) {
    return (
      <SectionShell title="Paper Proof" icon={<ShieldCheck className="w-4 h-4 text-info" aria-hidden="true" />}>
        <SkeletonRows rows={4} />
      </SectionShell>
    );
  }
  if (error || !data) {
    return (
      <SectionShell title="Paper Proof" icon={<ShieldCheck className="w-4 h-4 text-info" aria-hidden="true" />}>
        <PanelError message={error ?? "Paper-proof status unavailable."} onRetry={retry} />
      </SectionShell>
    );
  }
  return (
    <SectionShell
      title="Paper Proof — live CNC stays locked until evidence says otherwise"
      icon={<ShieldCheck className="w-4 h-4 text-info" aria-hidden="true" />}
      actions={
        <Button variant="outline" className="text-data" onClick={retry} disabled={loading}>
          <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin motion-reduce:animate-none" : ""}`} aria-hidden="true" />
          Refresh
        </Button>
      }
    >
      <div
        role="alert"
        className={`flex items-start gap-2 rounded-lg border px-3.5 py-2.5 text-xs font-semibold ${
          data.live_locked
            ? "bg-warn-bg text-warn border-warn-border"
            : "bg-profit-bg text-profit border-profit-border"
        }`}
      >
        {data.live_locked ? (
          <Lock className="w-4 h-4 shrink-0 mt-px" aria-hidden="true" />
        ) : (
          <CheckCircle2 className="w-4 h-4 shrink-0 mt-px" aria-hidden="true" />
        )}
        <div>
          <p>{paperProofHeadline(data)}</p>
          {data.live_locked && data.live_lock_reasons.length > 0 && (
            <ul className="list-disc pl-4 mt-1 font-normal space-y-0.5">
              {data.live_lock_reasons.map((r, i) => (
                <li key={i}>{r}</li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <MeterBar
        label="Criteria progress"
        valueText={`${data.criteria.filter((c) => c.met).length} / ${data.criteria.length} met`}
        widthPct={proofProgressPct(data)}
        tone={data.all_met ? "profit" : "info"}
      />

      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <StatCard label="Paper trades" value={String(data.paper_trades)} sub="Settled paper evidence" />
        <StatCard label="Weeks spanned" value={data.weeks_span.toFixed(1)} sub="Calendar coverage" />
        <StatCard
          label="Expectancy"
          value={formatR(data.expectancy_r)}
          sub="Paper only — not a live result"
          tone={data.expectancy_r > 0 ? "profit" : data.expectancy_r < 0 ? "loss" : "neutral"}
        />
        <StatCard label="Max drawdown" value={formatPct(data.max_drawdown_pct, 1, false)} sub="Paper equity curve" />
      </div>

      <ul className="space-y-2" aria-label="Paper-proof criteria">
        {data.criteria.map((c) => (
          <li
            key={c.key}
            className={`flex flex-wrap items-center justify-between gap-2 rounded-md border px-3 py-2 text-xs ${
              c.met ? "border-profit-border bg-profit-bg" : "border-terminal-border bg-terminal-surface/50"
            }`}
          >
            <span className="flex items-center gap-2 min-w-0">
              {c.met ? (
                <CheckCircle2 className="w-4 h-4 text-profit shrink-0" aria-hidden="true" />
              ) : (
                <XCircle className="w-4 h-4 text-terminal-muted shrink-0" aria-hidden="true" />
              )}
              <span className="font-medium text-terminal-text">{c.label}</span>
            </span>
            <span className="font-mono text-data text-terminal-muted tabular-nums">
              Current <strong className="text-terminal-text">{c.current}</strong> · Required{" "}
              <strong className="text-terminal-text">{c.required}</strong>
            </span>
          </li>
        ))}
      </ul>
      <p className="text-data text-terminal-muted">
        Meeting every criterion does not place live orders by itself — live CNC still needs your explicit enablement
        and password confirmation, and paper expectancy never guarantees live results.
      </p>
    </SectionShell>
  );
}

/* --------------------------------------------------------- walk-forward */

export function WalkForwardPanel({ horizon, capitalInr }: { horizon: string; capitalInr: number }) {
  const [result, setResult] = useState<WalkForwardResult | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [running, setRunning] = useState(false);
  const [lookback, setLookback] = useState(365);

  const run = useCallback(async () => {
    if (running) return;
    setRunning(true);
    setError(null);
    try {
      const data = await apiRequestParsed<WalkForwardResult>(
        "/equity-delivery/backtest-walkforward",
        DeliveryWalkForwardSchema,
        {
          method: "POST",
          body: JSON.stringify({ horizon, lookback_days: lookback, capital_inr: capitalInr }),
          timeoutMs: 180_000,
        }
      );
      setResult(data);
    } catch (err) {
      setResult(null);
      setError(describeApiError(err, "Walk-forward backtest failed.").message);
    } finally {
      setRunning(false);
    }
  }, [capitalInr, horizon, lookback, running]);

  const proven = result ? provenCopy(result) : null;
  return (
    <SectionShell
      title="Walk-Forward Backtest — out-of-sample evidence"
      icon={<FlaskConical className="w-4 h-4 text-info" aria-hidden="true" />}
      actions={
        <div className="flex flex-wrap items-center gap-2">
          <label className="flex items-center gap-1.5 text-data text-terminal-muted">
            Lookback
            <select
              aria-label="Walk-forward lookback days"
              value={lookback}
              onChange={(e) => setLookback(Number(e.target.value))}
              className="min-h-[40px] rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-data text-terminal-text"
            >
              {[180, 365, 730].map((d) => (
                <option key={d} value={d}>
                  {d} days
                </option>
              ))}
            </select>
          </label>
          <Button variant="primary" busy={running} busyLabel="Running…" onClick={() => void run()}>
            <Play className="w-3.5 h-3.5" aria-hidden="true" />
            Run walk-forward
          </Button>
        </div>
      }
    >
      <p className="text-data text-terminal-muted">
        Walk-forward tests the plan rules on data the rules never saw. A backtest is a hypothesis check, not a
        promise — read the caveats before the numbers.
      </p>
      {error && <PanelError message={error} onRetry={() => void run()} />}
      {!result && !error && (
        <EmptyState
          icon={FlaskConical}
          title="No walk-forward run yet"
          description="Run the walk-forward to see out-of-sample expectancy in R, factor/regime breakdowns and the caveats that apply."
        />
      )}
      {result && proven && (
        <div className="space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill tone={proven.tone}>{proven.label}</StatusPill>
            <span className="text-data text-terminal-muted">{expectancyHeadline(result.expectancy_r, result.total_trades)}</span>
          </div>
          <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
            <StatCard
              label="Expectancy (primary)"
              value={formatR(result.expectancy_r)}
              sub={`${result.total_trades} out-of-sample trades`}
              tone={result.expectancy_r > 0 ? "profit" : result.expectancy_r < 0 ? "loss" : "neutral"}
            />
            <StatCard label="Profit factor" value={result.profit_factor.toFixed(2)} sub={`Max drawdown ${formatPct(result.max_drawdown_pct, 1, false)}`} />
            <StatCard label="Win rate (secondary)" value={formatPct(result.win_rate_pct, 1, false)} sub="Context only" />
            <StatCard label="Trades" value={String(result.total_trades)} sub={sampleCaveat(result.total_trades) || "Sample size attached to every number"} />
          </div>

          {result.caveats.length > 0 && (
            <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2">
              <div className="flex items-center gap-1.5 text-data font-semibold text-warn">
                <AlertTriangle className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Caveats — always read these</span>
              </div>
              <ul className="list-disc pl-4 mt-1 text-data text-warn space-y-0.5">
                {result.caveats.map((c, i) => (
                  <li key={i}>{c}</li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
            {result.by_factor_bucket.length > 0 && (
              <div className="overflow-x-auto">
                <Table caption="Walk-forward expectancy by factor bucket">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Factor bucket</Th>
                      <Th scope="col">Trades</Th>
                      <Th scope="col">Expectancy</Th>
                    </Tr>
                  </TableHead>
                  <tbody>
                    {result.by_factor_bucket.map((row) => (
                      <Tr key={row.bucket}>
                        <Td>{row.bucket}</Td>
                        <Td>{row.trades}</Td>
                        <Td>
                          <StatusPill tone={rTone(row.expectancy_r)}>{formatR(row.expectancy_r)}</StatusPill>
                        </Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </div>
            )}
            {result.by_regime.length > 0 && (
              <div className="overflow-x-auto">
                <Table caption="Walk-forward expectancy by market regime">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Regime</Th>
                      <Th scope="col">Trades</Th>
                      <Th scope="col">Expectancy</Th>
                    </Tr>
                  </TableHead>
                  <tbody>
                    {result.by_regime.map((row) => (
                      <Tr key={row.regime}>
                        <Td>{row.regime}</Td>
                        <Td>{row.trades}</Td>
                        <Td>
                          <StatusPill tone={rTone(row.expectancy_r)}>{formatR(row.expectancy_r)}</StatusPill>
                        </Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </div>
            )}
          </div>

          {result.trades.length > 0 && (
            <details className="rounded-md border border-terminal-border bg-terminal-surface/50 px-3 py-2">
              <summary className="cursor-pointer text-data font-semibold text-terminal-text">
                {result.trades.length} walk-forward trades
              </summary>
              <div className="overflow-x-auto mt-2">
                <Table caption="Walk-forward trades" className="min-w-[640px]">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Symbol</Th>
                      <Th scope="col">Entry → Exit</Th>
                      <Th scope="col">R</Th>
                      <Th scope="col">Exit reason</Th>
                    </Tr>
                  </TableHead>
                  <tbody>
                    {result.trades.slice(0, 50).map((t, i) => (
                      <Tr key={`${t.symbol}-${t.entry_date}-${i}`}>
                        <Td>{t.symbol}</Td>
                        <Td>
                          {t.entry_date} → {t.exit_date}
                        </Td>
                        <Td>
                          <StatusPill tone={rTone(t.r_multiple)}>{formatR(t.r_multiple)}</StatusPill>
                        </Td>
                        <Td>{t.exit_reason}</Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              </div>
            </details>
          )}
        </div>
      )}
    </SectionShell>
  );
}

/* ---------------------------------------------------- advance settings */

interface AdvanceSettingsDraft {
  riskPerTradePct: string;
  paperProofMode: boolean;
  maxPositions: string;
  heatCapPct: string;
  maxSectorRiskPct: string;
  cashReservePct: string;
}

function draftFromSettings(settings: DeliverySettings): AdvanceSettingsDraft {
  return {
    riskPerTradePct: settings.risk_per_trade_pct !== undefined ? String(settings.risk_per_trade_pct) : "",
    paperProofMode: settings.paper_proof_mode ?? true,
    maxPositions: settings.max_positions !== undefined ? String(settings.max_positions) : "",
    heatCapPct: settings.heat_cap_pct !== undefined ? String(settings.heat_cap_pct) : "",
    maxSectorRiskPct: settings.max_sector_risk_pct !== undefined ? String(settings.max_sector_risk_pct) : "",
    cashReservePct: settings.cash_reserve_pct !== undefined ? String(settings.cash_reserve_pct) : "",
  };
}

export function AdvanceSettingsForm({
  settings,
  settingsLoaded,
  saving,
  onSave,
}: {
  settings: DeliverySettings;
  settingsLoaded: boolean;
  saving: boolean;
  onSave: (patch: Partial<DeliverySettings>) => Promise<void>;
}) {
  const [draft, setDraft] = useState<AdvanceSettingsDraft>(() => draftFromSettings(settings));
  const [touched, setTouched] = useState(false);

  useEffect(() => {
    if (!touched) setDraft(draftFromSettings(settings));
  }, [settings, touched]);

  const num = (v: string) => (v.trim() === "" ? null : Number(v));
  const risk = num(draft.riskPerTradePct);
  const maxPos = num(draft.maxPositions);
  const heat = num(draft.heatCapPct);
  const sectorRisk = num(draft.maxSectorRiskPct);
  const cash = num(draft.cashReservePct);
  const invalid =
    (risk !== null && (!Number.isFinite(risk) || risk <= 0 || risk > 10)) ||
    (maxPos !== null && (!Number.isInteger(maxPos) || maxPos < 1 || maxPos > 50)) ||
    (heat !== null && (!Number.isFinite(heat) || heat <= 0 || heat > 100)) ||
    (sectorRisk !== null && (!Number.isFinite(sectorRisk) || sectorRisk <= 0 || sectorRisk > 100)) ||
    (cash !== null && (!Number.isFinite(cash) || cash < 0 || cash > 100));

  const dirty =
    touched &&
    (draft.riskPerTradePct !== (settings.risk_per_trade_pct !== undefined ? String(settings.risk_per_trade_pct) : "") ||
      draft.paperProofMode !== (settings.paper_proof_mode ?? true) ||
      draft.maxPositions !== (settings.max_positions !== undefined ? String(settings.max_positions) : "") ||
      draft.heatCapPct !== (settings.heat_cap_pct !== undefined ? String(settings.heat_cap_pct) : "") ||
      draft.maxSectorRiskPct !== (settings.max_sector_risk_pct !== undefined ? String(settings.max_sector_risk_pct) : "") ||
      draft.cashReservePct !== (settings.cash_reserve_pct !== undefined ? String(settings.cash_reserve_pct) : ""));

  const field = (
    id: string,
    label: string,
    value: string,
    set: (v: string) => void,
    hint: string,
    step = "0.1"
  ) => (
    <div>
      <label htmlFor={id} className="text-data font-medium text-terminal-muted">
        {label}
      </label>
      <input
        id={id}
        type="number"
        step={step}
        value={value}
        disabled={!settingsLoaded || saving}
        onChange={(e) => {
          setTouched(true);
          set(e.target.value);
        }}
        className="mt-1 w-full min-h-[40px] rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs font-mono text-terminal-text"
      />
      <p className="mt-0.5 text-meta text-terminal-muted">{hint}</p>
    </div>
  );

  return (
    <SectionShell title="Risk & Paper-Proof Settings" icon={<ShieldCheck className="w-4 h-4 text-info" aria-hidden="true" />}>
      <p className="text-data text-terminal-muted">
        These caps size every plan before entry. Paper-proof mode keeps live CNC locked until the Paper Proof criteria
        are met — turning it off does not bypass the risk engine.
      </p>
      {!settingsLoaded && (
        <NoticeBanner tone="warning" message="Delivery settings have not loaded — advance settings stay disabled until they do." />
      )}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-3">
        {field("adv-risk-per-trade", "Risk per trade %", draft.riskPerTradePct, (v) => setDraft((d) => ({ ...d, riskPerTradePct: v })), "Planned loss at stop, as % of capital.")}
        {field("adv-max-positions", "Max positions", draft.maxPositions, (v) => setDraft((d) => ({ ...d, maxPositions: v })), "Hard cap on simultaneous CNC holdings.", "1")}
        {field("adv-heat-cap", "Heat cap %", draft.heatCapPct, (v) => setDraft((d) => ({ ...d, heatCapPct: v })), "Total open risk across all positions.")}
        {field("adv-sector-risk", "Max sector risk %", draft.maxSectorRiskPct, (v) => setDraft((d) => ({ ...d, maxSectorRiskPct: v })), "Open risk allowed in one sector.")}
        {field("adv-cash-reserve", "Cash reserve %", draft.cashReservePct, (v) => setDraft((d) => ({ ...d, cashReservePct: v })), "Minimum cash kept uninvested.")}
        <div>
          <span className="text-data font-medium text-terminal-muted">Paper-proof mode</span>
          <label className="mt-1 flex min-h-[40px] items-center gap-2 rounded-md border border-terminal-border bg-terminal-surface px-2.5 py-1.5 text-xs cursor-pointer">
            <input
              type="checkbox"
              checked={draft.paperProofMode}
              disabled={!settingsLoaded || saving}
              onChange={(e) => {
                setTouched(true);
                setDraft((d) => ({ ...d, paperProofMode: e.target.checked }));
              }}
              className="accent-info"
            />
            <span className="font-semibold text-terminal-text">Require paper proof before live</span>
          </label>
          <p className="mt-0.5 text-meta text-terminal-muted">Live CNC stays locked while proof is incomplete.</p>
        </div>
      </div>
      {invalid && (
        <p role="alert" className="text-data font-semibold text-loss">
          Check the highlighted ranges: risk 0–10%, positions 1–50, caps 0–100%.
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        <Button
          variant="primary"
          busy={saving}
          busyLabel="Saving…"
          disabled={!dirty || invalid || !settingsLoaded}
          onClick={() => {
            const patch: Partial<DeliverySettings> = { paper_proof_mode: draft.paperProofMode };
            if (risk !== null) patch.risk_per_trade_pct = risk;
            if (maxPos !== null) patch.max_positions = maxPos;
            if (heat !== null) patch.heat_cap_pct = heat;
            if (sectorRisk !== null) patch.max_sector_risk_pct = sectorRisk;
            if (cash !== null) patch.cash_reserve_pct = cash;
            void onSave(patch).then(() => setTouched(false));
          }}
        >
          Save risk settings
        </Button>
        {dirty && (
          <span className="text-data font-semibold text-warn" role="status">
            Unsaved changes — nothing is applied until you save.
          </span>
        )}
      </div>
    </SectionShell>
  );
}
