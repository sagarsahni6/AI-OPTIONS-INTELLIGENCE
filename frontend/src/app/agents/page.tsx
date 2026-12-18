"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import {
  Activity,
  AlertTriangle,
  Bot,
  ChevronDown,
  ChevronUp,
  Lock,
  Power,
  RefreshCw,
  Shield,
  ShieldAlert,
} from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useLiveStream } from "@/hooks/useLiveStream";
import { useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface AgentCard {
  id: string;
  agent_key: string;
  name: string;
  role_description: string;
  model_profile: string;
  is_enabled: boolean;
  is_core_locked?: boolean;
  prompt_version?: string;
  hit_rate_pct?: number;
  directional_calls?: number;
  winning_calls?: number;
  vetoes_issued?: number;
  veto_saves?: number;
  veto_precision_pct?: number;
  adaptive_weight_multiplier?: number;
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
    key_observations?: string[];
    warnings?: string[];
    validation_verdict?: string | null;
    guardian_action?: string | null;
  } | null;
}

interface GateDiagnostics {
  weighted_score?: number;
  agreement_pct?: number;
  quorum_pct?: number;
  quorum_passed?: boolean;
  agreement_passed?: boolean;
  missing_mandatory?: string[];
  degraded_agents?: string[];
  block_reasons?: string[];
}

interface MonitorAnalysisRow {
  id: string;
  run_id: string;
  instrument: string;
  market_regime: string;
  bias: string;
  confidence: number;
  data_quality: string;
  decision: string;
  explanation: string;
  gate_diagnostics: GateDiagnostics;
  risk_flags: string[];
  input_data_ts: string;
  created_at: string;
}

interface OpenBasketItem {
  group_key: string;
  mode: string;
  underlying: string;
  strategy_code: string;
  holding_mode: string;
  age_minutes: number;
  net_mtm_inr: number;
  basket_stop_loss_inr: number | null;
  basket_target_inr: number | null;
  legs: Array<{
    symbol: string;
    side: string;
    quantity: number;
    entry: number;
    current: number;
    mtm_inr: number;
  }>;
}

interface MonitorOverview {
  latest_analyses: MonitorAnalysisRow[];
  latest_guardian: {
    run_id: string;
    status: string;
    validation_status: string;
    model_id: string;
    latency_ms: number;
    output_payload: {
      summary?: string;
      confidence?: number;
      guardian_action?: string | null;
      warnings?: string[];
      key_observations?: string[];
    };
    created_at: string;
  } | null;
  open_positions_summary: {
    open_paper_legs: number;
    open_live_legs: number;
    open_baskets_count: number;
    net_unrealized_pnl_inr: string;
    baskets: OpenBasketItem[];
  };
  quarantined_pairs: Array<{
    strategy_code: string;
    market_regime: string;
    trades: number;
    win_rate_pct: number;
    profit_factor: number;
    net_pnl_inr: string;
  }>;
  adaptive_ready: boolean;
  nim_configured: boolean;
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
    vetoes_issued?: number;
    veto_saves?: number;
    veto_precision_pct?: number;
    adaptive_weight_multiplier: number;
  }>;
  quarantined_pairs?: Array<{
    strategy_code: string;
    market_regime: string;
    trades: number;
    win_rate_pct: number;
    profit_factor: number;
    net_pnl_inr: string;
  }>;
}

interface GuardianCheckResponse {
  checked_positions: number;
  message?: string;
  results: Array<{
    run_id: string;
    underlying: string;
    strategy_code?: string;
    guardian_action: string;
    confidence: number;
    summary: string;
  }>;
}

function decisionBadgeClass(decision: string): string {
  const dec = decision.toUpperCase();
  if (dec === "CANDIDATE") return "bg-emerald-50 border-emerald-200 text-emerald-800 dark:bg-emerald-950/40 dark:border-emerald-800 dark:text-emerald-300";
  if (dec === "REJECT") return "bg-rose-50 border-rose-200 text-rose-800 dark:bg-rose-950/40 dark:border-rose-800 dark:text-rose-300";
  return "bg-amber-50 border-amber-200 text-amber-800 dark:bg-amber-950/40 dark:border-amber-800 dark:text-amber-300";
}

