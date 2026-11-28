"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest } from "@/lib/api";
import type { ReadinessStatus, SystemHealth } from "@/types/trading";

interface StatCard {
  label: string;
  value: string;
  sublabel: string;
  provenance: "LIVE" | "PAPER" | "ESTIMATED" | "DELAYED";
  accent?: string;
}

export default function DashboardPage() {
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [readiness, setReadiness] = useState<ReadinessStatus | null>(null);

  useEffect(() => {
    apiRequest<SystemHealth>("/system/health").then(setHealth).catch(() => {});
    apiRequest<ReadinessStatus>("/system/readiness").then(setReadiness).catch(() => {});
  }, []);

  const cards: StatCard[] = [
    {
      label: "Total Capital",
      value: "₹50,000.00",
      sublabel: "Configured base capital",
      provenance: "PAPER",
    },
    {
      label: "Available Funds",
      value: "₹50,000.00",
      sublabel: "Unencumbered margin",
      provenance: "PAPER",
    },
    {
      label: "Today's Realized P&L",
      value: "₹0.00",
      sublabel: "Closed intraday trades",
      provenance: "PAPER",
    },
    {
      label: "Unrealized P&L",
      value: "₹0.00",
      sublabel: "Mark-to-market open legs",
      provenance: "PAPER",
    },
    {
      label: "Weekly P&L",
      value: "₹0.00",
      sublabel: "Weekly limit: 4.00% (₹2,000)",
      provenance: "PAPER",
    },
    {
      label: "Daily Loss Remaining",
      value: "₹1,000.00",
      sublabel: "2.00% daily cap",
      provenance: "PAPER",
      accent: "text-emerald-300",
    },
    {
      label: "Open Positions / Approvals",
      value: "0 / 0",
      sublabel: "Max simultaneous: 2",
      provenance: "PAPER",
    },
    {
      label: "Market Regime",
      value: "WAIT",
      sublabel: "Awaiting live/candle ingestion",
      provenance: "DELAYED",
    },
  ];

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <h1 className="text-lg font-semibold text-white">Overview Terminal</h1>
            <p className="text-xs text-terminal-muted">
              Capital safety, portfolio exposure, market regime, and execution readiness
            </p>
          </div>
          <div className="flex items-center gap-2 text-xs font-mono">
            <span className="px-2 py-1 rounded border border-terminal-border bg-terminal-panel">
              BROKER: {readiness?.broker_adapter?.toUpperCase() || "MOCK"}
            </span>
            <span className="px-2 py-1 rounded border border-terminal-border bg-terminal-panel">
              DB: {readiness?.database?.toUpperCase() || "..."}
            </span>
            <span className="px-2 py-1 rounded border border-terminal-border bg-terminal-panel">
              MODE: {health?.trading_mode || "PAPER"}
            </span>
          </div>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
          {cards.map((card) => (
            <div
              key={card.label}
              className="rounded-lg border border-terminal-border bg-terminal-panel p-3.5 space-y-1.5"
            >
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11px] font-medium uppercase tracking-wider text-terminal-muted">
                  {card.label}
                </span>
                <ProvenanceBadge label={card.provenance} />
              </div>
              <div className={`text-xl font-mono font-semibold tabular-nums ${card.accent || "text-white"}`}>
                {card.value}
              </div>
              <div className="text-[11px] text-terminal-muted">{card.sublabel}</div>
            </div>
          ))}
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          <div className="lg:col-span-2 rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-2">
            <div className="flex items-center justify-between">
              <h2 className="text-xs font-mono uppercase tracking-wider text-terminal-muted">
                Safety &amp; Regulatory Guardrails
              </h2>
              <span className="text-[11px] font-mono text-emerald-300">ACTIVE</span>
            </div>
            <div className="grid sm:grid-cols-2 gap-2 text-xs">
              <div className="rounded border border-terminal-border bg-terminal-bg/60 p-2.5">
                <div className="text-terminal-muted">Live Order Execution</div>
                <div className="font-mono text-amber-300 mt-0.5">
                  {health?.live_execution_enabled ? "ENABLED (APPROVAL REQUIRED)" : "DISABLED BY DEFAULT"}
                </div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg/60 p-2.5">
                <div className="text-terminal-muted">Naked Short Options / Averaging</div>
                <div className="font-mono text-emerald-300 mt-0.5">DISABLED</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg/60 p-2.5">
                <div className="text-terminal-muted">Risk Per Trade Default / Max</div>
                <div className="font-mono text-white mt-0.5">0.50% (₹250) / 1.00% (₹500)</div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg/60 p-2.5">
                <div className="text-terminal-muted">Consecutive Loss Pause</div>
                <div className="font-mono text-white mt-0.5">2 consecutive losses</div>
              </div>
            </div>
          </div>

          <div className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-2">
            <h2 className="text-xs font-mono uppercase tracking-wider text-terminal-muted">
              Data Freshness &amp; Services
            </h2>
            <div className="space-y-1.5 text-xs font-mono">
              <div className="flex justify-between py-1 border-b border-terminal-border/60">
                <span className="text-terminal-muted">FastAPI Core</span>
                <span className="text-emerald-300">{health?.status?.toUpperCase() || "ONLINE"}</span>
              </div>
              <div className="flex justify-between py-1 border-b border-terminal-border/60">
                <span className="text-terminal-muted">PostgreSQL / TSDB</span>
                <span className="text-emerald-300">{readiness?.database?.toUpperCase() || "..."}</span>
              </div>
              <div className="flex justify-between py-1 border-b border-terminal-border/60">
                <span className="text-terminal-muted">Redis Stream Bus</span>
                <span className="text-amber-300">{readiness?.redis?.toUpperCase() || "..."}</span>
              </div>
              <div className="flex justify-between py-1">
                <span className="text-terminal-muted">IST Timestamp</span>
                <span className="text-slate-300 truncate max-w-[160px]">
                  {health?.timestamp_ist?.slice(11, 19) || "--:--:--"}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
