"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { ArrowRight } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatBrokerName, formatInr, formatNumber } from "@/lib/format";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import type { DataProvenance, ReadinessStatus, SystemHealth } from "@/types/trading";
import type { PortfolioHeatmapResponse } from "@/types/v2";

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
  risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
  weekly_loss_limit_pct: string;
  max_simultaneous_positions: number;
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

interface StatCard {
  label: string;
  value: string;
  sublabel: string;
  provenance: DataProvenance;
  accent?: string;
}

const QUICK_LINKS = [
  { href: "/market", label: "Live Market" },
  { href: "/option-chain", label: "Option Chain" },
  { href: "/ai-scanner", label: "AI Scanner" },
  { href: "/approvals", label: "Approvals" },
  { href: "/paper-trading", label: "Paper Trading" },
  { href: "/portfolio", label: "Portfolio Heat" },
  { href: "/risk", label: "Risk Center" },
];

export default function DashboardPage() {
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [readiness, setReadiness] = useState<ReadinessStatus | null>(null);
  const [overview, setOverview] = useState<DashboardOverview | null>(null);
  const [limits, setLimits] = useState<RiskLimitsSummary | null>(null);
  const [heatmap, setHeatmap] = useState<PortfolioHeatmapResponse | null>(null);
  const [indices, setIndices] = useState<IndexQuoteItem[]>([]);
  const [authenticated, setAuthenticated] = useState(true);

  const handleDashboardStream = useCallback((msg: LiveStreamMessage) => {
    if (msg.channel === "market:quotes" && msg.event_type === "INDEX_QUOTE") {
      const p = msg.payload;
      if (typeof p.underlying_name !== "string") return;
      setIndices((prev) =>
        prev.map((item) =>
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
        )
      );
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
        setOverview((prev) =>
          prev
            ? {
                ...prev,
                data_freshness: p.is_fresh === false ? "STALE" : "FRESH",
                latest_quote_ts_ist: `${tsIst}+05:30`,
              }
            : prev
        );
      }
      return;
    }
    if (isUserPositionsChannel(msg.channel) && getStoredAccessToken()) {
      apiRequest<DashboardOverview>("/dashboard/overview").then(setOverview).catch(() => {});
      apiRequest<PortfolioHeatmapResponse>("/portfolio/heatmap").then(setHeatmap).catch(() => {});
    }
  }, []);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(
    () => (posChannel ? [posChannel, "market:quotes"] : ["market:quotes"]),
    [posChannel]
  );
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: handleDashboardStream,
  });

  useEffect(() => {
    apiRequest<SystemHealth>("/system/health").then(setHealth).catch(() => {});
    apiRequest<ReadinessStatus>("/system/readiness").then(setReadiness).catch(() => {});
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) return;

    const refreshDashboard = () => {
      apiRequest<DashboardOverview>("/dashboard/overview").then(setOverview).catch(() => {});
      apiRequest<RiskLimitsSummary>("/risk/limits").then(setLimits).catch(() => {});
      apiRequest<PortfolioHeatmapResponse>("/portfolio/heatmap").then(setHeatmap).catch(() => {});
      apiRequest<{ indices?: IndexQuoteItem[] }>("/dashboard/market-status")
        .then((res) => {
          if (Array.isArray(res.indices)) setIndices(res.indices);
        })
        .catch(() => {});
    };
    refreshDashboard();
    const timer = window.setInterval(refreshDashboard, 15000);
    return () => window.clearInterval(timer);
  }, []);

  const prov: DataProvenance = overview?.provenance || "PAPER";
  const baseCap = Number(overview?.total_capital_inr ?? limits?.capital_inr ?? 50000);
  const weeklyPct = Number(limits?.weekly_loss_limit_pct ?? 4);
  const defaultRiskPct = Number(limits?.risk_per_trade_pct ?? 0.5);
  const defaultRiskInr = (baseCap * defaultRiskPct) / 100;
  const maxRiskInr = (baseCap * 1.0) / 100;
  const weeklyCapInr = Math.round((baseCap * weeklyPct) / 100).toLocaleString("en-IN");
  const cards: StatCard[] = [
    {
      label: "Total Capital",
      value: formatInr(overview?.total_capital_inr ?? 50000),
      sublabel: limits?.risk_per_trade_pct
        ? `Style Risk: S ${limits.scalping_risk_pct ?? limits.risk_per_trade_pct}% · I ${limits.intraday_risk_pct ?? limits.risk_per_trade_pct}% · SW ${limits.swing_risk_pct ?? limits.risk_per_trade_pct}%`
        : "Configured base capital",
      provenance: prov,
    },
    {
      label: "Available Funds",
      value: formatInr(overview?.available_funds_inr ?? 50000),
      sublabel: heatmap
        ? `Margin used: ${formatNumber(heatmap.exposure_utilization_pct, 1)}% (${formatInr(heatmap.reserved_margin_inr)})`
        : "Unencumbered margin",
      provenance: prov,
    },
    {
      label: "Today's Realized P&L",
      value: formatInr(overview?.today_realized_pnl_inr ?? 0, 2, { signed: true }),
      sublabel: "Closed trades today",
      provenance: prov,
      accent: pnlTone(overview?.today_realized_pnl_inr ?? 0),
    },
    {
      label: "Unrealized P&L",
      value: formatInr(overview?.unrealized_pnl_inr ?? 0, 2, { signed: true }),
      sublabel: heatmap
        ? `Net Δ ${heatmap.net_greeks.delta} · θ/day ${formatInr(heatmap.net_greeks.theta_per_day)}`
        : "Mark-to-market open legs",
      provenance: prov,
      accent: pnlTone(overview?.unrealized_pnl_inr ?? 0),
    },
    {
      label: "Weekly P&L / Max DD",
      value: `${formatInr(overview?.weekly_pnl_inr ?? 0, 2, { signed: true })} / ${formatNumber(overview?.max_drawdown_pct ?? 0, 2)}%`,
      sublabel: `Weekly limit: ${formatNumber(limits?.weekly_loss_limit_pct ?? 4, 2)}% (₹${weeklyCapInr})`,
      provenance: prov,
      accent: pnlTone(overview?.weekly_pnl_inr ?? 0),
    },
    {
      label: "Daily Loss Remaining",
      value: formatInr(overview?.daily_loss_remaining_inr ?? 1000),
      sublabel: `${formatNumber(limits?.daily_loss_limit_pct ?? 2, 2)}% daily cap`,
      provenance: prov,
      accent: "text-emerald-700 dark:text-emerald-400",
    },
    {
      label: "Open Positions / Approvals",
      value: `${overview?.open_positions_count ?? 0} / ${overview?.pending_approvals_count ?? 0}`,
      sublabel: `Max simultaneous baskets: ${limits?.max_simultaneous_positions ?? 2}`,
      provenance: prov,
    },
    {
      label: "Market Regime",
      value: overview?.market_regime ? overview.market_regime.replaceAll("_", " ") : "WAIT",
      sublabel: `Broker: ${formatBrokerName(overview?.broker_status ?? readiness?.broker_adapter, "MOCK")}`,
      provenance: "DELAYED",
    },
  ];

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Overview Terminal"
          subtitle="Capital safety, portfolio exposure, market regime, and execution readiness"
          actions={
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              <span className="px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-panel text-terminal-secondary shadow-panel">
                BROKER: {formatBrokerName(readiness?.broker_adapter, "MOCK")}
              </span>
              <span className="px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-panel text-terminal-secondary shadow-panel">
                DB: {readiness?.database?.toUpperCase() || "..."}
              </span>
              <span className="px-2.5 py-1 rounded-md border border-sky-200 bg-sky-50 text-sky-800 font-medium">
                MODE: {health?.trading_mode || "PAPER"}
              </span>
            </div>
          }
        />

        {!authenticated && (
          <NoticeBanner
            tone="info"
            message="Showing default paper-mode safety profile. Sign in to load live account balances, positions, and AI service status."
            showSignIn
          />
        )}

        {indices.length > 0 && (
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
            {indices.map((idx) => {
              const isPos = Number(idx.change) >= 0;
              return (
                <Link
                  key={idx.underlying_name}
                  href="/market"
                  className="terminal-card p-3 hover:border-sky-300 transition-colors"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-xs font-mono font-semibold text-terminal-text">
                      {idx.underlying_name}
                    </span>
                    <div className="flex items-center gap-1.5">
                      <ProvenanceBadge label={idx.provenance} />
                      <span
                        className={`text-[9px] font-mono font-semibold px-1.5 py-0.5 rounded border ${
                          wsConnected
                            ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                            : "border-slate-200 bg-slate-100 text-slate-700"
                        }`}
                      >
                        {wsConnected ? "WS" : "REST"}
                      </span>
                    </div>
                  </div>
                  <div className="mt-1 flex items-baseline justify-between font-mono tabular-nums">
                    <span className="text-base font-semibold text-terminal-text">
                      {formatNumber(idx.ltp, 2)}
                    </span>
                    <span className={`text-xs font-semibold ${isPos ? "text-emerald-700" : "text-rose-700"}`}>
                      {isPos ? "+" : ""}
                      {formatNumber(idx.change, 2)} ({formatNumber(idx.change_pct, 2)}%)
                    </span>
                  </div>
                </Link>
              );
            })}
          </div>
        )}

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          {cards.map((card) => (
            <div key={card.label} className="terminal-card p-3.5 space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] font-semibold uppercase tracking-wider text-terminal-muted">
                  {card.label}
                </span>
                <ProvenanceBadge label={card.provenance} />
              </div>
              <div
                className={`text-lg xl:text-xl font-mono font-semibold tabular-nums truncate ${card.accent || "text-terminal-text"}`}
                title={card.value}
              >
                {card.value}
              </div>
              <div className="text-[11px] text-terminal-muted">{card.sublabel}</div>
            </div>
          ))}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <span className="text-[11px] font-mono uppercase tracking-wider text-terminal-muted mr-1">
            Quick Workflows:
          </span>
          {QUICK_LINKS.map((item) => (
            <Link
              key={item.href}
              href={item.href}
              className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-panel hover:bg-terminal-surface hover:border-sky-300 text-xs font-medium text-terminal-secondary hover:text-sky-800 transition-colors shadow-panel"
            >
              <span>{item.label}</span>
              <ArrowRight className="w-3 h-3 text-terminal-muted" aria-hidden="true" />
            </Link>
          ))}
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          <div className="lg:col-span-2 terminal-card p-4 space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                Safety &amp; Regulatory Guardrails
              </h2>
              <Link
                href="/risk"
                className={`text-[11px] font-mono font-semibold px-2 py-0.5 rounded border transition-colors ${
                  overview?.kill_switch_active
                    ? "bg-rose-50 border-rose-200 text-rose-700 hover:bg-rose-100"
                    : "bg-emerald-50 border-emerald-200 text-emerald-700 hover:bg-emerald-100"
                }`}
              >
                {overview?.kill_switch_active ? "KILL SWITCH ACTIVE" : "GUARDRAILS ACTIVE"}
              </Link>
            </div>
            <div className="grid sm:grid-cols-2 gap-2.5 text-xs">
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Live Order Execution</div>
                <div
                  className={`font-mono font-semibold mt-1 ${
                    health?.live_execution_enabled ? "text-amber-700" : "text-emerald-700"
                  }`}
                >
                  {health?.live_execution_enabled
                    ? "ENABLED (APPROVAL REQUIRED)"
                    : "DISABLED BY DEFAULT"}
                </div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">
                  Naked Short Options / Averaging
                </div>
                <div className="font-mono font-semibold text-emerald-700 mt-1">DISABLED</div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Risk Per Trade Default / Max</div>
                <div className="font-mono font-semibold text-terminal-text mt-1 tabular-nums">
                  {formatNumber(defaultRiskPct, 2)}% ({formatInr(defaultRiskInr, 0)}) / 1.00% (
                  {formatInr(maxRiskInr, 0)})
                </div>
              </div>
              <div className="rounded-md border border-terminal-border bg-terminal-bg p-3">
                <div className="text-terminal-muted font-medium">Consecutive Loss Pause</div>
                <div className="font-mono font-semibold text-terminal-text mt-1">
                  2 consecutive losses
                </div>
              </div>
            </div>
          </div>

          <div className="terminal-card p-4 space-y-2.5">
            <h2 className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
              Data Freshness &amp; Services
            </h2>
            <div className="space-y-1.5 text-xs font-mono">
              <div className="flex justify-between py-1.5 border-b border-terminal-border">
                <span className="text-terminal-muted">FastAPI Core</span>
                <span
                  className={`font-semibold ${
                    health?.status === "ok" || !health ? "text-emerald-700" : "text-amber-700"
                  }`}
                >
                  {health?.status?.toUpperCase() || "ONLINE"}
                </span>
              </div>
              <div className="flex justify-between py-1.5 border-b border-terminal-border">
                <span className="text-terminal-muted">Primary Database</span>
                <span
                  className={`font-semibold ${
                    readiness?.database === "ok"
                      ? "text-emerald-700"
                      : readiness?.database === "error"
                        ? "text-rose-700"
                        : "text-amber-700"
                  }`}
                >
                  {readiness?.database?.toUpperCase() || "..."}
                </span>
              </div>
              <div className="flex justify-between py-1.5 border-b border-terminal-border">
                <span className="text-terminal-muted">NVIDIA NIM Service</span>
                <span
                  className={`font-semibold ${
                    overview?.ai_service_status === "CONFIGURED"
                      ? "text-emerald-700"
                      : !authenticated && !overview
                        ? "text-terminal-secondary"
                        : "text-amber-700"
                  }`}
                >
                  {overview?.ai_service_status ?? (authenticated ? "UNCONFIGURED" : "SIGN IN")}
                </span>
              </div>
              <div className="flex justify-between py-1.5 border-b border-terminal-border">
                <span className="text-terminal-muted">Data Freshness</span>
                <span
                  className={`font-semibold ${
                    overview?.data_freshness === "STALE"
                      ? "text-rose-700"
                      : !overview || overview.data_freshness === "FRESH" || overview.data_freshness === "READY"
                        ? "text-emerald-700"
                        : "text-amber-700"
                  }`}
                >
                  {overview?.data_freshness ?? "READY"}
                </span>
              </div>
              <div className="flex justify-between py-1.5">
                <span className="text-terminal-muted">IST Timestamp</span>
                <span className="text-terminal-secondary truncate max-w-[160px] tabular-nums">
                  {(overview?.latest_quote_ts_ist || overview?.timestamp_ist || health?.timestamp_ist)?.slice(11, 19) ||
                    "--:--:--"}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
