"use client";

import React, { useEffect, useState } from "react";
import { Bot } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface AgentCard {
  id: string;
  agent_key: string;
  name: string;
  role_description: string;
  model_profile: string;
  is_enabled: boolean;
  latest_status: string;
  latest_model_id: string | null;
  latest_latency_ms: number | null;
  latest_validation: string | null;
  latest_error?: string | null;
  latest_tokens?: number;
  latest_cost_usd?: string;
  latest_input_data_ts?: string | null;
  latest_run_at: string | null;
  latest_output: {
    summary?: string;
    bias?: string;
    confidence?: number;
    warnings?: string[];
    validation_verdict?: string | null;
  } | null;
}

interface LearningScoreboard {
  lookback_days: number;
  sample_trades: number;
  adaptive_ready: boolean;
  strategies: Array<{
    strategy_code: string;
    trades: number;
    win_rate_pct: number;
    profit_factor: number;
    expectancy_inr: string;
    net_pnl_inr: string;
    calibration_pts: number;
  }>;
  agents: Array<{
    agent_key: string;
    directional_calls: number;
    winning_calls: number;
    hit_rate_pct: number;
    adaptive_weight_multiplier: number;
  }>;
}

export default function AgentsPage() {
  const [agents, setAgents] = useState<AgentCard[]>([]);
  const [scoreboard, setScoreboard] = useState<LearningScoreboard | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to monitor all nine specialized AI agents.");
      return;
    }
    apiRequest<AgentCard[]>("/ai/agents")
      .then(setAgents)
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load agents"));
    apiRequest<LearningScoreboard>("/ai/learning-scoreboard")
      .then(setScoreboard)
      .catch(() => {});
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="AI Agent Monitor (9 Specialized Agents)"
          subtitle="Model routing, latency, input data timestamp, validation status, token consumption, and cost summaries"
        />

        {notice && <NoticeBanner message={notice} tone="warning" />}

        {agents.length === 0 && !notice ? (
          <EmptyState icon={Bot} title="No AI agents loaded" />
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {agents.map((a) => (
              <div key={a.agent_key} className="terminal-card p-4 space-y-2.5">
                <div className="flex items-start justify-between gap-2">
                  <div>
                    <div className="text-sm font-semibold text-terminal-text">{a.name}</div>
                    <div className="text-[11px] font-mono font-medium text-sky-700">
                      {a.model_profile}
                    </div>
                  </div>
                  <span className="text-[10px] font-mono font-semibold px-2 py-0.5 rounded border border-terminal-border bg-terminal-surface text-terminal-secondary">
                    {a.latest_status}
                  </span>
                </div>

                <p className="text-xs text-terminal-muted leading-relaxed">{a.role_description}</p>

                <div className="grid grid-cols-2 gap-2 text-[11px] font-mono border-t border-terminal-border pt-2.5 tabular-nums">
                  <div>
                    <span className="text-terminal-muted">Model: </span>
                    <span className="text-terminal-text font-medium truncate block">
                      {a.latest_model_id || "Default"}
                    </span>
                  </div>
                  <div>
                    <span className="text-terminal-muted">Latency / Validation: </span>
                    <span className="text-terminal-text font-medium block">
                      {a.latest_latency_ms ?? 0}ms · {a.latest_validation || "-"}
                    </span>
                  </div>
                  <div>
                    <span className="text-terminal-muted">Tokens / Cost: </span>
                    <span className="text-terminal-text font-medium block">
                      {a.latest_tokens ?? 0} tok · ${a.latest_cost_usd ?? "0.0000"}
                    </span>
                  </div>
                  <div>
                    <span className="text-terminal-muted">Input Timestamp: </span>
                    <span className="text-terminal-text font-medium truncate block">
                      {a.latest_input_data_ts ? a.latest_input_data_ts.slice(0, 19) : "-"}
                    </span>
                  </div>
                </div>

                {a.latest_error && (
                  <div className="rounded border border-rose-200 bg-rose-50 px-2 py-1 text-[11px] font-mono text-rose-800">
                    Error: {a.latest_error}
                  </div>
                )}

                {a.latest_output?.summary && (
                  <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-xs text-terminal-secondary">
                    <div>{a.latest_output.summary}</div>
                    {a.latest_output.validation_verdict && (
                      <div className="mt-1.5 text-[11px] font-mono font-semibold text-amber-800">
                        Verdict: {a.latest_output.validation_verdict}
                      </div>
                    )}
                  </div>
                )}
              </div>
            ))}
          </div>
        )}

        {scoreboard && (
          <div className="terminal-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                Closed-Loop Attribution &amp; Self-Learning Scoreboard ({scoreboard.lookback_days}d ·{" "}
                {scoreboard.sample_trades} Resolved Trades)
              </div>
              <span
                className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  scoreboard.adaptive_ready
                    ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                    : "bg-slate-100 border-slate-200 text-slate-700"
                }`}
              >
                {scoreboard.adaptive_ready ? "ADAPTIVE CALIBRATION ACTIVE" : "COLLECTING SAMPLES (<8 TRADES)"}
              </span>
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs font-mono tabular-nums">
              <div className="overflow-x-auto rounded border border-terminal-border">
                <table className="w-full text-left">
                  <thead className="terminal-table-head">
                    <tr>
                      <th className="px-2.5 py-2">Strategy</th>
                      <th className="px-2.5 py-2">Trades / WR</th>
                      <th className="px-2.5 py-2">PF / Net</th>
                      <th className="px-2.5 py-2">Calib Pts</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {scoreboard.strategies.length === 0 ? (
                      <tr>
                        <td colSpan={4} className="px-2.5 py-4 text-center text-terminal-muted font-sans">
                          No closed journal trades in window yet.
                        </td>
                      </tr>
                    ) : (
                      scoreboard.strategies.slice(0, 8).map((s) => (
                        <tr key={s.strategy_code}>
                          <td className="px-2.5 py-1.5 font-semibold">{s.strategy_code}</td>
                          <td className="px-2.5 py-1.5">
                            {s.trades} · {s.win_rate_pct}%
                          </td>
                          <td className="px-2.5 py-1.5">
                            {s.profit_factor} · ₹{s.net_pnl_inr}
                          </td>
                          <td className="px-2.5 py-1.5">
                            {s.calibration_pts >= 0 ? `+${s.calibration_pts}` : s.calibration_pts}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
              <div className="overflow-x-auto rounded border border-terminal-border">
                <table className="w-full text-left">
                  <thead className="terminal-table-head">
                    <tr>
                      <th className="px-2.5 py-2">AI Agent</th>
                      <th className="px-2.5 py-2">Calls</th>
                      <th className="px-2.5 py-2">Hit Rate</th>
                      <th className="px-2.5 py-2">Weight Mult</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {scoreboard.agents.length === 0 ? (
                      <tr>
                        <td colSpan={4} className="px-2.5 py-4 text-center text-terminal-muted font-sans">
                          Collecting matched AI call outcomes.
                        </td>
                      </tr>
                    ) : (
                      scoreboard.agents.map((ag) => (
                        <tr key={ag.agent_key}>
                          <td className="px-2.5 py-1.5 font-semibold">{ag.agent_key}</td>
                          <td className="px-2.5 py-1.5">{ag.directional_calls}</td>
                          <td className="px-2.5 py-1.5">{ag.hit_rate_pct}%</td>
                          <td className="px-2.5 py-1.5">{ag.adaptive_weight_multiplier}x</td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          </div>
        )}
      </div>
    </AppShell>
  );
}
