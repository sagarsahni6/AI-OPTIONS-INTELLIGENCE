"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { ArrowRight, LogIn } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
  TickValue,
} from "@/components/common/ui";
import { GateMeter, ProgressGateMeter, SignedInr, SignedR } from "@/components/shadow/ShadowUI";
import {
  fetchShadowStatuses,
  fetchShadowSummary,
  type ShadowSummary,
  type StrategyShadowStatus,
} from "@/components/shadow/shadowData";
import { TomorrowMarketCard } from "@/components/predictor/TomorrowMarketCard";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { DashboardOverviewSchema, RiskLimitsSchema, apiRequestParsed } from "@/lib/schemas";
import { formatBrokerName, formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import type { DataProvenance } from "@/types/trading";
import type { PortfolioHeatmapResponse } from "@/types/v2";

// `/system/health` and `/system/readiness` return minimal liveness when
// unauthenticated and detailed status fields when authenticated.
interface SystemHealth {
  status: string;
  app_name?: string;
  version?: string;
  environment?: string;
  trading_mode?: string;
  live_execution_enabled?: boolean;
  timestamp_utc?: string;
}

interface ReadinessStatus {
  ready: boolean;
  database?: string;
  redis?: string;
  broker_adapter?: string;
  trading_mode?: string;
  live_execution_enabled?: boolean;
  timestamp_utc?: string;
}

interface IndexQuoteItem {
  underlying_name: string;
  trading_symbol: string;
  ltp: string;
  change: string;
  change_pct: string;
  quote_ts_utc?: string;
  provenance: DataProvenance;
}

interface RiskLimitsSummary {
  capital_inr: string;
  profile_tier?: string;
  risk_per_trade_pct: string;
  max_risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
  weekly_loss_limit_pct: string;
  max_simultaneous_positions: number;
  consecutive_loss_pause_count: number;
  allow_naked_short: boolean;
  allow_averaging_losers: boolean;
  scalping_risk_pct?: string;
  intraday_risk_pct?: string;
  swing_risk_pct?: string;
}

interface DashboardOverview {
  provenance: DataProvenance;
  trading_mode: string;
  live_execution_enabled: boolean;
  total_capital_inr: string;
  available_funds_inr: string;
  today_realized_pnl_inr: string;
  unrealized_pnl_inr: string;
  weekly_pnl_inr: string;
  max_drawdown_pct: string;
  daily_loss_remaining_inr: string;
  open_positions_count: number;
  pending_approvals_count: number;
  kill_switch_active: boolean;
  market_regime: string;
  broker_status: string;
  ai_service_status: string;
  data_freshness?: string;
  latest_quote_ts_ist?: string | null;
  timestamp_ist: string;
}

/** Per-panel fetch state: last good data is kept (dimmed) when a refresh fails. */
interface PanelState<T> {
  data: T | null;
  error: string | null;
  updatedAt: number | null;
  loading: boolean;
}

function initialPanel<T>(): PanelState<T> {
  return { data: null, error: null, updatedAt: null, loading: true };
}

function usePanel<T>(fetcher: () => Promise<T>, enabled: boolean) {
  const [panel, setPanel] = useState<PanelState<T>>(initialPanel);
  const fetcherRef = useRef(fetcher);
  fetcherRef.current = fetcher;
  const seqRef = useRef(0);
  const refresh = useCallback(async () => {
    if (!enabled) {
      setPanel((p) => ({ ...p, loading: false }));
      return;
    }
    const seq = ++seqRef.current;
    try {
      const data = await fetcherRef.current();
      if (seqRef.current !== seq) return; // a newer refresh superseded this one
      setPanel({ data, error: null, updatedAt: Date.now(), loading: false });
    } catch (e) {
      if (seqRef.current !== seq) return;
      setPanel((p) => ({
        ...p,
        error: e instanceof Error ? e.message : "Request failed",
        loading: false,
      }));
    }
  }, [enabled]);
  return { panel, refresh, setPanel };
}

function finiteNumber(value: string | number | null | undefined): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Guardrail proximity meter: amber at 60%, rose at 85% (M13). */
function ProximityMeter({
  label,
  usedPct,
  detail,
}: {
  label: string;
  usedPct: number | null;
  detail: string;
}) {
  const pct = usedPct === null ? null : Math.min(100, Math.max(0, usedPct));
  const barClass =
    pct === null
      ? "bg-terminal-border-strong"
      : pct >= 85
        ? "bg-loss-solid"
        : pct >= 60
          ? "bg-warn-solid"
          : "bg-profit-solid";
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="text-terminal-muted font-medium">{label}</span>
        <span className="font-mono tabular-nums text-terminal-text">
          {pct === null ? "Unavailable" : `${formatNumber(pct, 1)}% used`}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct === null ? undefined : Math.round(pct)}
        aria-valuetext={pct === null ? "Unavailable" : `${formatNumber(pct, 1)}% used. ${detail}`}
        className="h-2.5 w-full rounded-full bg-terminal-surface overflow-hidden"
      >
        <div
          className={`h-full rounded-full ${barClass}`}
          style={{ width: `${pct === null ? 0 : Math.max(2, pct)}%` }}
        />
      </div>
      <div className="text-data text-terminal-muted">
        {detail}
        {pct !== null && pct >= 85
          ? " — near limit: new risk may be blocked."
          : pct !== null && pct >= 60
            ? " — approaching limit."
            : ""}
      </div>
    </div>
  );
}