function guardianBadgeClass(action: string | null | undefined): string {
  const act = (action || "HOLD").toUpperCase();
  if (act === "EXIT_INVALIDATED") return "bg-rose-50 border-rose-200 text-rose-800 dark:bg-rose-950/40 dark:border-rose-800 dark:text-rose-300";
  if (act === "TIGHTEN_TRAIL" || act === "PARTIAL_SCALE_OUT") {
    return "bg-amber-50 border-amber-200 text-amber-800 dark:bg-amber-950/40 dark:border-amber-800 dark:text-amber-300";
  }
  return "bg-emerald-50 border-emerald-200 text-emerald-800 dark:bg-emerald-950/40 dark:border-emerald-800 dark:text-emerald-300";
}

interface DeliveryAgentCard {
  agent_key: string;
  name: string;
  specialty: string;
  role_description: string;
  model_profile: string;
  prompt_version: string;
  latest_status: string;
  latest_symbol: string | null;
  latest_model_id: string | null;
  latest_latency_ms: number | null;
  latest_used_nim: boolean;
  latest_output: {
    bias?: string;
    confidence?: number;
    summary?: string;
    verdict?: string | null;
  } | null;
}

export default function AgentsPage() {
  const [agents, setAgents] = useState<AgentCard[]>([]);
  const [deliveryAgents, setDeliveryAgents] = useState<DeliveryAgentCard[]>([]);
  const [overview, setOverview] = useState<MonitorOverview | null>(null);
  const [scoreboard, setScoreboard] = useState<LearningScoreboard | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [togglingKey, setTogglingKey] = useState<string | null>(null);
  const [guardianRunning, setGuardianRunning] = useState(false);
  const [guardianStatusMsg, setGuardianStatusMsg] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadAll = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to monitor all 12 specialized AI agents.");
      return;
    }
    try {
      const [agList, ovData, sbData, delAgRes] = await Promise.all([
        apiRequest<AgentCard[]>("/ai/agents"),
        apiRequest<MonitorOverview>("/ai/monitor/overview").catch(() => null),
        apiRequest<LearningScoreboard>("/ai/learning-scoreboard").catch(() => null),
        apiRequest<{ agents: DeliveryAgentCard[] }>("/equity-delivery/agents").catch(() => ({ agents: [] })),
      ]);
      setAgents(agList);
      setDeliveryAgents(delAgRes.agents || []);
      if (ovData) setOverview(ovData);
      if (sbData) setScoreboard(sbData);
      setNotice(null);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load AI Agent Monitor");
    }
  }, []);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(
    () => (posChannel ? ["ai:status", posChannel] : ["ai:status"]),
    [posChannel]
  );
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: (msg) => {
      if (
        msg.channel === "ai:status" ||
        msg.event_type === "PAPER_AUTO_LIFECYCLE_EXIT" ||
        msg.event_type === "POSITIONS_MONITORED"
      ) {
        void loadAll();
      }
    },
  });

  const handleToggleAgent = async (agent: AgentCard) => {
    if (agent.is_core_locked) return;
    setTogglingKey(agent.agent_key);
    try {
      await apiRequest(`/ai/agents/${encodeURIComponent(agent.agent_key)}`, {
        method: "PATCH",
        body: JSON.stringify({ is_enabled: !agent.is_enabled }),
      });
      await loadAll();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Unable to update agent state");
    } finally {
      setTogglingKey(null);
    }
  };

  const handleRunGuardian = async () => {
    setGuardianRunning(true);
    setGuardianStatusMsg(null);
    try {
      const res = await apiRequest<GuardianCheckResponse>("/ai/guardian/check", {
        method: "POST",
        body: JSON.stringify({}),
      });
      if (res.checked_positions === 0) {
        setGuardianStatusMsg(res.message || "No open positions requiring Position Guardian evaluation.");
      } else {
        const actionsText = res.results
          .map((r) => `${r.underlying}: ${r.guardian_action} (${r.confidence}%)`)
          .join(" · ");
        setGuardianStatusMsg(`Guardian checked ${res.checked_positions} basket(s): ${actionsText}`);
      }
      await loadAll();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to run Position Guardian");
    } finally {
      setGuardianRunning(false);
    }
  };

  const quarantinedPairs = overview?.quarantined_pairs || scoreboard?.quarantined_pairs || [];

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <PageHeader
            title="AI Agent Command & Gate Monitor (12 Specialized Agents)"
            subtitle="Stage-1 parallel entry analysts, independent validation quorum gates, event-triggered Position Guardian, and accuracy calibration"
          />
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <span
              className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-[11px] font-mono font-semibold ${
                wsConnected
                  ? "border-emerald-200 bg-emerald-50 text-emerald-800 dark:bg-emerald-950/40 dark:border-emerald-800 dark:text-emerald-300"
                  : "border-terminal-border bg-terminal-surface text-terminal-muted"
              }`}
            >
              <Activity className="w-3.5 h-3.5" />
              {wsConnected ? "LIVE STREAM" : "MANUAL REFRESH"}
            </span>
            <button
              type="button"
              onClick={() => void loadAll()}
              className="inline-flex items-center gap-1.5 rounded border border-terminal-border bg-terminal-surface px-3 py-1.5 text-xs font-medium text-terminal-text hover:bg-terminal-bg"
            >
              <RefreshCw className="w-3.5 h-3.5" />
              Refresh
            </button>
            <button
              type="button"
              onClick={() => void handleRunGuardian()}
              disabled={guardianRunning}
              className="inline-flex items-center gap-1.5 rounded border border-sky-600 bg-sky-600 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-700 disabled:opacity-50"
            >
              <Shield className="w-3.5 h-3.5" />
              {guardianRunning ? "Running Guardian..." : "Run Guardian Check"}
            </button>
          </div>
        </div>

        {notice && <NoticeBanner message={notice} tone="warning" />}
        {guardianStatusMsg && <NoticeBanner message={guardianStatusMsg} tone="info" />}

        {overview && (
          <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
            <div className="xl:col-span-2 terminal-card p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                  Live Gate &amp; Consensus Matrix ({overview.latest_analyses.length} Instruments)
                </div>
                <span className="text-[11px] font-mono text-terminal-muted">
                  Quorum &ge; 60% · Agreement &ge; 62.5% dir / 55% neutral
                </span>
              </div>
              {overview.latest_analyses.length === 0 ? (
                <div className="text-xs text-terminal-muted py-4 text-center">
                  Run Multi-Agent Scan on /ai-scanner to populate consensus and quorum gate telemetry.
                </div>
              ) : (
                <div className="overflow-x-auto rounded border border-terminal-border">
                  <table className="w-full text-left text-xs font-mono tabular-nums">
                    <thead className="terminal-table-head">
                      <tr>
                        <th className="px-2.5 py-2">Symbol</th>
                        <th className="px-2.5 py-2">Decision</th>
                        <th className="px-2.5 py-2">Regime / Bias</th>
                        <th className="px-2.5 py-2">Quorum / Agree</th>
                        <th className="px-2.5 py-2">Gate Notes</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-terminal-border">
                      {overview.latest_analyses.map((row) => {
                        const gd = row.gate_diagnostics || {};
                        const blocks = gd.block_reasons || [];
                        return (
                          <tr key={row.id}>
                            <td className="px-2.5 py-2 font-semibold text-terminal-text">{row.instrument}</td>
                            <td className="px-2.5 py-2">
                              <span className={`px-2 py-0.5 rounded border text-[10px] font-semibold ${decisionBadgeClass(row.decision)}`}>
                                {row.decision} ({row.confidence}%)
                              </span>
                            </td>
                            <td className="px-2.5 py-2 text-terminal-secondary">
                              {row.market_regime} · {row.bias}
                            </td>
                            <td className="px-2.5 py-2">
                              {gd.quorum_pct !== undefined ? `${gd.quorum_pct}%` : "-"} /{" "}
                              {gd.agreement_pct !== undefined ? `${gd.agreement_pct}%` : "-"}
                            </td>
                            <td className="px-2.5 py-2 text-[11px] font-sans text-terminal-muted max-w-xs truncate">
                              {blocks.length > 0 ? blocks.join(" | ") : row.risk_flags.join(", ") || "All gates passed"}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            <div className="terminal-card p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted flex items-center gap-1.5">
                  <ShieldAlert className="w-3.5 h-3.5 text-sky-600" />
                  Active Position Guardian
                </div>
                <span className="text-xs font-mono font-semibold text-terminal-text">
                  MTM ₹{overview.open_positions_summary.net_unrealized_pnl_inr}
                </span>
              </div>

              <div className="grid grid-cols-3 gap-2 text-center text-[11px] font-mono">
                <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                  <div className="text-terminal-muted">Baskets</div>
                  <div className="font-semibold text-terminal-text">
                    {overview.open_positions_summary.open_baskets_count}
                  </div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                  <div className="text-terminal-muted">Paper Legs</div>
                  <div className="font-semibold text-terminal-text">
                    {overview.open_positions_summary.open_paper_legs}
                  </div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                  <div className="text-terminal-muted">Live Legs</div>
                  <div className="font-semibold text-terminal-text">
                    {overview.open_positions_summary.open_live_legs}
                  </div>
                </div>
              </div>

              {overview.latest_guardian ? (
                <div className="rounded border border-terminal-border bg-terminal-bg p-2.5 space-y-1.5 text-xs">
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-mono font-semibold text-terminal-muted">Latest Guardian Action</span>
                    <span
                      className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${guardianBadgeClass(
                        overview.latest_guardian.output_payload?.guardian_action
                      )}`}
                    >
                      {overview.latest_guardian.output_payload?.guardian_action || "HOLD"}
                    </span>
                  </div>
                  <div className="text-terminal-secondary leading-relaxed">
                    {overview.latest_guardian.output_payload?.summary || "No guardian commentary recorded yet."}
                  </div>
                </div>
              ) : (
                <div className="rounded border border-dashed border-terminal-border p-3 text-xs text-terminal-muted">
                  Event-triggered on open positions during thesis drift, VWAP loss, or &ge;45% SL drawdown. Zero extra LLM calls when book is flat.
                </div>
              )}

              {overview.open_positions_summary.baskets.length > 0 && (
                <div className="space-y-1.5 max-h-40 overflow-y-auto">
                  {overview.open_positions_summary.baskets.slice(0, 4).map((b) => (
                    <div
                      key={b.group_key}
                      className="flex items-center justify-between rounded border border-terminal-border px-2.5 py-1.5 text-[11px] font-mono"
                    >
                      <span className="font-semibold truncate">
                        [{b.mode}] {b.underlying} · {b.strategy_code}
                      </span>
                      <span className={b.net_mtm_inr >= 0 ? "text-emerald-600 font-semibold" : "text-rose-600 font-semibold"}>
                        ₹{b.net_mtm_inr.toFixed(2)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        )}

        {agents.length === 0 && !notice ? (
          <EmptyState icon={Bot} title="No AI agents loaded" />
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {agents.map((a) => {
              const isOpen = Boolean(expanded[a.agent_key]);
              const hitRate = a.hit_rate_pct ?? 0;
              const calls = a.directional_calls ?? 0;
              const vetoes = a.vetoes_issued ?? 0;
              const vetoPrec = a.veto_precision_pct ?? 0;
              const mult = a.adaptive_weight_multiplier ?? 1.0;

              return (
                <div
                  key={a.agent_key}
                  className={`terminal-card p-4 space-y-2.5 ${!a.is_enabled ? "opacity-70" : ""}`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-1.5">
                        <span className="text-sm font-semibold text-terminal-text">{a.name}</span>
                        <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-terminal-bg border border-terminal-border text-terminal-muted">
                          {a.prompt_version || "v1"}
                        </span>
                      </div>
                      <div className="text-[11px] font-mono font-medium text-sky-700 dark:text-sky-400">
                        {a.agent_key} · {a.model_profile}
                      </div>
                    </div>
                    <div className="flex items-center gap-1.5">
                      <span className="text-[10px] font-mono font-semibold px-2 py-0.5 rounded border border-terminal-border bg-terminal-surface text-terminal-secondary">
                        {a.is_enabled ? a.latest_status : "DISABLED"}
                      </span>
                      {a.is_core_locked ? (
                        <span
                          title="Mandatory core safety agent"
                          className="inline-flex items-center gap-1 text-[10px] font-mono px-2 py-0.5 rounded border border-amber-200 bg-amber-50 text-amber-800 dark:bg-amber-950/40 dark:border-amber-800 dark:text-amber-300"
                        >
                          <Lock className="w-3 h-3" />
                          CORE
                        </span>
                      ) : (
                        <button
                          type="button"
                          onClick={() => void handleToggleAgent(a)}
                          disabled={togglingKey === a.agent_key}
                          className={`inline-flex items-center gap-1 text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                            a.is_enabled
                              ? "border-emerald-200 bg-emerald-50 text-emerald-800 hover:bg-emerald-100 dark:bg-emerald-950/40 dark:border-emerald-800 dark:text-emerald-300"
                              : "border-slate-300 bg-slate-100 text-slate-700 hover:bg-slate-200 dark:bg-slate-800 dark:border-slate-700 dark:text-slate-300"
                          }`}
                        >
                          <Power className="w-3 h-3" />
                          {a.is_enabled ? "ON" : "OFF"}
                        </button>
                      )}
                    </div>
                  </div>

                  <p className="text-xs text-terminal-muted leading-relaxed">{a.role_description}</p>

                  <div className="flex flex-wrap items-center gap-1.5 text-[10px] font-mono tabular-nums">
                    <span className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary">
                      Hit Rate: {hitRate}% ({calls} calls)
                    </span>
                    <span className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary">
                      Weight: {mult}x
                    </span>
                    {vetoes > 0 && (
                      <span className="px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800 dark:bg-sky-950/40 dark:border-sky-800 dark:text-sky-300">
                        Veto Prec: {vetoPrec}% ({a.veto_saves ?? 0}/{vetoes})
                      </span>
                    )}
                  </div>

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
                    <div className="rounded border border-rose-200 bg-rose-50 px-2 py-1 text-[11px] font-mono text-rose-800 dark:bg-rose-950/40 dark:border-rose-800 dark:text-rose-300">
                      Error: {a.latest_error}
                    </div>
                  )}

                  {a.latest_output?.summary && (
                    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-xs text-terminal-secondary space-y-1.5">
                      <div className="flex items-start justify-between gap-2">
                        <span className="leading-relaxed">{a.latest_output.summary}</span>
                        <button
                          type="button"
                          onClick={() =>
                            setExpanded((prev) => ({ ...prev, [a.agent_key]: !prev[a.agent_key] }))
                          }
                          className="shrink-0 text-[10px] font-mono text-sky-700 dark:text-sky-400 inline-flex items-center gap-0.5 hover:underline"
                        >
                          {isOpen ? (
                            <>
                              Hide <ChevronUp className="w-3 h-3" />
                            </>
                          ) : (
                            <>
                              Details <ChevronDown className="w-3 h-3" />
                            </>
                          )}
                        </button>
                      </div>

                      {a.latest_output.validation_verdict && (
                        <div className="text-[11px] font-mono font-semibold text-amber-800 dark:text-amber-300">
                          Verdict: {a.latest_output.validation_verdict}
                        </div>
                      )}
                      {a.latest_output.guardian_action && (
                        <div className="text-[11px] font-mono font-semibold text-sky-800 dark:text-sky-300">
                          Guardian Action: {a.latest_output.guardian_action}
                        </div>
                      )}

                      {isOpen && (
                        <div className="border-t border-terminal-border pt-2 space-y-1 text-[11px]">
                          {a.latest_output.key_observations && a.latest_output.key_observations.length > 0 && (
                            <div>
                              <div className="font-mono font-semibold text-terminal-muted">Observations</div>
                              <ul className="list-disc pl-4 space-y-0.5">
                                {a.latest_output.key_observations.slice(0, 4).map((obs, idx) => (
                                  <li key={idx}>{obs}</li>
                                ))}
                              </ul>
                            </div>
                          )}
                          {a.latest_output.warnings && a.latest_output.warnings.length > 0 && (
                            <div className="text-amber-700 dark:text-amber-300">
                              <div className="font-mono font-semibold">Warnings</div>
                              <ul className="list-disc pl-4 space-y-0.5">
                                {a.latest_output.warnings.slice(0, 4).map((w, idx) => (
                                  <li key={idx}>{w}</li>
                                ))}
                              </ul>
                            </div>
                          )}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {scoreboard && (
          <div className="terminal-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                Closed-Loop Attribution &amp; Self-Learning Scoreboard ({scoreboard.lookback_days}d ·{" "}
                {scoreboard.sample_trades} Logical Baskets/Trades)
              </div>
              <span
                className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  scoreboard.adaptive_ready
                    ? "bg-emerald-50 border-emerald-200 text-emerald-800 dark:bg-emerald-950/40 dark:border-emerald-800 dark:text-emerald-300"
                    : "bg-slate-100 border-slate-200 text-slate-700 dark:bg-slate-800 dark:border-slate-700 dark:text-slate-300"
                }`}
              >
                {scoreboard.adaptive_ready ? "ADAPTIVE CALIBRATION ACTIVE" : "COLLECTING SAMPLES (<8 TRADES)"}
              </span>
            </div>

            {quarantinedPairs.length > 0 && (
              <div className="rounded border border-amber-200 bg-amber-50 p-2.5 text-xs dark:bg-amber-950/30 dark:border-amber-800">
                <div className="font-mono font-semibold text-amber-800 dark:text-amber-300 flex items-center gap-1.5 mb-1">
                  <AlertTriangle className="w-3.5 h-3.5" />
                  Quarantined Strategy + Regime Pairs (WR &lt; 35% or PF &lt; 0.85)
                </div>
                <div className="flex flex-wrap gap-2">
                  {quarantinedPairs.map((q) => (
                    <span
                      key={`${q.strategy_code}:${q.market_regime}`}
                      className="font-mono text-[11px] px-2 py-0.5 rounded border border-amber-300 bg-white dark:bg-slate-900 dark:border-amber-700 text-amber-900 dark:text-amber-200"
                    >
                      {q.strategy_code} @ {q.market_regime} · WR {q.win_rate_pct}% · PF {q.profit_factor} ({q.trades} trades)
                    </span>
                  ))}
                </div>
              </div>
            )}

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
                      scoreboard.strategies.slice(0, 10).map((s) => (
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
                      <th className="px-2.5 py-2">Calls / WR</th>
                      <th className="px-2.5 py-2">Vetoes / Prec</th>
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
                          <td className="px-2.5 py-1.5">
                            {ag.directional_calls} · {ag.hit_rate_pct}%
                          </td>
                          <td className="px-2.5 py-1.5">
                            {ag.vetoes_issued ?? 0} · {ag.veto_precision_pct ?? 0}%
                          </td>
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

        {deliveryAgents.length > 0 && (
          <div className="terminal-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <Bot className="w-4 h-4 text-emerald-600" />
                <h2 className="text-sm font-semibold text-terminal-text">
                  Equity Delivery AI Agents ({deliveryAgents.length} Specialists)
                </h2>
              </div>
              <Link
                href="/equity-delivery"
                className="text-xs font-semibold text-sky-700 dark:text-sky-400 hover:underline"
              >
                Open Equity Delivery Terminal →
              </Link>
            </div>
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7 gap-3">
              {deliveryAgents.map((ag) => (
                <div
                  key={ag.agent_key}
                  className="rounded-lg border border-terminal-border bg-terminal-bg/60 p-3 space-y-1.5 text-xs"
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="font-semibold text-terminal-text">{ag.name}</span>
                    <span className="rounded px-1.5 py-0.5 text-[10px] font-mono bg-emerald-500/15 text-emerald-700 dark:text-emerald-300">
                      {ag.latest_status}
                    </span>
                  </div>
                  <div className="text-[11px] font-medium text-indigo-600 dark:text-indigo-400">{ag.specialty}</div>
                  <p className="text-[11px] text-terminal-muted">{ag.latest_output?.summary || ag.role_description}</p>
                  <div className="text-[10px] font-mono text-terminal-muted pt-1 border-t border-terminal-border/60 flex justify-between">
                    <span>{ag.model_profile}</span>
                    <span>
                      {ag.latest_symbol
                        ? `${ag.latest_symbol} (${ag.latest_output?.verdict || ag.latest_output?.bias || "-"})`
                        : ag.prompt_version}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
        <MLMetaTelemetryStrip />
      </div>
    </AppShell>
  );
}

function MLMetaTelemetryStrip() {
  const [mlStatus, setMlStatus] = useState<
    Record<string, { model_active?: boolean; oos_roc_auc?: number | null; brier_score?: number | null; sample_count?: number | null }>
  >({});

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    apiRequest<
      Record<string, { model_active?: boolean; oos_roc_auc?: number | null; brier_score?: number | null; sample_count?: number | null }>
    >("/ai/ml/status")
      .then(setMlStatus)
      .catch(() => {});
  }, []);

  const entries = Object.entries(mlStatus);
  if (entries.length === 0) return null;

  return (
    <div className="terminal-card p-4 space-y-2">
      <div className="text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
        Calibrated LightGBM Meta-Models &amp; Walk-Forward Gates
      </div>
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3 text-xs font-mono">
        {entries.map(([key, info]) => (
          <div
            key={key}
            className="rounded border border-terminal-border bg-terminal-bg/60 p-3 flex items-center justify-between gap-2"
          >
            <div>
              <div className="font-semibold text-terminal-text">{key}</div>
              <div className="text-[11px] text-terminal-muted">
                OOS ROC-AUC: {typeof info.oos_roc_auc === "number" ? info.oos_roc_auc.toFixed(3) : "-"} · Brier:{" "}
                {typeof info.brier_score === "number" ? info.brier_score.toFixed(3) : "-"} · Samples:{" "}
                {info.sample_count ?? 0}
              </div>
            </div>
            <span
              className={`px-2 py-0.5 rounded border text-[10px] font-semibold ${
                info.model_active
                  ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                  : "bg-slate-100 border-slate-200 text-slate-600"
              }`}
            >
              {info.model_active ? "ACTIVE" : "STANDBY"}
            </span>
          </div>
        ))}
      </div>
    </div>
  );
}
