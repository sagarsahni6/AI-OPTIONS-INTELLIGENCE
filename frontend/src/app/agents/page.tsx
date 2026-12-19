"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
import {
  AgentScorecardV2,
  KilledAgentBanner,
  formatSkill,
  groundingLabel,
  isKilledAgent,
  skillTone,
  statusTierLabel,
  statusTierTone,
  type AgentScorecardStats,
  type ReliabilityBin,
} from "@/components/agents/AgentScorecardV2";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SectionHeader, SkeletonRows, StaleChip, StatusPill, type PillTone, IconButton } from "@/components/common/ui";
import { useLiveStream } from "@/hooks/useLiveStream";
import { useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { AGENT_INFLUENCE_LABELS, type AgentInfluence, type GateDiagnosticsMeta } from "@/types/v2";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

interface AgentCard {
  id: string;
  agent_key: string;
  name: string;
  role_description: string;
  model_profile: string;
  is_enabled: boolean;
  is_core_locked?: boolean;
  prompt_version?: string;
  hit_rate_pct?: number | null;
  directional_calls?: number;
  winning_calls?: number;
  settled_observations?: number;
  brier_score?: number | null;
  base_rate_pct?: number | null;
  brier_skill?: number | null;
  rolling_200_brier_skill?: number | null;
  reliability_bins?: ReliabilityBin[] | null;
  grounding_failure_rate?: number | null;
  numeric_claims?: number;
  ungrounded_numbers?: number;
  vetoes_issued?: number;
  veto_saves?: number;
  veto_evaluated?: number;
  veto_precision_pct?: number | null;
  veto_precision_status?: string;
  adaptive_weight_multiplier?: number;
  advisory_only?: boolean;
  killed?: boolean;
  status_tier?: string;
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
  gate_diagnostics: GateDiagnosticsMeta;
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
  agents: Array<
    AgentScorecardStats & {
      agent_key: string;
      directional_calls: number;
      winning_calls: number;
      adaptive_weight_multiplier: number;
    }
  >;
  advisory_only_agents?: string[];
  killed_agents?: string[];
  calibration_by_strategy?: Record<string, number>;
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

const LOW_SAMPLE_N = 30;

/**
 * Gate diagnostics as emitted by the pipeline additionally carry consensus
 * bloc accounting (effective independent votes, panel bloc, demoted
 * agents). Read defensively: render when present, omit when absent.
 */
type GateDiagnosticsExt = GateDiagnosticsMeta & {
  effective_independent_votes?: number | null;
  panel_bloc_keys?: string[];
  panel_bloc_effective_votes?: number | null;
  panel_bloc_weight_scale?: number | null;
  killed_agents?: string[];
  advisory_only_agents?: string[];
};

function influenceOf(agent: Pick<AgentCard, "is_enabled" | "advisory_only">): AgentInfluence {
  if (!agent.is_enabled) return "OFF";
  if (agent.advisory_only) return "ADVISORY";
  return "LIVE_INFLUENCING";
}

function influenceTone(influence: AgentInfluence): PillTone {
  switch (influence) {
    case "LIVE_INFLUENCING":
      return "live";
    case "ADVISORY":
      return "warn";
    case "SHADOW":
      return "info";
    default:
      return "neutral";
  }
}

function biasTone(bias: string | undefined): PillTone {
  const b = (bias ?? "").toUpperCase();
  if (b === "BULLISH") return "profit";
  if (b === "BEARISH") return "loss";
  return "neutral";
}

function decisionTone(decision: string): PillTone {
  const dec = decision.toUpperCase();
  if (dec === "CANDIDATE") return "profit";
  if (dec === "REJECT") return "loss";
  return "warn";
}

function guardianTone(action: string | null | undefined): PillTone {
  const act = (action || "HOLD").toUpperCase();
  if (act === "EXIT_INVALIDATED") return "loss";
  if (act === "TIGHTEN_TRAIL" || act === "PARTIAL_SCALE_OUT") return "warn";
  return "profit";
}

function ConfidenceBar({ confidence, bias }: { confidence: number | undefined; bias: string | undefined }) {
  if (confidence === undefined || !Number.isFinite(confidence)) {
    return <span className="text-data text-terminal-muted">No run yet — confidence unavailable</span>;
  }
  const pct = Math.max(0, Math.min(100, confidence));
  return (
    <div className="flex items-center gap-2">
      <div
        role="progressbar"
        aria-label={`Latest confidence ${pct}%`}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct}
        className="h-2 flex-1 rounded bg-terminal-surface border border-terminal-border overflow-hidden"
      >
        <div
          className={`h-full ${biasTone(bias) === "loss" ? "bg-loss-solid" : biasTone(bias) === "profit" ? "bg-profit-solid" : "bg-terminal-muted"}`}
          style={{ width: `${pct}%` }}
        />
      </div>
      <span className="text-data font-mono font-semibold tabular-nums text-terminal-text">{pct}%</span>
    </div>
  );
}

type AgentsTab = "OPTIONS" | "DELIVERY" | "ML";

const TAB_DEFS: Array<{ id: AgentsTab; label: string; influence: string }> = [
  { id: "OPTIONS", label: "Options Agents", influence: "Votes feed CANDIDATE decisions that can be staged for live approval" },
  { id: "DELIVERY", label: "Delivery Agents", influence: "Verdicts feed equity-delivery signals (paper and live CNC after approval)" },
  { id: "ML", label: "ML Meta-Models", influence: "Shadow models are recorded only; promoted adjust quality scores" },
];

export default function AgentsPage() {
  const [agents, setAgents] = useState<AgentCard[] | null>(null);
  const [deliveryAgents, setDeliveryAgents] = useState<DeliveryAgentCard[] | null>(null);
  const [overview, setOverview] = useState<MonitorOverview | null>(null);
  const [scoreboard, setScoreboard] = useState<LearningScoreboard | null>(null);
  const [panelErrors, setPanelErrors] = useState<Record<string, string>>({});
  const [signedIn, setSignedIn] = useState<boolean | null>(null);
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [togglingKey, setTogglingKey] = useState<string | null>(null);
  const [pendingToggleOff, setPendingToggleOff] = useState<AgentCard | null>(null);
  const [guardianRunning, setGuardianRunning] = useState(false);
  const [guardianStatusMsg, setGuardianStatusMsg] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ tone: "info" | "error"; text: string } | null>(null);
  const [activeTab, setActiveTab] = useState<AgentsTab>("OPTIONS");
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);

  const loadAll = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setSignedIn(false);
      return;
    }
    setSignedIn(true);
    const errors: Record<string, string> = {};
    let agentsOk = false;

    try {
      const agList = await apiRequest<AgentCard[]>("/ai/agents");
      setAgents(agList);
      agentsOk = true;
    } catch (e) {
      errors.agents = e instanceof Error ? e.message : "Failed to load AI agents";
    }
    try {
      const ovData = await apiRequest<MonitorOverview>("/ai/monitor/overview");
      setOverview(ovData);
    } catch (e) {
      errors.overview = e instanceof Error ? e.message : "Failed to load gate monitor";
    }
    try {
      const sbData = await apiRequest<LearningScoreboard>("/ai/learning-scoreboard");
      setScoreboard(sbData);
    } catch (e) {
      errors.scoreboard = e instanceof Error ? e.message : "Failed to load learning scoreboard";
    }
    try {
      const delAgRes = await apiRequest<{ agents: DeliveryAgentCard[] }>("/equity-delivery/agents");
      setDeliveryAgents(delAgRes.agents || []);
    } catch (e) {
      errors.delivery = e instanceof Error ? e.message : "Failed to load delivery agents";
    }

    setPanelErrors(errors);
    // Freshness only advances when the core agent list actually refreshed.
    if (agentsOk) setUpdatedAt(Date.now());
  }, []);

  usePolling(loadAll, 30000);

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

  const applyToggle = async (agent: AgentCard) => {
    setTogglingKey(agent.agent_key);
    setNotice(null);
    try {
      await apiRequest(`/ai/agents/${encodeURIComponent(agent.agent_key)}`, {
        method: "PATCH",
        body: JSON.stringify({ is_enabled: !agent.is_enabled }),
      });
      setNotice({
        tone: "info",
        text: agent.is_enabled
          ? `${agent.name} disabled. It no longer votes in consensus or quorum.`
          : `${agent.name} enabled. It now votes in consensus (see its influence label).`,
      });
      await loadAll();
    } catch (e) {
      setNotice({ tone: "error", text: e instanceof Error ? e.message : "Unable to update agent state" });
    } finally {
      setTogglingKey(null);
      setPendingToggleOff(null);
    }
  };

  const handleToggleAgent = (agent: AgentCard) => {
    if (agent.is_core_locked) return;
    // Disabling reduces safety coverage — confirm with facts restated.
    if (agent.is_enabled) setPendingToggleOff(agent);
    else void applyToggle(agent);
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
      setNotice({ tone: "error", text: e instanceof Error ? e.message : "Failed to run Position Guardian" });
    } finally {
      setGuardianRunning(false);
    }
  };

  const quarantinedPairs = overview?.quarantined_pairs || scoreboard?.quarantined_pairs || [];
  // Scoreboard rows carry the full scorecard-v2 fields (rolling skill,
  // reliability bins); agent cards carry a subset. Merge by agent_key,
  // preferring the scoreboard where it reports a value.
  const scoreboardByKey = useMemo(() => {
    const map = new Map<string, NonNullable<LearningScoreboard["agents"]>[number]>();
    for (const row of scoreboard?.agents ?? []) map.set(row.agent_key, row);
    return map;
  }, [scoreboard]);
  const gateThresholds = useMemo(() => {
    const row = overview?.latest_analyses.find(
      (r) => r.gate_diagnostics && (r.gate_diagnostics.min_quorum !== undefined || r.gate_diagnostics.min_agreement_required !== undefined)
    );
    return row?.gate_diagnostics ?? null;
  }, [overview]);

  const onTabKeyDown = (e: React.KeyboardEvent, index: number) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    e.preventDefault();
    const dir = e.key === "ArrowRight" ? 1 : -1;
    const next = (index + dir + TAB_DEFS.length) % TAB_DEFS.length;
    setActiveTab(TAB_DEFS[next].id);
    tabRefs.current[next]?.focus();
  };

  const activeTabDef = TAB_DEFS.find((t) => t.id === activeTab) ?? TAB_DEFS[0];

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <PageHeader
            title="AI Agent Command & Gate Monitor"
            subtitle="Stage-1 parallel entry analysts, independent validation quorum gates, event-triggered Position Guardian, and accuracy calibration"
          />
          <div className="flex flex-wrap items-center gap-2 pt-1">
            <StaleChip updatedAt={updatedAt} staleAfterMs={45000} warnAfterMs={32000} />
            <span
              className={`inline-flex items-center gap-1.5 rounded border px-2.5 py-1 text-data font-mono font-semibold ${
                wsConnected
                  ? "border-profit-border bg-profit-bg text-profit"
                  : "border-terminal-border bg-terminal-surface text-terminal-muted"
              }`}
            >
              <Activity className="w-3.5 h-3.5" aria-hidden="true" />
              {wsConnected ? "LIVE STREAM" : "POLLING 30s"}
            </span>
            <Button variant="outline" onClick={() => void loadAll()}>
              <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
              Refresh
            </Button>
            <Button variant="primary" busy={guardianRunning} busyLabel="Running Guardian…" onClick={() => void handleRunGuardian()}>
              <Shield className="w-3.5 h-3.5" aria-hidden="true" />
              Run Guardian Check
            </Button>
          </div>
        </div>

        {signedIn === null && (
          <div className="terminal-card p-4">
            <SkeletonRows rows={6} />
          </div>
        )}

        {signedIn === false && (
          <EmptyState
            icon={Bot}
            title="Sign in to monitor the AI agents"
            description="Agent cards, gate diagnostics and the learning scoreboard need a signed-in session."
            action={
              <Link
                href="/login?next=/agents"
                className="inline-flex items-center min-h-[40px] px-3.5 rounded-md bg-info-solid hover:bg-info-solid-hover text-white text-xs font-semibold"
              >
                Sign in
              </Link>
            }
          />
        )}

        {notice && <NoticeBanner message={notice.text} tone={notice.tone} />}
        {guardianStatusMsg && <NoticeBanner message={guardianStatusMsg} tone="info" />}

        {signedIn && (
          <>
            <div>
              <div
                role="tablist"
                aria-label="Agent systems"
                className="flex flex-wrap gap-1 rounded-lg border border-terminal-border bg-terminal-surface p-1"
              >
                {TAB_DEFS.map((tab, i) => (
                  <Button variant="tab" className={`flex-1 `} key={tab.id} ref={(el) => {
                      tabRefs.current[i] = el;
                    }} role="tab" id={`agents-tab-${tab.id.toLowerCase()}`} aria-selected={activeTab === tab.id} aria-controls={`agents-panel-${tab.id.toLowerCase()}`} tabIndex={activeTab === tab.id ? 0 : -1} onClick={() => setActiveTab(tab.id)} onKeyDown={(e) => onTabKeyDown(e, i)}>
                    {tab.label}
                  </Button>
                ))}
              </div>
              <p className="mt-1.5 text-xs text-terminal-muted" aria-live="polite">
                Influence of this section: <span className="font-medium text-terminal-secondary">{activeTabDef.influence}</span>
              </p>
            </div>

            {activeTab === "OPTIONS" && (
              <div role="tabpanel" id="agents-panel-options" aria-labelledby="agents-tab-options" className="space-y-4">
                {panelErrors.overview && !overview && (
                  <PanelError message={`Gate monitor unavailable: ${panelErrors.overview}`} onRetry={() => void loadAll()} />
                )}
                {!overview && !panelErrors.overview && (
                  <div className="terminal-card p-4">
                    <SkeletonRows rows={4} />
                  </div>
                )}
                {overview && (
                  <div className="grid grid-cols-1 xl:grid-cols-3 gap-4">
                    <div className="xl:col-span-2 terminal-card p-4 space-y-3">
                      <SectionHeader
                        title={`Live Gate & Consensus Matrix (${overview.latest_analyses.length} Instruments)`}
                        actions={
                          <span className="text-data font-mono text-terminal-muted">
                            {gateThresholds
                              ? `Quorum ≥ ${gateThresholds.min_quorum ?? "—"}/${gateThresholds.primary_count ?? "—"} agents · Agreement ≥ ${gateThresholds.min_agreement_required ?? "—"}% (from API)`
                              : "Gate thresholds: Unavailable from API"}
                          </span>
                        }
                      />
                      {panelErrors.overview && (
                        <div role="alert" className="text-xs text-loss">
                          Refresh failed: {panelErrors.overview} (showing previous values)
                        </div>
                      )}
                      {overview.latest_analyses.length === 0 ? (
                        <EmptyState
                          title="No gate telemetry yet"
                          description="Run a Multi-Agent Scan on the AI Scanner to populate consensus and quorum gate telemetry."
                          action={
                            <Link href="/ai-scanner" className="text-xs font-semibold text-info hover:underline">
                              Open AI Scanner →
                            </Link>
                          }
                        />
                      ) : (
                        <div className="overflow-x-auto rounded border border-terminal-border">
                          <Table caption="Latest gate and consensus results per instrument, including full block reasons." className="min-w-[640px]">
                            
                            <TableHead>
                              <Tr>
                                <Th scope="col" className="">Symbol</Th>
                                <Th scope="col" className="">Decision</Th>
                                <Th scope="col" className="">Regime / Bias</Th>
                                <Th scope="col" className="">Quorum / Agreement</Th>
                                <Th scope="col" className="">Gate Notes (full)</Th>
                              </Tr>
                            </TableHead>
                            <tbody className="divide-y divide-terminal-border">
                              {overview.latest_analyses.map((row) => {
                                const gd = (row.gate_diagnostics || {}) as GateDiagnosticsExt;
                                const blocKeys = gd.panel_bloc_keys ?? [];
                                const blocks = [
                                  ...(gd.hard_blockers ?? []),
                                  ...(gd.block_reasons ?? []),
                                ];
                                return (
                                  <Tr key={row.id}>
                                    <Th scope="row" className="font-semibold text-terminal-text text-left">
                                      {row.instrument}
                                    </Th>
                                    <Td className="">
                                      <StatusPill tone={decisionTone(row.decision)}>
                                        {row.decision} ({row.confidence}%)
                                      </StatusPill>
                                    </Td>
                                    <Td className="text-terminal-secondary">
                                      {row.market_regime} · {row.bias}
                                    </Td>
                                    <Td className="">
                                      <div>
                                        Quorum:{" "}
                                        {gd.quorum_pct !== undefined
                                          ? `${gd.quorum_pct}% (${gd.non_degraded_count ?? "—"}/${gd.primary_count ?? "—"}, need ≥${gd.min_quorum ?? "—"})`
                                          : "Unavailable"}
                                        {gd.quorum_ok !== undefined && (
                                          <span className={gd.quorum_ok ? "text-profit font-semibold" : "text-loss font-semibold"}>
                                            {gd.quorum_ok ? " ✓ pass" : " ✗ fail"}
                                          </span>
                                        )}
                                      </div>
                                      <div>
                                        Agreement:{" "}
                                        {gd.agreement_pct !== undefined
                                          ? `${gd.agreement_pct}% (need ≥${gd.min_agreement_required ?? "—"}%)`
                                          : "Unavailable"}
                                        {gd.consensus_strong !== undefined && (
                                          <span className={gd.consensus_strong ? "text-profit font-semibold" : "text-loss font-semibold"}>
                                            {gd.consensus_strong ? " ✓ pass" : " ✗ fail"}
                                          </span>
                                        )}
                                      </div>
                                      {typeof gd.effective_independent_votes === "number" && (
                                        <div>
                                          Effective independent votes:{" "}
                                          <span className="font-semibold text-terminal-text">
                                            {gd.effective_independent_votes}
                                          </span>
                                          {gd.primary_count !== undefined &&
                                          gd.effective_independent_votes < gd.primary_count
                                            ? ` of ${gd.primary_count} agents (correlated votes discounted)`
                                            : gd.primary_count !== undefined
                                              ? ` of ${gd.primary_count} agents`
                                              : ""}
                                        </div>
                                      )}
                                      {blocKeys.length > 0 && (
                                        <div className="text-warn">
                                          Panel bloc: {blocKeys.length} correlated agents (
                                          {blocKeys.join(", ")}) counted as{" "}
                                          {gd.panel_bloc_effective_votes ?? "—"} vote(s) — bloc-capped
                                          {typeof gd.panel_bloc_weight_scale === "number" &&
                                          gd.panel_bloc_weight_scale < 1
                                            ? ` (weight ×${gd.panel_bloc_weight_scale})`
                                            : ""}
                                        </div>
                                      )}
                                      {gd.killed_agents && gd.killed_agents.length > 0 && (
                                        <div className="text-loss">
                                          Killed agents excluded from consensus: {gd.killed_agents.join(", ")}
                                        </div>
                                      )}
                                      {gd.advisory_only_agents && gd.advisory_only_agents.length > 0 && (
                                        <div className="text-warn">
                                          Advisory-only (reduced weight): {gd.advisory_only_agents.join(", ")}
                                        </div>
                                      )}
                                      {gd.missing_mandatory && gd.missing_mandatory.length > 0 && (
                                        <div className="text-loss">Missing mandatory: {gd.missing_mandatory.join(", ")}</div>
                                      )}
                                    </Td>
                                    <Td className="text-data font-sans text-terminal-secondary align-top">
                                      {blocks.length > 0 ? (
                                        <ul className="list-disc pl-4 space-y-0.5">
                                          {blocks.map((b, i) => (
                                            <li key={i} className="break-words">{b}</li>
                                          ))}
                                        </ul>
                                      ) : row.risk_flags.length > 0 ? (
                                        <ul className="list-disc pl-4 space-y-0.5">
                                          {row.risk_flags.map((f, i) => (
                                            <li key={i} className="break-words">{f}</li>
                                          ))}
                                        </ul>
                                      ) : (
                                        "All gates passed"
                                      )}
                                    </Td>
                                  </Tr>
                                );
                              })}
                            </tbody>
                          </Table>
                        </div>
                      )}
                    </div>

                    <div className="terminal-card p-4 space-y-3">
                      <SectionHeader
                        title={
                          <span className="inline-flex items-center gap-1.5">
                            <ShieldAlert className="w-4 h-4 text-info" aria-hidden="true" />
                            Active Position Guardian
                          </span>
                        }
                        actions={
                          <span className="text-xs font-mono font-semibold text-terminal-text tabular-nums">
                            MTM {formatInr(overview.open_positions_summary.net_unrealized_pnl_inr, 2, { signed: true })}
                          </span>
                        }
                      />
                      <div className="grid grid-cols-3 gap-2 text-center text-data font-mono">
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
                            <StatusPill tone={guardianTone(overview.latest_guardian.output_payload?.guardian_action)}>
                              {overview.latest_guardian.output_payload?.guardian_action || "HOLD"}
                            </StatusPill>
                          </div>
                          <div className="text-terminal-secondary leading-relaxed">
                            {overview.latest_guardian.output_payload?.summary || "No guardian commentary recorded yet."}
                          </div>
                        </div>
                      ) : (
                        <div className="rounded border border-dashed border-terminal-border p-3 text-xs text-terminal-muted">
                          Event-triggered on open positions during thesis drift, VWAP loss, or ≥45% SL drawdown. Zero extra LLM calls when book is flat.
                        </div>
                      )}

                      {overview.open_positions_summary.baskets.length > 0 && (
                        <div className="space-y-1.5 max-h-40 overflow-y-auto">
                          {overview.open_positions_summary.baskets.slice(0, 4).map((b) => (
                            <div
                              key={b.group_key}
                              className="flex items-center justify-between gap-2 rounded border border-terminal-border px-2.5 py-1.5 text-data font-mono"
                            >
                              <span className="font-semibold break-words">
                                [{b.mode}] {b.underlying} · {b.strategy_code}
                              </span>
                              <span className={b.net_mtm_inr >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
                                {formatInr(b.net_mtm_inr, 2, { signed: true })}
                              </span>
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  </div>
                )}

                {panelErrors.agents && !agents && (
                  <PanelError message={`Agent cards unavailable: ${panelErrors.agents}`} onRetry={() => void loadAll()} />
                )}
                {!agents && !panelErrors.agents && (
                  <div className="terminal-card p-4">
                    <SkeletonRows rows={6} />
                  </div>
                )}
                {agents && agents.length === 0 && (
                  <EmptyState icon={Bot} title="No AI agents reported" description="The backend returned an empty agent list." />
                )}
                {agents && agents.length > 0 && (
                  <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
                    {agents.map((a) => {
                      const isOpen = Boolean(expanded[a.agent_key]);
                      const detailsId = `agent-details-${a.agent_key}`;
                      const calls = a.directional_calls ?? 0;
                      const mult = a.adaptive_weight_multiplier ?? 1.0;
                      const influence = influenceOf(a);
                      const lowSample = calls < LOW_SAMPLE_N;
                      const confidence = a.latest_output?.confidence;
                      const bias = a.latest_output?.bias;
                      const sbRow = scoreboardByKey.get(a.agent_key);
                      const stats: AgentScorecardStats = {
                        hit_rate_pct: sbRow?.hit_rate_pct ?? a.hit_rate_pct ?? null,
                        directional_calls: sbRow?.directional_calls ?? a.directional_calls ?? null,
                        settled_observations: sbRow?.settled_observations ?? a.settled_observations ?? null,
                        brier_score: sbRow?.brier_score ?? a.brier_score ?? null,
                        base_rate_pct: sbRow?.base_rate_pct ?? a.base_rate_pct ?? null,
                        brier_skill: sbRow?.brier_skill ?? a.brier_skill ?? null,
                        rolling_200_brier_skill:
                          sbRow?.rolling_200_brier_skill ?? a.rolling_200_brier_skill ?? null,
                        reliability_bins: sbRow?.reliability_bins ?? a.reliability_bins ?? null,
                        grounding_failure_rate:
                          sbRow?.grounding_failure_rate ?? a.grounding_failure_rate ?? null,
                        numeric_claims: sbRow?.numeric_claims ?? a.numeric_claims ?? null,
                        ungrounded_numbers: sbRow?.ungrounded_numbers ?? a.ungrounded_numbers ?? null,
                        vetoes_issued: sbRow?.vetoes_issued ?? a.vetoes_issued ?? null,
                        veto_saves: sbRow?.veto_saves ?? a.veto_saves ?? null,
                        veto_evaluated: sbRow?.veto_evaluated ?? a.veto_evaluated ?? null,
                        veto_precision_pct: sbRow?.veto_precision_pct ?? a.veto_precision_pct ?? null,
                        veto_precision_status:
                          sbRow?.veto_precision_status ?? a.veto_precision_status ?? null,
                        adaptive_weight_multiplier:
                          sbRow?.adaptive_weight_multiplier ?? a.adaptive_weight_multiplier ?? null,
                        advisory_only: sbRow?.advisory_only ?? a.advisory_only ?? null,
                        killed: sbRow?.killed ?? a.killed ?? null,
                        status_tier: sbRow?.status_tier ?? a.status_tier ?? null,
                        min_observations_required: sbRow?.min_observations_required ?? null,
                      };
                      const killed = isKilledAgent(stats, scoreboard?.killed_agents, a.agent_key);

                      return (
                        <div
                          key={a.agent_key}
                          className={`terminal-card p-4 ${killed ? "border-loss-border" : ""}`}
                        >
                          {killed && (
                            <div className="mb-2.5">
                              <KilledAgentBanner stats={stats} />
                            </div>
                          )}
                          <div className={`space-y-2.5 ${killed ? "opacity-70" : ""}`}>
                          <div className="flex items-start justify-between gap-2">
                            <div>
                              <div className="flex flex-wrap items-center gap-1.5">
                                <span className="text-sm font-semibold text-terminal-text">{a.name}</span>
                                <span className="text-meta font-mono px-1.5 py-0.5 rounded bg-terminal-bg border border-terminal-border text-terminal-muted">
                                  {a.prompt_version || "v1"}
                                </span>
                              </div>
                              <div className="text-data font-mono font-medium text-info">
                                {a.agent_key} · {a.model_profile}
                              </div>
                            </div>
                            <div className="flex flex-col items-end gap-1.5">
                              <StatusPill tone={a.is_enabled ? "neutral" : "warn"}>
                                {a.is_enabled ? a.latest_status : "DISABLED"}
                              </StatusPill>
                              {a.is_core_locked ? (
                                <StatusPill tone="warn">
                                  <Lock className="w-3 h-3" aria-hidden="true" />
                                  CORE — always on
                                </StatusPill>
                              ) : (
                                <Button variant="toggle" size="sm" pressed={a.is_enabled} aria-label={`${a.name} ${a.is_enabled ? "enabled. Press to disable" : "disabled. Press to enable"}`} onClick={() => handleToggleAgent(a)} busy={togglingKey === a.agent_key} busyLabel="…" className="font-mono">
                                  <Power className="w-3.5 h-3.5" aria-hidden="true" />
                                  {a.is_enabled ? "ON" : "OFF"}
                                </Button>
                              )}
                            </div>
                          </div>

                          <div className="flex flex-wrap items-center gap-1.5">
                            {killed ? (
                              <StatusPill tone="loss">Killed — weight ×0, no vote</StatusPill>
                            ) : (
                              <StatusPill tone={influenceTone(influence)}>
                                {AGENT_INFLUENCE_LABELS[influence]}
                                {influence === "ADVISORY" ? ` (weight ×${mult})` : ""}
                              </StatusPill>
                            )}
                            {stats.status_tier && (
                              <StatusPill tone={statusTierTone(stats.status_tier)}>
                                Tier: {statusTierLabel(stats.status_tier)}
                              </StatusPill>
                            )}
                            {bias && <StatusPill tone={biasTone(bias)}>Bias: {bias}</StatusPill>}
                          </div>

                          <ConfidenceBar confidence={confidence} bias={bias} />
                          <div className="text-data font-mono tabular-nums text-terminal-secondary">
                            Calibration:{" "}
                            {confidence !== undefined && Number.isFinite(confidence)
                              ? `${confidence}% conf`
                              : "conf unavailable"}{" "}
                            ·{" "}
                            <span className={lowSample ? "text-terminal-muted" : ""}>
                              {calls > 0 ? `${a.hit_rate_pct ?? "—"}% hit (n=${calls})` : "hit rate unavailable (n=0)"}
                            </span>
                            {lowSample && calls > 0 && <span className="text-warn"> · low sample (&lt;{LOW_SAMPLE_N})</span>}
                          </div>

                          <p className="text-xs text-terminal-muted leading-relaxed">{a.role_description}</p>

                          <div className="flex flex-wrap items-center gap-1.5 text-data font-mono tabular-nums">
                            <span className={`px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg ${lowSample ? "text-terminal-muted" : "text-terminal-secondary"}`}>
                              Hit rate: {calls > 0 ? `${a.hit_rate_pct ?? "—"}%` : "—"} (n={calls})
                            </span>
                            <span className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary">
                              Weight ×{mult}
                            </span>
                          </div>

                          <AgentScorecardV2 stats={stats} />

                          <div className="grid grid-cols-2 gap-2 text-data font-mono border-t border-terminal-border pt-2.5 tabular-nums">
                            <div>
                              <span className="text-terminal-muted">Model: </span>
                              <span className="text-terminal-text font-medium break-words block">
                                {a.latest_model_id || "Unavailable"}
                              </span>
                            </div>
                            <div>
                              <span className="text-terminal-muted">Latency / Validation: </span>
                              <span className="text-terminal-text font-medium block">
                                {a.latest_latency_ms ?? "—"}ms · {a.latest_validation || "—"}
                              </span>
                            </div>
                            <div>
                              <span className="text-terminal-muted">Tokens / Cost: </span>
                              <span className="text-terminal-text font-medium block">
                                {formatNumber(a.latest_tokens ?? 0, 0)} tok · ${a.latest_cost_usd ?? "0.0000"}
                              </span>
                            </div>
                            <div>
                              <span className="text-terminal-muted">Input Timestamp: </span>
                              <span className="text-terminal-text font-medium break-words block">
                                {a.latest_input_data_ts ? a.latest_input_data_ts.slice(0, 19) : "—"}
                              </span>
                            </div>
                          </div>

                          {a.latest_error && (
                            <div role="alert" className="rounded border border-loss-border bg-loss-bg px-2 py-1 text-data font-mono text-loss break-words">
                              Error: {a.latest_error}
                            </div>
                          )}

                          {a.latest_output?.summary && (
                            <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-xs text-terminal-secondary space-y-1.5">
                              <div className="flex items-start justify-between gap-2">
                                <span className="leading-relaxed">{a.latest_output.summary}</span>
                                <Button variant="ghost" className="shrink-0 text-data font-mono" aria-expanded={isOpen} aria-controls={detailsId} onClick={() =>
                                    setExpanded((prev) => ({ ...prev, [a.agent_key]: !prev[a.agent_key] }))
                                  }>
                                  {isOpen ? (
                                    <>
                                      Hide <ChevronUp className="w-3.5 h-3.5" aria-hidden="true" />
                                    </>
                                  ) : (
                                    <>
                                      Details <ChevronDown className="w-3.5 h-3.5" aria-hidden="true" />
                                    </>
                                  )}
                                </Button>
                              </div>

                              {a.latest_output.validation_verdict && (
                                <div className="text-data font-mono font-semibold text-warn">
                                  Verdict: {a.latest_output.validation_verdict}
                                </div>
                              )}
                              {a.latest_output.guardian_action && (
                                <div className="text-data font-mono font-semibold text-info">
                                  Guardian Action: {a.latest_output.guardian_action}
                                </div>
                              )}

                              {isOpen && (
                                <div id={detailsId} className="border-t border-terminal-border pt-2 space-y-1 text-data">
                                  {a.latest_output.key_observations && a.latest_output.key_observations.length > 0 && (
                                    <div>
                                      <div className="font-mono font-semibold text-terminal-muted">Observations</div>
                                      <ul className="list-disc pl-4 space-y-0.5">
                                        {a.latest_output.key_observations.map((obs, idx) => (
                                          <li key={idx} className="break-words">{obs}</li>
                                        ))}
                                      </ul>
                                    </div>
                                  )}
                                  {a.latest_output.warnings && a.latest_output.warnings.length > 0 && (
                                    <div className="text-warn">
                                      <div className="font-mono font-semibold">Warnings</div>
                                      <ul className="list-disc pl-4 space-y-0.5">
                                        {a.latest_output.warnings.map((w, idx) => (
                                          <li key={idx} className="break-words">{w}</li>
                                        ))}
                                      </ul>
                                    </div>
                                  )}
                                </div>
                              )}
                            </div>
                          )}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                )}

                {panelErrors.scoreboard && !scoreboard && (
                  <PanelError message={`Learning scoreboard unavailable: ${panelErrors.scoreboard}`} onRetry={() => void loadAll()} />
                )}
                {!scoreboard && !panelErrors.scoreboard && (
                  <div className="terminal-card p-4">
                    <SkeletonRows rows={4} />
                  </div>
                )}
                {scoreboard && (
                  <div className="terminal-card p-4 space-y-3">
                    <SectionHeader
                      title={`Closed-Loop Attribution & Self-Learning Scoreboard (${scoreboard.lookback_days}d · n=${scoreboard.sample_trades} logical baskets/trades)`}
                      actions={
                        <StatusPill tone={scoreboard.adaptive_ready ? "profit" : "neutral"}>
                          {scoreboard.adaptive_ready ? "ADAPTIVE CALIBRATION ACTIVE" : "COLLECTING SAMPLES (<8 TRADES)"}
                        </StatusPill>
                      }
                    />
                    <p className="text-data text-terminal-muted">
                      Statistics with n &lt; {LOW_SAMPLE_N} are greyed — treat them as indicative only.
                      Brier skill &gt; 0 beats the base-rate forecast; an agent whose rolling-200
                      Brier skill falls to ≤ 0 is killed (weight ×0, excluded from consensus).
                    </p>

                    {scoreboard.killed_agents && scoreboard.killed_agents.length > 0 && (
                      <div
                        role="alert"
                        className="rounded border border-loss-border bg-loss-bg p-2.5 text-xs"
                      >
                        <div className="font-mono font-semibold text-loss mb-1">
                          Killed agents — rolling-200 Brier skill ≤ 0 (weight ×0, no vote)
                        </div>
                        <div className="flex flex-wrap gap-2">
                          {scoreboard.killed_agents.map((k) => (
                            <span
                              key={k}
                              className="font-mono text-data px-2 py-0.5 rounded border border-loss-border bg-terminal-panel text-terminal-text"
                            >
                              {k}
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    {quarantinedPairs.length > 0 && (
                      <div className="rounded border border-warn-border bg-warn-bg p-2.5 text-xs">
                        <div className="font-mono font-semibold text-warn flex items-center gap-1.5 mb-1">
                          <AlertTriangle className="w-3.5 h-3.5" aria-hidden="true" />
                          Quarantined Strategy + Regime Pairs (WR &lt; 35% or PF &lt; 0.85)
                        </div>
                        <div className="flex flex-wrap gap-2">
                          {quarantinedPairs.map((q) => (
                            <span
                              key={`${q.strategy_code}:${q.market_regime}`}
                              className="font-mono text-data px-2 py-0.5 rounded border border-warn-border bg-terminal-panel text-terminal-text tabular-nums"
                            >
                              {q.strategy_code} @ {q.market_regime} · WR {q.win_rate_pct}% · PF {q.profit_factor} (n={q.trades})
                            </span>
                          ))}
                        </div>
                      </div>
                    )}

                    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 text-xs font-mono tabular-nums">
                      <div className="overflow-x-auto rounded border border-terminal-border">
                        <Table caption="Strategy scoreboard with sample sizes" className="min-w-[420px]">
                          
                          <TableHead>
                            <Tr>
                              <Th scope="col" className="">Strategy</Th>
                              <Th scope="col" className="">Win rate (n)</Th>
                              <Th scope="col" className="">PF / Net</Th>
                              <Th scope="col" className="">Calib Pts</Th>
                            </Tr>
                          </TableHead>
                          <tbody className="divide-y divide-terminal-border">
                            {scoreboard.strategies.length === 0 ? (
                              <Tr>
                                <Td colSpan={4} className="text-center text-terminal-muted font-sans">
                                  No closed journal trades in window yet.
                                </Td>
                              </Tr>
                            ) : (
                              scoreboard.strategies.slice(0, 10).map((s) => {
                                const calPts =
                                  s.calibration_pts ??
                                  scoreboard.calibration_by_strategy?.[s.strategy_code];
                                return (
                                <Tr key={s.strategy_code} className={s.trades < LOW_SAMPLE_N ? "text-terminal-muted" : ""}>
                                  <Th scope="row" className="font-semibold text-left">{s.strategy_code}</Th>
                                  <Td className="">
                                    {s.win_rate_pct}% (n={s.trades})
                                  </Td>
                                  <Td className="">
                                    {s.profit_factor} · {formatInr(s.net_pnl_inr, 0, { signed: true })}
                                  </Td>
                                  <Td className="">
                                    {calPts === undefined || calPts === null
                                      ? "Unavailable"
                                      : calPts >= 0
                                        ? `+${calPts}`
                                        : calPts}
                                  </Td>
                                </Tr>
                                );
                              })
                            )}
                          </tbody>
                        </Table>
                      </div>
                      <div className="overflow-x-auto rounded border border-terminal-border">
                        <Table caption="Agent scoreboard v2: hit rate, Brier skill vs base rate, rolling-200 skill, grounding failure rate, veto precision and influence" className="min-w-[760px]">
                          <TableHead>
                            <Tr>
                              <Th scope="col" className="">AI Agent</Th>
                              <Th scope="col" className="">Hit rate (n)</Th>
                              <Th scope="col" className="">Brier skill</Th>
                              <Th scope="col" className="">Rolling-200</Th>
                              <Th scope="col" className="">Grounding failures</Th>
                              <Th scope="col" className="">Veto precision</Th>
                              <Th scope="col" className="">Weight ×</Th>
                              <Th scope="col" className="">Tier / Influence</Th>
                            </Tr>
                          </TableHead>
                          <tbody className="divide-y divide-terminal-border">
                            {scoreboard.agents.length === 0 ? (
                              <Tr>
                                <Td colSpan={8} className="text-center text-terminal-muted font-sans">
                                  Collecting matched AI call outcomes.
                                </Td>
                              </Tr>
                            ) : (
                              scoreboard.agents.map((ag) => {
                                const card = agents?.find((c) => c.agent_key === ag.agent_key);
                                const influence: AgentInfluence = card
                                  ? influenceOf(card)
                                  : ag.advisory_only
                                    ? "ADVISORY"
                                    : "LIVE_INFLUENCING";
                                const killed = isKilledAgent(ag, scoreboard.killed_agents, ag.agent_key);
                                const vetoStatus = (ag.veto_precision_status ?? "").toUpperCase();
                                const grounding = groundingLabel(ag);
                                return (
                                  <Tr
                                    key={ag.agent_key}
                                    className={`${ag.directional_calls < LOW_SAMPLE_N ? "text-terminal-muted" : ""} ${killed ? "opacity-70" : ""}`}
                                  >
                                    <Th scope="row" className="font-semibold text-left">
                                      {ag.agent_key}
                                      {killed && (
                                        <span className="block text-data font-semibold text-loss">
                                          KILLED — Brier skill ≤ 0
                                        </span>
                                      )}
                                    </Th>
                                    <Td className="">
                                      {ag.hit_rate_pct ?? "—"}% (n={ag.directional_calls})
                                    </Td>
                                    <Td className={`font-semibold ${skillTone(ag.brier_skill)}`}>
                                      {formatSkill(ag.brier_skill)}
                                    </Td>
                                    <Td className={`font-semibold ${skillTone(ag.rolling_200_brier_skill)}`}>
                                      {ag.rolling_200_brier_skill === null ||
                                      ag.rolling_200_brier_skill === undefined
                                        ? `Unavailable (n=${ag.settled_observations ?? 0}/200)`
                                        : formatSkill(ag.rolling_200_brier_skill)}
                                    </Td>
                                    <Td className={`${grounding.toneClass}`}>
                                      {grounding.text.replace("Grounding failures: ", "").replace("Grounding: ", "")}
                                    </Td>
                                    <Td className="">
                                      {vetoStatus === "AVAILABLE" && ag.veto_precision_pct !== null && ag.veto_precision_pct !== undefined
                                        ? `${ag.veto_precision_pct}% (n=${ag.veto_evaluated ?? ag.vetoes_issued ?? 0} evaluated)`
                                        : vetoStatus === "NO_VETOES"
                                          ? "No vetoes issued"
                                          : "Unavailable"}
                                    </Td>
                                    <Td className="">{ag.adaptive_weight_multiplier}x</Td>
                                    <Td className="">
                                      <span className="flex flex-wrap gap-1">
                                        {ag.status_tier && (
                                          <StatusPill tone={statusTierTone(ag.status_tier)}>
                                            {statusTierLabel(ag.status_tier)}
                                          </StatusPill>
                                        )}
                                        {killed ? (
                                          <StatusPill tone="loss">Killed — no vote</StatusPill>
                                        ) : (
                                          <StatusPill tone={influenceTone(influence)}>
                                            {AGENT_INFLUENCE_LABELS[influence]}
                                          </StatusPill>
                                        )}
                                      </span>
                                    </Td>
                                  </Tr>
                                );
                              })
                            )}
                          </tbody>
                        </Table>
                      </div>
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTab === "DELIVERY" && (
              <div role="tabpanel" id="agents-panel-delivery" aria-labelledby="agents-tab-delivery" className="space-y-4">
                {panelErrors.delivery && !deliveryAgents && (
                  <PanelError message={`Delivery agents unavailable: ${panelErrors.delivery}`} onRetry={() => void loadAll()} />
                )}
                {!deliveryAgents && !panelErrors.delivery && (
                  <div className="terminal-card p-4">
                    <SkeletonRows rows={4} />
                  </div>
                )}
                {deliveryAgents && deliveryAgents.length === 0 && (
                  <EmptyState icon={Bot} title="No delivery agents reported" description="The equity-delivery service returned an empty agent list." />
                )}
                {deliveryAgents && deliveryAgents.length > 0 && (
                  <div className="terminal-card p-4 space-y-3">
                    <SectionHeader
                      title={
                        <span className="inline-flex items-center gap-2">
                          <Bot className="w-4 h-4 text-profit" aria-hidden="true" />
                          Equity Delivery AI Agents ({deliveryAgents.length} Specialists)
                        </span>
                      }
                      actions={
                        <Link href="/equity-delivery" className="text-xs font-semibold text-info hover:underline">
                          Open Equity Delivery Terminal →
                        </Link>
                      }
                    />
                    <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-3">
                      {deliveryAgents.map((ag) => (
                        <div
                          key={ag.agent_key}
                          className="rounded-lg border border-terminal-border bg-terminal-bg/60 p-3 space-y-2 text-xs"
                        >
                          <div className="flex items-center justify-between gap-1">
                            <span className="font-semibold text-terminal-text">{ag.name}</span>
                            <StatusPill tone="profit">{ag.latest_status}</StatusPill>
                          </div>
                          <div className="flex flex-wrap gap-1.5">
                            <StatusPill tone="live">Live-influencing</StatusPill>
                            {ag.latest_output?.bias && (
                              <StatusPill tone={biasTone(ag.latest_output.bias)}>Bias: {ag.latest_output.bias}</StatusPill>
                            )}
                            {ag.latest_output?.verdict && <StatusPill tone="info">{ag.latest_output.verdict}</StatusPill>}
                          </div>
                          <ConfidenceBar confidence={ag.latest_output?.confidence} bias={ag.latest_output?.bias} />
                          <div className="text-data font-medium text-violet">{ag.specialty}</div>
                          <p className="text-data text-terminal-muted break-words">{ag.latest_output?.summary || ag.role_description}</p>
                          <div className="text-data font-mono text-terminal-muted pt-1 border-t border-terminal-border/60 flex flex-wrap justify-between gap-1">
                            <span>{ag.model_profile}</span>
                            <span>
                              {ag.latest_symbol
                                ? `${ag.latest_symbol} (${ag.latest_output?.verdict || ag.latest_output?.bias || "—"})`
                                : ag.prompt_version}
                            </span>
                          </div>
                          <div className="text-data font-mono text-terminal-muted">
                            {ag.latest_used_nim ? "NIM" : "Deterministic"} · Latency {ag.latest_latency_ms ?? "—"}ms ·{" "}
                            {ag.latest_model_id || "Model unavailable"}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}

            {activeTab === "ML" && (
              <div role="tabpanel" id="agents-panel-ml" aria-labelledby="agents-tab-ml" className="space-y-4">
                <MLMetaTelemetryStrip />
              </div>
            )}
          </>
        )}
      </div>

      <ConfirmAction
        open={pendingToggleOff !== null}
        title={pendingToggleOff ? `Disable ${pendingToggleOff.name}?` : "Disable agent?"}
        tone="danger"
        confirmLabel="Disable agent"
        busy={togglingKey !== null}
        requireCheckboxLabel="I understand this agent will stop voting and quorum coverage drop."
        body={
          pendingToggleOff ? (
            <div className="space-y-2">
              <p>
                <strong>{pendingToggleOff.name}</strong> ({pendingToggleOff.agent_key}) currently{" "}
                {AGENT_INFLUENCE_LABELS[influenceOf(pendingToggleOff)].toLowerCase()} with weight ×
                {pendingToggleOff.adaptive_weight_multiplier ?? 1}.
              </p>
              <p>
                Disabling removes its vote from consensus and quorum. Mandatory safety agents
                (strategy, risk, independent validation) are core-locked and cannot be disabled here;
                disabling any other agent still reduces the evidence behind CANDIDATE decisions.
              </p>
              <p className="font-mono">
                Hit rate: {pendingToggleOff.hit_rate_pct ?? "—"}% (n={pendingToggleOff.directional_calls ?? 0}) ·
                Latest status: {pendingToggleOff.latest_status}
              </p>
            </div>
          ) : null
        }
        onConfirm={() => {
          if (pendingToggleOff) void applyToggle(pendingToggleOff);
        }}
        onCancel={() => setPendingToggleOff(null)}
      />
    </AppShell>
  );
}

interface MlModelMeta {
  artifact?: string;
  version?: string;
  model_version?: string;
  status?: string;
  promoted?: boolean;
  shadow_only?: boolean;
  promotion_gate_passed?: boolean;
  promotion_blockers?: string[];
  checksum_verified?: boolean;
  oos_roc_auc?: number | null;
  brier_score?: number | null;
  sample_count?: number | null;
  trained_at?: string | null;
  training_window?: string | null;
  data_window?: string | null;
  model_active?: boolean;
}

interface MlStatusResponse {
  ml_meta_filter_enabled?: boolean;
  options_meta_model?: MlModelMeta;
  delivery_meta_model?: MlModelMeta;
}

function MlModelCard({ title, meta }: { title: string; meta: MlModelMeta | undefined }) {
  if (!meta) {
    return (
      <div className="rounded border border-terminal-border bg-terminal-bg/60 p-3 text-xs">
        <div className="font-semibold text-terminal-text">{title}</div>
        <div className="text-terminal-muted mt-1">Model provenance: Unavailable from API.</div>
      </div>
    );
  }
  const version = meta.version ?? meta.model_version;
  const window = meta.training_window ?? meta.data_window ?? meta.trained_at;
  const shadow = meta.shadow_only === true || (meta.promoted === false && meta.model_active !== true);
  const n = meta.sample_count ?? null;
  return (
    <div className="rounded border border-terminal-border bg-terminal-bg/60 p-3 space-y-2 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="font-semibold text-terminal-text">{title}</div>
        <StatusPill tone={shadow ? "info" : "profit"}>
          {shadow ? AGENT_INFLUENCE_LABELS.SHADOW : "Active — adjusts quality scores"}
        </StatusPill>
      </div>
      <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-1 font-mono tabular-nums text-terminal-secondary">
        <div>Model version: {version ?? "Unavailable"}</div>
        <div>Training window: {window ?? "Unavailable"}</div>
        <div>
          OOS ROC-AUC: {typeof meta.oos_roc_auc === "number" ? meta.oos_roc_auc.toFixed(3) : "Unavailable"}
          {n !== null ? ` (n=${n})` : " (n unavailable)"}
        </div>
        <div>Brier (calibration): {typeof meta.brier_score === "number" ? meta.brier_score.toFixed(3) : "Unavailable"}</div>
        <div>Checksum verified: {meta.checksum_verified === undefined ? "Unavailable" : meta.checksum_verified ? "Yes" : "No"}</div>
        <div>Status: {meta.status ?? (meta.promoted ? "PROMOTED" : "NOT_PROMOTED")}</div>
      </dl>
      {n !== null && n < LOW_SAMPLE_N && (
        <div className="text-warn">Low sample (n={n} &lt; {LOW_SAMPLE_N}) — metrics are indicative only.</div>
      )}
      {meta.promotion_blockers && meta.promotion_blockers.length > 0 && (
        <div>
          <div className="font-mono font-semibold text-terminal-muted">Promotion blockers</div>
          <ul className="list-disc pl-4 space-y-0.5 text-terminal-secondary">
            {meta.promotion_blockers.map((b, i) => (
              <li key={i} className="break-words">{b}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

function MLMetaTelemetryStrip() {
  const [mlStatus, setMlStatus] = useState<MlStatusResponse | null>(null);
  const [mlError, setMlError] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setLoaded(true);
      return;
    }
    try {
      const res = await apiRequest<MlStatusResponse>("/ai/ml/status");
      setMlStatus(res);
      setMlError(null);
    } catch (e) {
      setMlError(e instanceof Error ? e.message : "ML status request failed");
    } finally {
      setLoaded(true);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  if (!loaded) {
    return (
      <div className="terminal-card p-4">
        <SkeletonRows rows={3} />
      </div>
    );
  }
  if (mlError) {
    return <PanelError message={`ML meta-model status unavailable: ${mlError}`} onRetry={() => void load()} />;
  }

  return (
    <div className="terminal-card p-4 space-y-3">
      <SectionHeader
        title="Calibrated LightGBM Meta-Models & Walk-Forward Gates"
        actions={
          <StatusPill tone={mlStatus?.ml_meta_filter_enabled ? "profit" : "neutral"}>
            Meta-filter {mlStatus?.ml_meta_filter_enabled ? "ENABLED" : "DISABLED"}
          </StatusPill>
        }
      />
      <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
        <MlModelCard title="Options meta-model" meta={mlStatus?.options_meta_model} />
        <MlModelCard title="Delivery meta-model" meta={mlStatus?.delivery_meta_model} />
      </div>
    </div>
  );
}