export default function DashboardPage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const authed = authenticated === true;

  const health = usePanel<SystemHealth>(() => apiRequest<SystemHealth>("/system/health"), true);
  const readiness = usePanel<ReadinessStatus>(
    () => apiRequest<ReadinessStatus>("/system/readiness"),
    true
  );
  const overviewPanel = usePanel<DashboardOverview>(
    () => apiRequestParsed<DashboardOverview>("/dashboard/overview", DashboardOverviewSchema),
    authed
  );
  const limitsPanel = usePanel<RiskLimitsSummary>(
    () => apiRequestParsed<RiskLimitsSummary>("/risk/limits", RiskLimitsSchema),
    authed
  );
  const heatmapPanel = usePanel<PortfolioHeatmapResponse>(
    () => apiRequest<PortfolioHeatmapResponse>("/portfolio/heatmap"),
    authed
  );
  const indicesPanel = usePanel<IndexQuoteItem[]>(
    async () => {
      const res = await apiRequest<{ indices?: IndexQuoteItem[] }>("/dashboard/market-status");
      return Array.isArray(res.indices) ? res.indices : [];
    },
    authed
  );
  const shadowPanel = usePanel<ShadowSummary>(fetchShadowSummary, authed);
  const shadowLadderPanel = usePanel<StrategyShadowStatus[]>(fetchShadowStatuses, authed);

  // Polling diet (D3): fast panels carry trading state; slow panels are
  // reference/validation data that changes on minute timescales.
  // Steady-state dashboard requests: overview 15s + indices 30s (WS
  // INDEX_QUOTE is primary; REST is the fallback) + 6 slow panels at
  // 60s = 12 requests/min = 2.0 per 10s. The AppShell kill-switch poll
  // (10s, safety) is global chrome, not dashboard load.
  const refreshFast = useCallback(async () => {
    await overviewPanel.refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed]);
  const refreshIndices = useCallback(async () => {
    await indicesPanel.refresh();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed]);
  const refreshSlow = useCallback(async () => {
    await Promise.allSettled([
      health.refresh(),
      readiness.refresh(),
      limitsPanel.refresh(),
      heatmapPanel.refresh(),
      shadowPanel.refresh(),
      shadowLadderPanel.refresh(),
    ]);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [authed]);
  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  usePolling(refreshFast, 15000, { enabled: authenticated !== null, runImmediately: true });
  usePolling(refreshIndices, 30000, { enabled: authenticated !== null, runImmediately: true });
  usePolling(refreshSlow, 60000, { enabled: authenticated !== null, runImmediately: true });

  const overview = overviewPanel.panel.data;
  const limits = limitsPanel.panel.data;
  const heatmap = heatmapPanel.panel.data;
  const indices = indicesPanel.panel.data ?? [];

  // Symbols whose latest tick was stale: one fresh NIFTY tick must not
  // mark the whole board FRESH while BANKNIFTY is stale (L10).
  const staleIndexSymbolsRef = useRef<Set<string>>(new Set());

  const handleDashboardStream = useCallback(
    (msg: LiveStreamMessage) => {
      if (msg.channel === "market:quotes" && msg.event_type === "INDEX_QUOTE") {
        const p = msg.payload;
        if (typeof p.underlying_name !== "string") return;
        indicesPanel.setPanel((prev) => ({
          ...prev,
          updatedAt: Date.now(),
          data: (prev.data ?? []).map((item) =>
            item.underlying_name === p.underlying_name
              ? {
                  ...item,
                  ltp: String(p.ltp ?? item.ltp),
                  change: String(p.change ?? item.change),
                  change_pct: String(p.change_pct ?? item.change_pct),
                  quote_ts_utc: p.quote_ts_utc ? String(p.quote_ts_utc) : item.quote_ts_utc,
                  provenance: (p.provenance as DataProvenance) || item.provenance,
                }
              : item
          ),
        }));
        if (p.quote_ts_utc) {
          const tsIst = new Intl.DateTimeFormat("sv-SE", {
            timeZone: "Asia/Kolkata",
            year: "numeric",
            month: "2-digit",
            day: "2-digit",
            hour: "2-digit",
            minute: "2-digit",
            second: "2-digit",
            hour12: false,
          })
            .format(new Date(String(p.quote_ts_utc)))
            .replace(" ", "T");
          const symbol = String(p.underlying_name);
          if (p.is_fresh === false) {
            staleIndexSymbolsRef.current.add(symbol);
          } else {
            staleIndexSymbolsRef.current.delete(symbol);
          }
          const boardFresh = staleIndexSymbolsRef.current.size === 0;
          overviewPanel.setPanel((prev) =>
            prev.data
              ? {
                  ...prev,
                  data: {
                    ...prev.data,
                    data_freshness: boardFresh ? "FRESH" : "STALE",
                    latest_quote_ts_ist: `${tsIst}+05:30`,
                  },
                }
              : prev
          );
        }
        return;
      }
      if (isUserPositionsChannel(msg.channel) && getStoredAccessToken()) {
        void overviewPanel.refresh();
        void heatmapPanel.refresh();
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    []
  );

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(
    () => (posChannel ? [posChannel, "market:quotes"] : ["market:quotes"]),
    [posChannel]
  );
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: handleDashboardStream,
  });

  // ---- Derived values: never fabricate money/health defaults (C13) ----
  const baseCap = finiteNumber(overview?.total_capital_inr ?? limits?.capital_inr);
  const weeklyPct = finiteNumber(limits?.weekly_loss_limit_pct);
  const dailyPct = finiteNumber(limits?.daily_loss_limit_pct);
  const defaultRiskPct = finiteNumber(limits?.risk_per_trade_pct);
  const defaultRiskInr =
    baseCap !== null && defaultRiskPct !== null ? (baseCap * defaultRiskPct) / 100 : null;
  const maxRiskPct = finiteNumber(limits?.max_risk_per_trade_pct);
  const maxRiskInr =
    baseCap !== null && maxRiskPct !== null ? (baseCap * maxRiskPct) / 100 : null;
  const weeklyCapInr = baseCap !== null && weeklyPct !== null ? (baseCap * weeklyPct) / 100 : null;
  const dailyCapInr = baseCap !== null && dailyPct !== null ? (baseCap * dailyPct) / 100 : null;
  const dailyRemaining = finiteNumber(overview?.daily_loss_remaining_inr);
  const dailyUsedPct =
    dailyCapInr !== null && dailyCapInr > 0 && dailyRemaining !== null
      ? ((dailyCapInr - dailyRemaining) / dailyCapInr) * 100
      : null;
  const positionsUsedPct =
    overview && limits && limits.max_simultaneous_positions > 0
      ? (overview.open_positions_count / limits.max_simultaneous_positions) * 100
      : null;
  const marginUsedPct = finiteNumber(heatmap?.exposure_utilization_pct);
  const brokerLabel = (() => {
    const status = overview?.broker_status;
    const adapter = readiness.panel.data?.broker_adapter;
    if (status === "CONNECTED_MOCK") return "MOCK";
    if (adapter) return adapter;
    return status;
  })();

  const shadow = shadowPanel.panel.data;
  const shadowLadder = shadowLadderPanel.panel.data ?? [];
  const shadowEligibleCount = shadowLadder.filter((item) => item.eligible === true).length;
  const closestStrategy = shadowLadder
    .filter((item) => item.eligible !== true)
    .map((item) => {
      const dayPct =
        item.shadowDays !== null && item.requiredShadowDays
          ? item.shadowDays / item.requiredShadowDays
          : 0;
      const tradePct =
        item.shadowTrades !== null && item.requiredShadowTrades
          ? item.shadowTrades / item.requiredShadowTrades
          : 0;
      return { item, progress: (dayPct + tradePct) / 2 };
    })
    .sort((a, b) => b.progress - a.progress)[0]?.item;

  const overviewAsOf = overviewPanel.panel.updatedAt;
  const overviewSource = overview
    ? `Source: account overview · as of ${formatIstTime(overviewAsOf)}`
    : "Source: unavailable";

  interface DashCard {
    label: string;
    value: string;
    sublabel: string;
    source: string;
    tone: "profit" | "loss" | "warn" | "neutral";
    unavailable: boolean;
  }

  const pnlCardTone = (v: string | undefined): DashCard["tone"] => {
    const n = finiteNumber(v);
    if (n === null) return "warn";
    return n > 0 ? "profit" : n < 0 ? "loss" : "neutral";
  };

  const cards: DashCard[] = [
    {
      label: "Total Capital",
      value: baseCap !== null ? formatInr(baseCap) : "—",
      sublabel:
        baseCap === null
          ? "Unavailable — waiting for account data"
          : limits?.risk_per_trade_pct
            ? `${limits.profile_tier === "SMALL_ACCOUNT" ? "Small-account tier · " : limits.profile_tier === "STANDARD" ? "Standard tier · " : ""}Style Risk: S ${limits.scalping_risk_pct ?? limits.risk_per_trade_pct}% · I ${limits.intraday_risk_pct ?? limits.risk_per_trade_pct}% · SW ${limits.swing_risk_pct ?? limits.risk_per_trade_pct}%`
            : "Configured base capital",
      source: overview
        ? overviewSource
        : limits
          ? `Source: risk limits config · as of ${formatIstTime(limitsPanel.panel.updatedAt)}`
          : "Source: unavailable",
      tone: baseCap === null ? "warn" : "neutral",
      unavailable: baseCap === null,
    },
    {
      label: "Available Funds",
      value: overview ? formatInr(overview.available_funds_inr) : "—",
      sublabel: !overview
        ? "Unavailable — waiting for account data"
        : heatmap
          ? `Margin used: ${formatNumber(heatmap.exposure_utilization_pct, 1)}% (${formatInr(heatmap.reserved_margin_inr)})`
          : "Unencumbered margin (margin detail unavailable)",
      source: overviewSource,
      tone: overview ? "neutral" : "warn",
      unavailable: !overview,
    },
    {
      label: "Today's Realized P&L",
      value: overview ? formatInr(overview.today_realized_pnl_inr, 2, { signed: true }) : "—",
      sublabel: overview ? "Closed trades today" : "Unavailable — waiting for account data",
      source: overviewSource,
      tone: pnlCardTone(overview?.today_realized_pnl_inr),
      unavailable: !overview,
    },
    {
      label: "Unrealized P&L",
      value: overview ? formatInr(overview.unrealized_pnl_inr, 2, { signed: true }) : "—",
      sublabel: !overview
        ? "Unavailable — waiting for account data"
        : heatmap
          ? `Net Δ ${heatmap.net_greeks.delta} · θ/day ${formatInr(heatmap.net_greeks.theta_per_day, 2, { signed: true })}`
          : "Mark-to-market open legs (Greeks unavailable)",
      source: overviewSource,
      tone: pnlCardTone(overview?.unrealized_pnl_inr),
      unavailable: !overview,
    },
    {
      label: "Weekly P&L / Max DD",
      value: overview
        ? `${formatInr(overview.weekly_pnl_inr, 2, { signed: true })} / ${formatNumber(overview.max_drawdown_pct, 2)}%`
        : "—",
      sublabel:
        weeklyPct !== null && weeklyCapInr !== null
          ? `Weekly limit: ${formatNumber(weeklyPct, 2)}% (${formatInr(weeklyCapInr, 0)})`
          : "Weekly limit unavailable",
      source: overviewSource,
      tone: pnlCardTone(overview?.weekly_pnl_inr),
      unavailable: !overview,
    },
    {
      label: "Daily Loss Remaining",
      value: overview ? formatInr(overview.daily_loss_remaining_inr) : "—",
      sublabel:
        dailyPct !== null
          ? `${formatNumber(dailyPct, 2)}% daily cap${dailyCapInr !== null ? ` (${formatInr(dailyCapInr, 0)})` : ""}`
          : "Daily cap unavailable",
      source: overviewSource,
      tone:
        dailyUsedPct !== null && dailyUsedPct >= 85
          ? "loss"
          : dailyUsedPct !== null && dailyUsedPct >= 60
            ? "warn"
            : overview
              ? "profit"
              : "warn",
      unavailable: !overview,
    },
    {
      label: "Open Positions / Approvals",
      value: overview ? `${overview.open_positions_count} / ${overview.pending_approvals_count}` : "—",
      sublabel:
        limits?.max_simultaneous_positions !== undefined
          ? `Max simultaneous baskets: ${limits.max_simultaneous_positions}`
          : "Unavailable — waiting for account data",
      source: overviewSource,
      tone: overview ? "neutral" : "warn",
      unavailable: !overview,
    },
    {
      label: "Market Regime",
      value: overview?.market_regime ? overview.market_regime.replaceAll("_", " ") : "—",
      sublabel: brokerLabel
        ? `Broker: ${formatBrokerName(brokerLabel)}`
        : "Broker: Unavailable",
      // C14: regime provenance comes from the overview payload itself, never
      // from trading mode; absent payload = UNKNOWN (amber).
      source: overview
        ? `Source: overview regime engine (${overview.provenance}) · as of ${formatIstTime(overviewAsOf)}`
        : "Provenance: UNKNOWN",
      tone: overview?.market_regime ? "neutral" : "warn",
      unavailable: !overview?.market_regime,
    },
  ];

  const quickLinks: Array<{ href: string; label: string; count?: string }> = [
    { href: "/market", label: "Live Market" },
    { href: "/option-chain", label: "Option Chain" },
    { href: "/ai-scanner", label: "AI Scanner" },
    { href: "/shadow-evidence", label: "Shadow Evidence" },
    {
      href: "/approvals",
      label: "Approvals",
      count: overview ? `${overview.pending_approvals_count} pending` : undefined,
    },
    { href: "/paper-trading", label: "Paper Trading" },
    {
      href: "/portfolio",
      label: "Portfolio Heat",
      count: overview ? `${overview.open_positions_count} open` : undefined,
    },
    {
      href: "/risk",
      label: "Risk Center",
      count: overview
        ? overview.kill_switch_active
          ? "kill switch ON"
          : "guardrails on"
        : undefined,
    },
  ];

  const healthData = health.panel.data;
  const readinessData = readiness.panel.data;
  const overviewStale = overviewPanel.panel.error !== null && overview !== null;
  const cardsLoading = overviewPanel.panel.loading && !overview && authed;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Overview Terminal"
          subtitle="Capital safety, portfolio exposure, market regime, and execution readiness"
          actions={
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              {brokerLabel ? (
                <span className="px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-panel text-terminal-secondary shadow-panel">
                  BROKER: {formatBrokerName(brokerLabel)}
                </span>
              ) : (
                <StatusPill tone="warn">BROKER: UNKNOWN</StatusPill>
              )}
              {readinessData?.database ? (
                <span className="px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-panel text-terminal-secondary shadow-panel">
                  DB: {readinessData.database.toUpperCase()}
                </span>
              ) : (
                <StatusPill tone="warn">DB: UNKNOWN</StatusPill>
              )}
              {healthData?.trading_mode ? (
                <StatusPill tone={healthData.live_execution_enabled ? "live" : "paper"}>
                  MODE: {healthData.trading_mode}
                  {healthData.live_execution_enabled ? " · LIVE EXEC ON" : ""}
                </StatusPill>
              ) : (
                <StatusPill tone="warn">MODE: UNKNOWN</StatusPill>
              )}
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              You are signed out, so account balances, positions and AI service status are{" "}
              <strong>Unavailable</strong> — no default figures are shown. Sign in to load your
              account data.
            </p>
            <Link
              href="/login?next=/dashboard"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view dashboard
            </Link>
          </div>
        )}

        {/* Indices panel */}
        <section aria-label="Index quotes" className="space-y-2">
          <SectionHeader
            title="Indices"
            actions={
              <span className="flex items-center gap-2">
                <StatusPill tone={wsConnected ? "profit" : "neutral"}>
                  {wsConnected ? "WS connected" : "REST polling"}
                </StatusPill>
                <StaleChip updatedAt={indicesPanel.panel.updatedAt} />
              </span>
            }
          />
          {indicesPanel.panel.loading && indices.length === 0 && authed ? (
            <SkeletonRows rows={3} />
          ) : indicesPanel.panel.error && indices.length === 0 ? (
            <PanelError
              message={`Index quotes unavailable: ${indicesPanel.panel.error}`}
              onRetry={() => void indicesPanel.refresh()}
            />
          ) : indices.length === 0 ? (
            <EmptyState
              title="No index quotes yet"
              description={
                authed
                  ? "The market-status feed returned no indices. Retry, or open Live Market."
                  : "Sign in to load index quotes."
              }
              action={
                authed ? (
                  <Button variant="outline" onClick={() => void indicesPanel.refresh()}>
                    Retry
                  </Button>
                ) : undefined
              }
            />
          ) : (
            <>
              {indicesPanel.panel.error && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>
                    Refresh failed — showing last data from{" "}
                    {formatIstTime(indicesPanel.panel.updatedAt)}.
                  </span>
                  <Button variant="outline" onClick={() => void indicesPanel.refresh()}>
                    Retry
                  </Button>
                </div>
              )}
              <div
                className={`grid grid-cols-1 sm:grid-cols-3 gap-3 ${indicesPanel.panel.error ? "opacity-60" : ""}`}
              >
                {indices.map((idx) => {
                  const isPos = Number(idx.change) >= 0;
                  const tickMs = idx.quote_ts_utc ? Date.parse(idx.quote_ts_utc) : null;
                  return (
                    <Link
                      key={idx.underlying_name}
                      href="/market"
                      className="terminal-card p-3 hover:border-info-border transition-colors min-h-[40px]"
                    >
                      <div className="flex items-center justify-between gap-2">
                        <span className="text-xs font-mono font-semibold text-terminal-text">
                          {idx.underlying_name}
                        </span>
                        <span className="flex items-center gap-1.5">
                          <ProvenanceBadge label={idx.provenance} />
                          <StaleChip updatedAt={tickMs} />
                        </span>
                      </div>
                      <div className="mt-1 flex flex-wrap items-baseline justify-between gap-2 font-mono tabular-nums">
                        <TickValue value={Number(idx.ltp)} className="text-base font-semibold text-terminal-text break-words">
                          {formatNumber(idx.ltp, 2)}
                        </TickValue>
                        <span
                          className={`text-xs font-semibold ${isPos ? "text-profit" : "text-loss"}`}
                        >
                          {isPos ? "▲ +" : "▼ "}
                          {formatNumber(idx.change, 2)} ({formatNumber(idx.change_pct, 2)}%)
                        </span>
                      </div>
                      <div className="mt-1 text-data text-terminal-muted">
                        Source: {idx.provenance} quote
                        {tickMs ? ` · as of ${formatIstTime(tickMs)}` : " · timestamp unavailable"}
                      </div>
                    </Link>
                  );
                })}
              </div>
            </>
          )}
        </section>

        {/* Tomorrow Market Predictor (2026-12-24): card on the existing
            dashboard, full detail in Regime Lab — no new page. */}
        <TomorrowMarketCard authenticated={authenticated} />

        {/* Account cards */}
        <section aria-label="Account summary" className="space-y-2">
          <SectionHeader
            title="Account"
            actions={<StaleChip updatedAt={overviewAsOf} />}
          />
          {cardsLoading ? (
            <SkeletonRows rows={4} />
          ) : overviewPanel.panel.error && !overview && authed ? (
            <PanelError
              message={`Account overview unavailable: ${overviewPanel.panel.error}`}
              onRetry={() => void overviewPanel.refresh()}
            />
          ) : (
            <>
              {overviewStale && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>
                    Last updated {formatIstTime(overviewAsOf)} — refresh failed (
                    {overviewPanel.panel.error}). Values below may be stale; do not trade on them
                    without verifying.
                  </span>
                  <Button variant="outline" onClick={() => void overviewPanel.refresh()}>
                    Retry
                  </Button>
                </div>
              )}
              <div
                className={`grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3 ${overviewStale ? "opacity-60" : ""}`}
              >
                {cards.map((card) => (
                  <StatCard
                    key={card.label}
                    label={card.label}
                    value={card.value}
                    tone={card.unavailable ? "warn" : card.tone}
                    sub={
                      <span className="block space-y-1">
                        <span className="block break-words">{card.sublabel}</span>
                        <span className="block break-words">{card.source}</span>
                        {card.unavailable && <StatusPill tone="warn">Unavailable</StatusPill>}
                      </span>
                    }
                  />
                ))}
              </div>
            </>
          )}
        </section>

        {/* Shadow validation progress (Phase C2): honest Unavailable on failure */}
        <section aria-label="Shadow validation progress" className="space-y-2">
          <SectionHeader
            title="Shadow validation"
            actions={
              <span className="flex flex-wrap items-center gap-2">
                <StaleChip updatedAt={shadowPanel.panel.updatedAt} />
                <Link
                  href="/shadow-evidence"
                  className="inline-flex min-h-[40px] items-center gap-1.5 px-3 py-2 rounded-md border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-xs font-semibold text-terminal-text transition-colors shadow-panel"
                >
                  Open Shadow Evidence
                  <ArrowRight className="w-3 h-3 text-terminal-muted" aria-hidden="true" />
                </Link>
              </span>
            }
          />
          {shadowPanel.panel.loading && !shadow && authed ? (
            <SkeletonRows rows={3} />
          ) : shadowPanel.panel.error && !shadow ? (
            <PanelError
              message={`Shadow validation unavailable: ${shadowPanel.panel.error}`}
              onRetry={() => void shadowPanel.refresh()}
            />
          ) : shadow ? (
            <div className={`terminal-card p-4 space-y-3 ${shadowPanel.panel.error ? "opacity-60" : ""}`}>
              {shadowPanel.panel.error && (
                <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                  <span>
                    Refresh failed ({shadowPanel.panel.error}) — showing last shadow data from{" "}
                    {formatIstTime(shadowPanel.panel.updatedAt)}.
                  </span>
                  <Button variant="outline" onClick={() => void shadowPanel.refresh()}>
                    Retry
                  </Button>
                </div>
              )}
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="text-terminal-secondary">
                  Net expectancy after costs:{" "}
                  <SignedR value={shadow.validation.netExpectancyR} decimals={3} />
                  {shadow.validation.netExpectancyInr !== null && (
                    <>
                      {" "}
                      · <SignedInr value={shadow.validation.netExpectancyInr} /> per executed
                      paper trade
                    </>
                  )}
                  {shadow.validation.settledTrades !== null &&
                    ` · ${formatNumber(shadow.validation.settledTrades, 0)} paper trades settled`}
                  {shadow.validation.settledTotal !== null &&
                    ` · ${formatNumber(shadow.validation.settledTotal, 0)} counterfactual settled`}
                </span>
                {shadow.validation.allGatesMet ? (
                  <StatusPill tone="profit">✓ All scaling gates met</StatusPill>
                ) : (
                  <StatusPill tone="warn">Scaling gates not all met yet</StatusPill>
                )}
                <StatusPill tone="paper">SHADOW — counterfactual</StatusPill>
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                <ProgressGateMeter
                  label="Shadow days"
                  gate={shadow.validation.gates.days}
                  unit="days"
                  compact
                />
                <ProgressGateMeter
                  label="Settled paper trades"
                  gate={shadow.validation.gates.trades}
                  unit="trades"
                  compact
                />
                <GateMeter
                  label="Net expectancy"
                  valueText={
                    shadow.validation.netExpectancyR === null
                      ? "Unavailable"
                      : `${shadow.validation.netExpectancyR > 0 ? "▲ +" : shadow.validation.netExpectancyR < 0 ? "▼ " : ""}${formatNumber(shadow.validation.netExpectancyR, 3)}R`
                  }
                  detail="Requirement: > 0R over executed paper trades, after costs"
                  pct={
                    shadow.validation.netExpectancyR === null
                      ? null
                      : shadow.validation.netExpectancyR > 0
                        ? 100
                        : 0
                  }
                  met={shadow.validation.gates.expectancyPositive}
                  compact
                />
                <GateMeter
                  label="Max drawdown"
                  valueText={
                    shadow.validation.maxDrawdownPct === null
                      ? "Unavailable"
                      : `${formatNumber(Math.abs(shadow.validation.maxDrawdownPct), 2)}%`
                  }
                  detail="Requirement: under 8%"
                  pct={
                    shadow.validation.maxDrawdownPct === null
                      ? null
                      : (Math.abs(shadow.validation.maxDrawdownPct) / 8) * 100
                  }
                  met={shadow.validation.gates.drawdownOk}
                  compact
                />
              </div>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <ProgressGateMeter
                  label="Calibration settled outcomes"
                  gate={{
                    current: shadow.calibration.settledOutcomes,
                    required: shadow.calibration.minRequired,
                    met:
                      shadow.calibration.settledOutcomes === null
                        ? null
                        : shadow.calibration.settledOutcomes >= shadow.calibration.minRequired,
                  }}
                  unit="outcomes"
                  compact
                />
                <div className="rounded-lg border border-terminal-border bg-terminal-panel px-3 py-2.5 space-y-1.5 min-w-0">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="text-data font-medium text-terminal-muted">
                      Strategy ladder
                    </span>
                    {shadow.calibration.active === null ? (
                      <StatusPill tone="warn">Calibrator state unavailable</StatusPill>
                    ) : shadow.calibration.active ? (
                      <StatusPill tone="profit">Calibrator active</StatusPill>
                    ) : (
                      <StatusPill tone="warn">Calibrator inactive</StatusPill>
                    )}
                  </div>
                  {shadowLadderPanel.panel.loading && shadowLadder.length === 0 ? (
                    <p className="text-xs text-terminal-muted">Loading strategy ladder…</p>
                  ) : shadowLadderPanel.panel.error && shadowLadder.length === 0 ? (
                    <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
                      <span>Strategy ladder unavailable: {shadowLadderPanel.panel.error}</span>
                      <Button variant="outline" onClick={() => void shadowLadderPanel.refresh()}>
                        Retry
                      </Button>
                    </div>
                  ) : shadowLadder.length === 0 ? (
                    <p className="text-xs text-terminal-muted">No strategy ladder data yet.</p>
                  ) : (
                    <>
                      <div className="text-sm font-semibold text-terminal-text tabular-nums">
                        {formatNumber(shadowEligibleCount, 0)} of{" "}
                        {formatNumber(shadowLadder.length, 0)} strategies live-eligible
                      </div>
                      <div className="text-data text-terminal-muted">
                        {closestStrategy
                          ? `Closest: ${closestStrategy.strategyCode} — ${closestStrategy.shadowDays !== null ? `${formatNumber(closestStrategy.shadowDays, 0)}${closestStrategy.requiredShadowDays !== null ? `/${formatNumber(closestStrategy.requiredShadowDays, 0)}` : ""} days` : "days unavailable"}, ${closestStrategy.shadowTrades !== null ? `${formatNumber(closestStrategy.shadowTrades, 0)}${closestStrategy.requiredShadowTrades !== null ? `/${formatNumber(closestStrategy.requiredShadowTrades, 0)}` : ""} trades` : "trades unavailable"}`
                          : "Every listed strategy is live-eligible."}
                      </div>
                    </>
                  )}
                </div>
              </div>
              <p className="text-data text-terminal-muted">
                Expectancy by strategy × regime, veto quality, calibration and the candidate
                drill-down are on the{" "}
                <Link href="/shadow-evidence" className="font-semibold underline underline-offset-2">
                  Shadow Evidence
                </Link>{" "}
                page. Shadow outcomes are counterfactual — no capital is at risk.
                {shadow.validation.derived &&
                  " Gates are derived from settled ledger data until the backend validation block ships."}
              </p>
            </div>
          ) : (
            <div className="terminal-card p-4 text-xs text-terminal-secondary">
              Shadow validation is <strong>Unavailable</strong> — sign in to load shadow gates,
              expectancy and calibration progress.
            </div>
          )}
        </section>

        {/* Stateful quick links (M1) */}
        <nav aria-label="Quick workflows" className="flex flex-wrap items-center gap-2">
          <span className="text-data font-mono uppercase tracking-wider text-terminal-muted mr-1">
            Quick Workflows:
          </span>
          {quickLinks.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              className="inline-flex min-h-[40px] items-center gap-1.5 px-3 py-2 rounded-md border border-terminal-border bg-terminal-panel hover:bg-terminal-surface hover:border-info-border text-xs font-medium text-terminal-secondary hover:text-info transition-colors shadow-panel"
            >
              <span>{item.label}</span>
              {item.count && (
                <span className="rounded-full bg-info-bg text-info px-1.5 py-0.5 text-meta font-semibold">
                  {item.count}
                </span>
              )}
              <ArrowRight className="w-3 h-3 text-terminal-muted" aria-hidden="true" />
            </Link>
          ))}
        </nav>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          <div className="lg:col-span-2 terminal-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                Safety &amp; Regulatory Guardrails
              </h2>
              <span className="flex items-center gap-2">
                <StaleChip updatedAt={overviewAsOf} />
                <Link
                  href="/risk"
                  className={`inline-flex min-h-[40px] items-center text-data font-mono font-semibold px-3 py-2 rounded border transition-colors ${
                    overview?.kill_switch_active
                      ? "bg-loss-bg border-loss-border text-loss hover:bg-loss-bg"
                      : overview
                        ? "bg-profit-bg border-profit-border text-profit hover:bg-profit-bg"
                        : "bg-warn-bg border-warn-border text-warn hover:bg-warn-bg"
                  }`}
                >
                  {overview
                    ? overview.kill_switch_active
                      ? "KILL SWITCH ACTIVE"
                      : "GUARDRAILS ACTIVE"
                    : "GUARDRAIL STATE UNKNOWN"}
                </Link>
              </span>
            </div>
            <div className="grid sm:grid-cols-2 gap-2.5 text-xs">
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Live Order Execution</div>
                <div
                  className={`font-mono font-semibold mt-1 ${
                    healthData
                      ? healthData.live_execution_enabled
                        ? "text-loss"
                        : "text-profit"
                      : "text-warn"
                  }`}
                >
                  {healthData
                    ? healthData.live_execution_enabled
                      ? "ENABLED (APPROVAL REQUIRED)"
                      : "DISABLED BY DEFAULT"
                    : "UNKNOWN — health check unavailable"}
                </div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">
                  Naked Short Options / Averaging
                </div>
                <div
                  className={`font-mono font-semibold mt-1 ${
                    limits
                      ? limits.allow_naked_short || limits.allow_averaging_losers
                        ? "text-loss"
                        : "text-profit"
                      : "text-warn"
                  }`}
                >
                  {limits
                    ? limits.allow_naked_short || limits.allow_averaging_losers
                      ? `ENABLED in Risk Center (${[
                          limits.allow_naked_short ? "naked shorts" : null,
                          limits.allow_averaging_losers ? "averaging losers" : null,
                        ]
                          .filter(Boolean)
                          .join(", ")})`
                      : "DISABLED (risk profile)"
                    : "Unavailable — risk limits not loaded"}
                </div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Risk Per Trade Default / Max</div>
                <div className="font-mono font-semibold text-terminal-text mt-1 tabular-nums break-words">
                  {defaultRiskPct !== null &&
                  defaultRiskInr !== null &&
                  maxRiskPct !== null &&
                  maxRiskInr !== null ? (
                    <>
                      {formatNumber(defaultRiskPct, 2)}% ({formatInr(defaultRiskInr, 0)}) /{" "}
                      {formatNumber(maxRiskPct, 2)}% ({formatInr(maxRiskInr, 0)})
                    </>
                  ) : (
                    <span className="text-warn">Unavailable — risk limits not loaded</span>
                  )}
                </div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Consecutive Loss Pause</div>
                <div
                  className={`font-mono font-semibold mt-1 ${limits ? "text-terminal-text" : "text-warn"}`}
                >
                  {limits
                    ? `${limits.consecutive_loss_pause_count} consecutive losses (risk profile)`
                    : "Unavailable — risk limits not loaded"}
                </div>
              </div>
            </div>
            {/* Guardrail proximity meters (M13) */}
            <div className="grid sm:grid-cols-3 gap-4 pt-1">
              <ProximityMeter
                label="Daily loss budget"
                usedPct={dailyUsedPct}
                detail={
                  dailyCapInr !== null && dailyRemaining !== null
                    ? `${formatInr(dailyCapInr - dailyRemaining, 0)} of ${formatInr(dailyCapInr, 0)} daily cap used`
                    : "Daily cap or remaining loss unavailable"
                }
              />
              <ProximityMeter
                label="Open positions"
                usedPct={positionsUsedPct}
                detail={
                  overview && limits
                    ? `${overview.open_positions_count} of ${limits.max_simultaneous_positions} baskets open`
                    : "Position limit unavailable"
                }
              />
              <ProximityMeter
                label="Margin utilization"
                usedPct={marginUsedPct}
                detail={
                  heatmap
                    ? `${formatInr(heatmap.reserved_margin_inr, 0)} reserved of ${formatInr(heatmap.capital_inr, 0)}`
                    : "Margin detail unavailable"
                }
              />
            </div>
            {limitsPanel.panel.error && (
              <PanelError
                message={`Risk limits unavailable: ${limitsPanel.panel.error}`}
                onRetry={() => void limitsPanel.refresh()}
              />
            )}
          </div>

          {/* Freshness split: market data vs system (M42) */}
          <div className="terminal-card p-4 space-y-3">
            <h2 className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
              Freshness &amp; Services
            </h2>
            <div className="space-y-1">
              <h3 className="text-data font-semibold text-terminal-secondary">Market data</h3>
              <div className="space-y-1.5 text-xs font-mono">
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">Quote freshness</span>
                  {overview?.data_freshness ? (
                    <StatusPill
                      tone={
                        overview.data_freshness === "STALE"
                          ? "loss"
                          : overview.data_freshness === "FRESH"
                            ? "profit"
                            : "warn"
                      }
                    >
                      {overview.data_freshness}
                    </StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unknown</StatusPill>
                  )}
                </div>
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">Latest quote</span>
                  <span className="text-terminal-secondary tabular-nums break-words">
                    {overview?.latest_quote_ts_ist
                      ? `${overview.latest_quote_ts_ist.slice(11, 19)} IST`
                      : "Unavailable"}
                  </span>
                </div>
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">Indices feed</span>
                  <StaleChip updatedAt={indicesPanel.panel.updatedAt} />
                </div>
              </div>
            </div>
            <div className="space-y-1">
              <h3 className="text-data font-semibold text-terminal-secondary">System</h3>
              <div className="space-y-1.5 text-xs font-mono">
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">FastAPI Core</span>
                  {healthData?.status ? (
                    <StatusPill tone={healthData.status === "ok" ? "profit" : "warn"}>
                      {healthData.status.toUpperCase()}
                    </StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unknown</StatusPill>
                  )}
                </div>
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">Primary Database</span>
                  {readinessData?.database ? (
                    <StatusPill
                      tone={
                        readinessData.database === "ok"
                          ? "profit"
                          : readinessData.database === "error"
                            ? "loss"
                            : "warn"
                      }
                    >
                      {readinessData.database.toUpperCase()}
                    </StatusPill>
                  ) : (
                    <StatusPill tone="warn">Unknown</StatusPill>
                  )}
                </div>
                <div className="flex flex-wrap justify-between gap-2 py-1.5 border-b border-terminal-border">
                  <span className="text-terminal-muted">NVIDIA NIM Service</span>
                  {overview?.ai_service_status ? (
                    <StatusPill
                      tone={overview.ai_service_status === "CONFIGURED" ? "profit" : "warn"}
                    >
                      {overview.ai_service_status}
                    </StatusPill>
                  ) : (
                    <StatusPill tone="warn">{authed ? "Unknown" : "Sign in"}</StatusPill>
                  )}
                </div>
                <div className="flex flex-wrap justify-between gap-2 py-1.5">
                  <span className="text-terminal-muted">Overview as of</span>
                  <span className="text-terminal-secondary tabular-nums">
                    {overview ? formatIstTime(overviewAsOf) : "—"}
                  </span>
                </div>
              </div>
              {(health.panel.error || readiness.panel.error) && (
                <PanelError
                  message={`System status check failed: ${health.panel.error ?? readiness.panel.error}`}
                  onRetry={() => {
                    void health.refresh();
                    void readiness.refresh();
                  }}
                />
              )}
            </div>
          </div>
        </div>

        {heatmapPanel.panel.error && heatmap && (
          <NoticeBanner
            tone="warning"
            message={`Portfolio heatmap refresh failed (${heatmapPanel.panel.error}) — margin figures above are from ${formatIstTime(heatmapPanel.panel.updatedAt)}.`}
          />
        )}
      </div>
    </AppShell>
  );
}
