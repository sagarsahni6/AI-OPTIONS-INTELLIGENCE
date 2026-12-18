"use client";

import React, { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { Filter, Radar, Zap } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { GammaBlastBadge } from "@/components/common/GammaBlastBadge";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  PayoffRiskStrip,
  SkeletonRows,
  StaleChip,
  StatusPill,
  type PillTone,
} from "@/components/common/ui";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { useNow } from "@/lib/polling";
import type { GateDiagnosticsMeta, ScreenerItem, ScreenerResponse } from "@/types/v2";

interface ScanCandidate {
  strategy_code: string;
  direction: string;
  trading_style: string;
  rationale: string;
  invalidation_rule: string;
  ttl_seconds: number;
}

interface ScanAnalysis {
  analysis_id: string;
  timestamp: string;
  instrument: string;
  market_regime: string;
  bias: string;
  confidence: number;
  supporting_evidence: string[];
  contradictory_evidence: string[];
  strategy_candidates: ScanCandidate[];
  data_quality: string;
  risk_flags: string[];
  decision: "CANDIDATE" | "WAIT" | "REJECT";
  explanation: string;
  gate_diagnostics?: GateDiagnosticsMeta;
}

interface ScanOpportunityMeta {
  strategy_code: string | null;
  direction: string;
  quality_score: number;
  capital_feasible?: boolean;
  sizing_note?: string | null;
  entry_range: string | null;
  stop_loss_price: string | null;
  target_price: string | null;
  max_loss_inr: string | null;
  reward_to_risk: string | null;
  expiry_date: string | null;
  liquidity_score: number | null;
  risk_validation: string;
  data_freshness: string;
  data_timestamp_utc: string;
  proposal_ttl_seconds: number;
}

interface ConsensusMeta {
  consensus_bias: string;
  weighted_score: number;
  weighted_confidence?: number;
  agreement_pct: number;
  bullish_weight_pct: number;
  bearish_weight_pct: number;
  neutral_weight_pct: number;
  disagreements: string[];
}

interface ScanResultItem {
  run_id: string;
  trigger_reason: string;
  validation_verdict: string;
  nim_configured: boolean;
  consensus?: ConsensusMeta;
  opportunity?: ScanOpportunityMeta;
  analysis: ScanAnalysis;
}

interface StrategyCandidateLeg {
  token?: string;
  trading_symbol: string;
  option_type?: string;
  side: string;
  strike_price?: string;
  expiry_date?: string;
  lot_size: number;
  entry_price?: string;
}

interface StrategyCandidateRow {
  id: string;
  strategy_code?: string | null;
  strategy_name?: string | null;
  trading_style?: string;
  holding_mode?: string;
  underlying_name: string;
  direction: string;
  quality_score: string;
  status: string;
  proposed_entry_price?: string | null;
  stop_loss_price?: string | null;
  target_price?: string | null;
  max_loss_per_lot_inr?: string | null;
  estimated_margin_per_lot_inr?: string | null;
  reward_to_risk?: string | null;
  capital_feasible?: boolean;
  sizing_note?: string | null;
  risk_budget_inr?: string | null;
  max_exposure_inr?: string | null;
  invalidation_rules?: string[];
  legs_spec?: StrategyCandidateLeg[];
  created_at: string;
}

interface StagedState {
  proposalId: string;
  tradingSymbol: string;
  strategyCode: string;
  expiresAtMs: number;
}

type StageTarget =
  | { kind: "analysis"; item: ScanResultItem }
  | { kind: "candidate"; cand: StrategyCandidateRow };

function formatNum(val: string | number | null | undefined, digits = 2): string {
  return formatNumber(val, digits);
}

function parseMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = new Date(iso).getTime();
  return Number.isFinite(ms) ? ms : null;
}

/** Analysis staging window: analysis time + candidate TTL (H16). */
function analysisExpiresAtMs(item: ScanResultItem): number | null {
  const base = parseMs(item.analysis.timestamp) ?? parseMs(item.opportunity?.data_timestamp_utc);
  if (base === null) return null;
  const ttl =
    item.analysis.strategy_candidates[0]?.ttl_seconds ?? item.opportunity?.proposal_ttl_seconds ?? 120;
  return base + ttl * 1000;
}

function TtlCountdown({ expiresAtMs, label }: { expiresAtMs: number; label: string }) {
  const now = useNow(1000);
  const remaining = Math.ceil((expiresAtMs - now) / 1000);
  if (remaining <= 0) {
    return (
      <span role="status" className="font-semibold text-loss">
        {label}: Expired — rescan required
      </span>
    );
  }
  return (
    <span role="status" className="tabular-nums">
      {label}: {remaining}s left (expires {formatIstTime(expiresAtMs)})
    </span>
  );
}

function decisionTone(decision: string): PillTone {
  if (decision === "CANDIDATE") return "profit";
  if (decision === "REJECT") return "loss";
  return "warn";
}

function ConsensusPanel({ item }: { item: ScanResultItem }) {
  const [votesOpen, setVotesOpen] = useState(false);
  const consensus = item.consensus;
  const gd = item.analysis.gate_diagnostics;
  if (!consensus) {
    return (
      <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-[11px] font-mono text-terminal-muted">
        Agent consensus: Unavailable from API for this analysis.
      </div>
    );
  }
  const bull = Math.max(0, consensus.bullish_weight_pct ?? 0);
  const bear = Math.max(0, consensus.bearish_weight_pct ?? 0);
  const neut = Math.max(0, consensus.neutral_weight_pct ?? 0);
  const total = bull + bear + neut || 1;
  const dissent = (consensus.disagreements ?? []).map((d) => {
    const [agent, bias] = d.split(":");
    return { agent: agent ?? d, bias: bias ?? "—" };
  });
  const votesId = `votes-${item.run_id}`;

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-[11px] font-mono space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-terminal-muted">Agent consensus (weighted)</span>
        <span className="font-semibold text-info tabular-nums">
          {consensus.consensus_bias} · {consensus.agreement_pct}% agree · Score {formatNum(consensus.weighted_score, 2)}
          {consensus.weighted_confidence !== undefined ? ` · Conf ${consensus.weighted_confidence}%` : ""}
        </span>
      </div>

      <div
        role="img"
        aria-label={`Consensus weights: bullish ${bull.toFixed(1)} percent, bearish ${bear.toFixed(1)} percent, neutral ${neut.toFixed(1)} percent`}
        className="flex h-3.5 w-full overflow-hidden rounded border border-terminal-border"
      >
        <div className="bg-emerald-500" style={{ width: `${(bull / total) * 100}%` }} />
        <div className="bg-slate-400" style={{ width: `${(neut / total) * 100}%` }} />
        <div className="bg-rose-500" style={{ width: `${(bear / total) * 100}%` }} />
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-0.5 tabular-nums">
        <span className="text-profit">▲ Bullish {bull.toFixed(1)}%</span>
        <span className="text-terminal-muted">■ Neutral {neut.toFixed(1)}%</span>
        <span className="text-loss">▼ Bearish {bear.toFixed(1)}%</span>
      </div>

      <div className="space-y-0.5 tabular-nums">
        {gd ? (
          <>
            <div>
              Quorum:{" "}
              {gd.quorum_pct !== undefined
                ? `${gd.non_degraded_count ?? "—"}/${gd.primary_count ?? "—"} agents (${gd.quorum_pct}%, need ≥${gd.min_quorum ?? "—"})`
                : "Unavailable"}
              {gd.quorum_ok !== undefined && (
                <span className={gd.quorum_ok ? "text-profit font-semibold" : "text-loss font-semibold"}>
                  {gd.quorum_ok ? " ✓ pass" : " ✗ fail"}
                </span>
              )}
            </div>
            <div>
              Agreement: {consensus.agreement_pct}% (need ≥{gd.min_agreement_required ?? "—"}%)
              {gd.consensus_strong !== undefined && (
                <span className={gd.consensus_strong ? "text-profit font-semibold" : "text-loss font-semibold"}>
                  {gd.consensus_strong ? " ✓ pass" : " ✗ fail"}
                </span>
              )}
            </div>
            {gd.hard_blockers && gd.hard_blockers.length > 0 && (
              <ul className="list-disc pl-4 text-loss font-sans">
                {gd.hard_blockers.map((b, i) => (
                  <li key={i} className="break-words">{b}</li>
                ))}
              </ul>
            )}
          </>
        ) : (
          <div className="text-terminal-muted">Quorum detail: Unavailable from API for this analysis.</div>
        )}
      </div>

      <button
        type="button"
        aria-expanded={votesOpen}
        aria-controls={votesId}
        onClick={() => setVotesOpen((v) => !v)}
        className="inline-flex items-center min-h-[40px] px-2 text-[11px] font-semibold text-sky-700 dark:text-sky-400 hover:underline"
      >
        {votesOpen ? "Hide agent votes" : "Show agent votes"}
      </button>
      {votesOpen && (
        <div id={votesId} className="overflow-x-auto rounded border border-terminal-border">
          <table className="w-full text-left text-[11px] tabular-nums">
            <caption className="px-2 py-1.5 text-left text-terminal-muted">
              Dissenting agent votes from this payload. Agreeing agents are aggregated in the weight
              bar above; the API does not return their individual votes here — see the Agents page
              for latest per-agent outputs.
            </caption>
            <thead className="terminal-table-head">
              <tr>
                <th scope="col" className="px-2 py-1.5">Agent</th>
                <th scope="col" className="px-2 py-1.5">Vote</th>
                <th scope="col" className="px-2 py-1.5">Vs consensus ({consensus.consensus_bias})</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {dissent.length === 0 ? (
                <tr>
                  <td colSpan={3} className="px-2 py-2 text-terminal-muted font-sans">
                    No dissenting votes — all directional agents agreed with the consensus.
                  </td>
                </tr>
              ) : (
                dissent.map((d) => (
                  <tr key={`${d.agent}-${d.bias}`}>
                    <th scope="row" className="px-2 py-1.5 font-semibold text-left">{d.agent}</th>
                    <td className="px-2 py-1.5">
                      <StatusPill tone={d.bias === "BULLISH" ? "profit" : d.bias === "BEARISH" ? "loss" : "neutral"}>
                        {d.bias}
                      </StatusPill>
                    </td>
                    <td className="px-2 py-1.5 text-warn font-semibold">Dissent</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function AIScannerContent() {
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  const notificationId = searchParams.get("notification_id");
  const analysisIdParam = searchParams.get("analysis_id");
  const instrumentParam = searchParams.get("instrument")?.trim().toUpperCase() || null;
  const strategyParam = searchParams.get("strategy_code")?.trim().toUpperCase() || null;
  const candidateIdParam = searchParams.get("candidate_id");
  const sourceParam = searchParams.get("source");
  const alertTypeParam = searchParams.get("alert_type");
  const tabParam = searchParams.get("tab");
  const openedFromNotification = Boolean(
    notificationId || analysisIdParam || instrumentParam || strategyParam
  );

  const [activeTab, setActiveTab] = useState<"AI" | "SCREENER">(tabParam === "screener" ? "SCREENER" : "AI");
  const [results, setResults] = useState<ScanResultItem[]>([]);
  const [openedCandidate, setOpenedCandidate] = useState<StrategyCandidateRow | null>(null);
  const [screenerItems, setScreenerItems] = useState<ScreenerItem[] | null>(null);
  const [screenerLoadedAt, setScreenerLoadedAt] = useState<number | null>(null);
  const [assetFilter, setAssetFilter] = useState<"ALL" | "OPTIONS" | "FUTURES" | "EQUITY">("ALL");
  const [holdingModeChoice, setHoldingModeChoice] = useState<Record<string, "INTRADAY" | "SWING">>({});
  const [initialLoading, setInitialLoading] = useState(false);
  const [scanningScope, setScanningScope] = useState<string | null>(null);
  const [screenerLoading, setScreenerLoading] = useState(false);
  const loading = scanningScope !== null;
  const [error, setError] = useState<string | null>(null);
  const [screenerError, setScreenerError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [stageTarget, setStageTarget] = useState<StageTarget | null>(null);
  const [stagingKey, setStagingKey] = useState<string | null>(null);
  const [staged, setStaged] = useState<Record<string, StagedState>>({});
  const [stageErrors, setStageErrors] = useState<Record<string, string>>({});
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const now = useNow(1000);

  const selectTab = useCallback(
    (tab: "AI" | "SCREENER") => {
      setActiveTab(tab);
      const params = new URLSearchParams(searchParams.toString());
      if (tab === "SCREENER") params.set("tab", "screener");
      else params.delete("tab");
      router.replace(`${pathname}?${params.toString()}`, { scroll: false });
    },
    [pathname, router, searchParams]
  );

  useEffect(() => {
    setActiveTab(tabParam === "screener" ? "SCREENER" : "AI");
  }, [tabParam]);

  const loadOpenedContext = useCallback(async () => {
    if (!getStoredAccessToken()) {
      if (openedFromNotification) {
        setError("Sign in to view this trade suggestion and run AI market scans.");
      }
      return;
    }

    setInitialLoading(true);
    setError(null);
    try {
      if (notificationId) {
        try {
          await apiRequest(`/notifications/${encodeURIComponent(notificationId)}/read`, {
            method: "POST",
          });
        } catch (e) {
          setNotice(
            `Could not mark the notification as read: ${e instanceof Error ? e.message : "request failed"}. The suggestion below is unaffected.`
          );
        }
      }

      let latestRes: { count: number; results: ScanResultItem[] } = { count: 0, results: [] };
      let exactAnalysis: ScanResultItem | null = null;
      let candidatesRes: StrategyCandidateRow[] = [];
      const failures: string[] = [];

      try {
        latestRes = await apiRequest<{ count: number; results: ScanResultItem[] }>("/ai/analyses/latest?limit=10");
      } catch (e) {
        failures.push(`latest analyses (${e instanceof Error ? e.message : "request failed"})`);
      }
      if (analysisIdParam) {
        try {
          exactAnalysis = await apiRequest<ScanResultItem>(`/ai/analyses/${encodeURIComponent(analysisIdParam)}`);
        } catch (e) {
          failures.push(`linked analysis (${e instanceof Error ? e.message : "request failed"})`);
        }
      }
      if (instrumentParam) {
        try {
          candidatesRes = await apiRequest<StrategyCandidateRow[]>(
            `/strategies/candidates?underlying=${encodeURIComponent(instrumentParam)}&limit=10`
          );
        } catch (e) {
          failures.push(`strategy candidates (${e instanceof Error ? e.message : "request failed"})`);
        }
      }
      if (failures.length > 0) {
        setError(`Some scanner data failed to load: ${failures.join("; ")}. Retry to reload.`);
      }

      const merged: ScanResultItem[] = [];
      const seenIds = new Set<string>();
      const pushUnique = (item: ScanResultItem | null) => {
        if (!item) return;
        const id = item.analysis?.analysis_id;
        if (id && seenIds.has(id)) return;
        if (id) seenIds.add(id);
        merged.push(item);
      };

      pushUnique(exactAnalysis);
      if (instrumentParam && !analysisIdParam) {
        const instMatch = latestRes.results.find(
          (r) => r.analysis.instrument.toUpperCase() === instrumentParam
        );
        pushUnique(instMatch ?? null);
      }
      for (const item of latestRes.results) {
        pushUnique(item);
      }
      setResults(merged);

      if (candidatesRes.length > 0 && (sourceParam === "strategy_engine" || !exactAnalysis)) {
        const matchedCand =
          (candidateIdParam && candidatesRes.find((c) => c.id === candidateIdParam)) ||
          (strategyParam &&
            candidatesRes.find((c) => (c.strategy_code ?? "").toUpperCase() === strategyParam)) ||
          candidatesRes[0];
        setOpenedCandidate(matchedCand ?? null);
      } else {
        setOpenedCandidate(null);
      }

      if (openedFromNotification) {
        const parts = [instrumentParam, strategyParam, alertTypeParam].filter(Boolean);
        setNotice(
          parts.length > 0
            ? `Opened alert for ${parts.join(" · ")}. Review validated details or stage a proposal below.`
            : "Opened selected alert on AI Market Scanner."
        );
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load saved scanner analyses");
    } finally {
      setInitialLoading(false);
    }
  }, [
    alertTypeParam,
    analysisIdParam,
    candidateIdParam,
    instrumentParam,
    notificationId,
    openedFromNotification,
    sourceParam,
    strategyParam,
  ]);

  useEffect(() => {
    void loadOpenedContext();
  }, [loadOpenedContext]);

  async function confirmStage() {
    if (!stageTarget) return;
    if (stageTarget.kind === "analysis") {
      const item = stageTarget.item;
      const analysisId = item.analysis.analysis_id;
      const key = `analysis:${analysisId}`;
      setStagingKey(key);
      setStageErrors((prev) => ({ ...prev, [key]: "" }));
      try {
        const chosenMode = holdingModeChoice[analysisId];
        const res = await apiRequest<{
          proposal_id: string;
          trading_symbol: string;
          strategy_code: string;
          expires_at?: string;
        }>(`/ai/analyses/${analysisId}/stage-proposal`, {
          method: "POST",
          body: JSON.stringify({
            ...(item.opportunity?.strategy_code ? { strategy_code: item.opportunity.strategy_code } : {}),
            ...(chosenMode ? { holding_mode: chosenMode } : {}),
          }),
        });
        const expiresAtMs =
          parseMs(res.expires_at) ?? Date.now() + (item.opportunity?.proposal_ttl_seconds ?? 120) * 1000;
        setStaged((prev) => ({
          ...prev,
          [key]: {
            proposalId: res.proposal_id,
            tradingSymbol: res.trading_symbol,
            strategyCode: res.strategy_code,
            expiresAtMs,
          },
        }));
        setStageTarget(null);
      } catch (e) {
        setStageErrors((prev) => ({
          ...prev,
          [key]: e instanceof Error ? e.message : "Could not stage proposal. No proposal was created.",
        }));
        setStageTarget(null);
      } finally {
        setStagingKey(null);
      }
      return;
    }

    const cand = stageTarget.cand;
    const key = `candidate:${cand.id}`;
    const legs = cand.legs_spec ?? [];
    if (legs.length === 0) {
      setStageErrors((prev) => ({
        ...prev,
        [key]: "No tradable legs stored on this candidate — run a live scan to refresh legs. No proposal was created.",
      }));
      setStageTarget(null);
      return;
    }
    setStagingKey(key);
    setStageErrors((prev) => ({ ...prev, [key]: "" }));
    try {
      const firstLeg = legs[0];
      const ttlSeconds = cand.holding_mode === "SWING" ? 300 : 120;
      const res = await apiRequest<{ id: string; trading_symbol: string }>("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: firstLeg.trading_symbol,
          strategy_code: cand.strategy_code || "LONG_CALL_MOMENTUM",
          side: firstLeg.side,
          order_type: "LIMIT",
          stop_loss_price: cand.stop_loss_price || undefined,
          target_price: cand.target_price || undefined,
          ttl_seconds: ttlSeconds,
          legs: legs.length > 1 ? legs : undefined,
          max_loss_per_lot_inr: legs.length > 1 && cand.max_loss_per_lot_inr ? cand.max_loss_per_lot_inr : undefined,
        }),
      });
      setStaged((prev) => ({
        ...prev,
        [key]: {
          proposalId: res.id,
          tradingSymbol: res.trading_symbol,
          strategyCode: cand.strategy_code || "LONG_CALL_MOMENTUM",
          expiresAtMs: Date.now() + ttlSeconds * 1000,
        },
      }));
      setStageTarget(null);
    } catch (e) {
      setStageErrors((prev) => ({
        ...prev,
        [key]: e instanceof Error ? e.message : "Could not stage proposal from strategy setup. No proposal was created.",
      }));
      setStageTarget(null);
    } finally {
      setStagingKey(null);
    }
  }

  async function loadScreener(nextFilter: "ALL" | "OPTIONS" | "FUTURES" | "EQUITY" = assetFilter) {
    if (!getStoredAccessToken()) {
      setScreenerError("Sign in to run the Multi-Asset Screener.");
      return;
    }
    setScreenerLoading(true);
    setScreenerError(null);
    try {
      const res = await apiRequest<ScreenerResponse>(
        `/market/screener?asset_class=${nextFilter}&timeframe=5m`
      );
      setScreenerItems(res.items);
      setScreenerLoadedAt(Date.now());
    } catch (e) {
      setScreenerError(e instanceof Error ? e.message : "Screener request failed");
    } finally {
      setScreenerLoading(false);
    }
  }

  async function runScan(targetInstruments?: string[], forceRefresh = false) {
    if (!getStoredAccessToken()) {
      setError("Sign in as TRADER or ADMIN to execute AI market scans.");
      return;
    }
    const instruments = targetInstruments?.length
      ? targetInstruments
      : ["NIFTY", "BANKNIFTY", "FINNIFTY"];
    const scopeKey = targetInstruments?.length === 1 ? targetInstruments[0].toUpperCase() : "ALL";
    setScanningScope(scopeKey);
    setError(null);
    try {
      const res = await apiRequest<{ count: number; results: ScanResultItem[] }>("/ai/scan", {
        method: "POST",
        body: JSON.stringify({
          instruments,
          timeframe: "5m",
          force: forceRefresh,
        }),
      });
      setResults((prev) => {
        const nextIds = new Set(res.results.map((r) => r.analysis.analysis_id));
        const nextInsts = new Set(res.results.map((r) => r.analysis.instrument.toUpperCase()));
        const kept = prev.filter(
          (p) => !nextIds.has(p.analysis.analysis_id) && !nextInsts.has(p.analysis.instrument.toUpperCase())
        );
        return [...res.results, ...kept];
      });
    } catch (e) {
      setError(e instanceof Error ? e.message : "Scan failed");
    } finally {
      setScanningScope(null);
    }
  }

  // Header provenance from ALL results (C14) — never results[0] alone.
  const provenanceSummary = useMemo(() => {
    if (results.length === 0) return null;
    const stamps = results
      .map((r) => parseMs(r.opportunity?.data_timestamp_utc) ?? parseMs(r.analysis.timestamp))
      .filter((v): v is number => v !== null);
    const freshnessCounts = new Map<string, number>();
    for (const r of results) {
      const f = (r.opportunity?.data_freshness ?? r.analysis.data_quality ?? "UNKNOWN").toUpperCase();
      freshnessCounts.set(f, (freshnessCounts.get(f) ?? 0) + 1);
    }
    const hasStale = [...freshnessCounts.keys()].some((k) => k.includes("STALE") || k.includes("INVALID"));
    return {
      count: results.length,
      newest: stamps.length ? Math.max(...stamps) : null,
      oldest: stamps.length ? Math.min(...stamps) : null,
      freshnessText: [...freshnessCounts.entries()].map(([k, v]) => `${k}×${v}`).join(" · "),
      hasStale,
    };
  }, [results]);

  const onTabKeyDown = (e: React.KeyboardEvent, index: number) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    e.preventDefault();
    const tabs: Array<"AI" | "SCREENER"> = ["AI", "SCREENER"];
    const next = tabs[(index + (e.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length];
    selectTab(next);
    tabRefs.current[tabs.indexOf(next)]?.focus();
    if (next === "SCREENER" && screenerItems === null) void loadScreener();
  };

  const renderStagedResult = (key: string) => {
    const s = staged[key];
    if (!s) return null;
    const expired = now >= s.expiresAtMs;
    return (
      <div
        role="status"
        className={`rounded-md border px-3 py-2 text-xs space-y-1 ${
          expired ? "border-warn-border bg-warn-bg text-warn" : "border-profit-border bg-profit-bg text-profit"
        }`}
      >
        <div className="font-semibold">
          {expired
            ? `Proposal for ${s.tradingSymbol} expired before approval.`
            : `Staged ${s.strategyCode} proposal for ${s.tradingSymbol}. No order placed yet — approval is required.`}
        </div>
        <div className="flex flex-wrap items-center gap-3 font-mono tabular-nums">
          <TtlCountdown expiresAtMs={s.expiresAtMs} label="Proposal TTL" />
          <Link href="/approvals" className="font-semibold underline">
            Review on Approvals →
          </Link>
        </div>
      </div>
    );
  };

  const stageModalBody = () => {
    if (!stageTarget) return null;
    if (stageTarget.kind === "analysis") {
      const { item } = stageTarget;
      const a = item.analysis;
      const opp = item.opportunity;
      const expiresAt = analysisExpiresAtMs(item);
      return (
        <div className="space-y-3">
          <p>
            Stage a risk-checked proposal for <strong>{a.instrument}</strong> (
            {opp?.strategy_code || a.strategy_candidates[0]?.strategy_code || "strategy resolved by risk engine"} ·{" "}
            {opp?.direction || a.bias})? This creates a hash-bound proposal on Approvals —{" "}
            <strong>no order is placed</strong> until you approve it there.
          </p>
          <PayoffRiskStrip
            maxLossInr={opp?.max_loss_inr ? Number(opp.max_loss_inr) : null}
            spot={null}
          />
          <dl className="grid grid-cols-2 gap-2 font-mono tabular-nums">
            <div>Entry range: {opp?.entry_range ?? "Unavailable"}</div>
            <div>
              SL / Target: {formatInr(opp?.stop_loss_price)} / {formatInr(opp?.target_price)}
            </div>
            <div>R:R: {opp?.reward_to_risk ?? "Unavailable"}</div>
            <div>Expiry: {opp?.expiry_date ?? "Unavailable"}</div>
            <div>Validation: {item.validation_verdict}</div>
            <div>Risk: {opp?.risk_validation ?? "Unavailable"}</div>
          </dl>
          {a.strategy_candidates.length > 0 && (
            <div>
              <div className="font-semibold text-terminal-text">Strategy candidates</div>
              <ul className="list-disc pl-4 space-y-0.5">
                {a.strategy_candidates.map((c) => (
                  <li key={c.strategy_code}>
                    {c.strategy_code} ({c.trading_style}, TTL {c.ttl_seconds}s) — {c.rationale}
                  </li>
                ))}
              </ul>
            </div>
          )}
          <p className="text-terminal-muted">
            Exact legs are constructed by the risk engine from the live option chain when you confirm,
            and are shown on the Approvals card before any order can execute.
          </p>
          {expiresAt !== null && (
            <p className="font-mono">
              <TtlCountdown expiresAtMs={expiresAt} label="Staging window" />
            </p>
          )}
          <div>
            <label htmlFor="stage-holding-mode" className="block font-medium text-terminal-text mb-1">
              Holding mode
            </label>
            <select
              id="stage-holding-mode"
              value={
                holdingModeChoice[a.analysis_id] ??
                (a.strategy_candidates[0]?.trading_style === "SWING" ? "SWING" : "INTRADAY")
              }
              onChange={(e) =>
                setHoldingModeChoice((prev) => ({
                  ...prev,
                  [a.analysis_id]: e.target.value as "INTRADAY" | "SWING",
                }))
              }
              className="terminal-input font-mono min-h-[40px]"
            >
              <option value="INTRADAY">INTRADAY (proposal TTL 120s)</option>
              <option value="SWING">SWING (proposal TTL 900s)</option>
            </select>
          </div>
        </div>
      );
    }
    const cand = stageTarget.cand;
    const legs = cand.legs_spec ?? [];
    return (
      <div className="space-y-3">
        <p>
          Stage a risk-checked proposal for <strong>{cand.underlying_name}</strong> (
          {cand.strategy_code || "LONG_CALL_MOMENTUM"} · {cand.direction})? This creates a proposal on
          Approvals — <strong>no order is placed</strong> until you approve it there.
        </p>
        <PayoffRiskStrip
          maxLossInr={cand.max_loss_per_lot_inr ? Number(cand.max_loss_per_lot_inr) : null}
          marginInr={cand.estimated_margin_per_lot_inr ? Number(cand.estimated_margin_per_lot_inr) : null}
        />
        <dl className="grid grid-cols-2 gap-2 font-mono tabular-nums">
          <div>Entry: {formatInr(cand.proposed_entry_price)}</div>
          <div>
            SL / Target: {formatInr(cand.stop_loss_price)} / {formatInr(cand.target_price)}
          </div>
          <div>R:R: {cand.reward_to_risk ?? "Unavailable"}</div>
          <div>Proposal TTL: {cand.holding_mode === "SWING" ? "300s" : "120s"}</div>
        </dl>
        <div>
          <div className="font-semibold text-terminal-text">Legs ({legs.length})</div>
          {legs.length === 0 ? (
            <p className="text-loss">No tradable legs stored — staging will be rejected. Run a live scan first.</p>
          ) : (
            <ul className="list-disc pl-4 space-y-0.5 font-mono">
              {legs.map((leg, i) => (
                <li key={`${leg.trading_symbol}-${i}`}>
                  {leg.side} {leg.lot_size} × {leg.trading_symbol}
                  {leg.strike_price ? ` · strike ${formatInr(leg.strike_price)}` : ""} @{" "}
                  {leg.entry_price ? formatInr(leg.entry_price) : "Unavailable"}
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
    );
  };

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="AI Market Scanner"
          subtitle="Multi-agent evaluation gated by Independent Validation — sorted by validated opportunity quality, not raw confidence"
          badge={
            provenanceSummary ? (
              <span className="inline-flex flex-wrap items-center gap-1.5">
                <StatusPill tone={provenanceSummary.hasStale ? "warn" : "info"}>
                  {provenanceSummary.count} analyses · {provenanceSummary.freshnessText}
                </StatusPill>
                {provenanceSummary.newest !== null && (
                  <StaleChip updatedAt={provenanceSummary.newest} staleAfterMs={120000} warnAfterMs={60000} />
                )}
              </span>
            ) : (
              <StatusPill tone="warn">PROVENANCE UNKNOWN — no analyses loaded</StatusPill>
            )
          }
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <div
                role="tablist"
                aria-label="Scanner method"
                className="inline-flex rounded-md border border-terminal-border bg-terminal-surface p-0.5 text-xs font-mono"
              >
                <button
                  ref={(el) => {
                    tabRefs.current[0] = el;
                  }}
                  type="button"
                  role="tab"
                  id="scanner-tab-ai"
                  aria-selected={activeTab === "AI"}
                  aria-controls="scanner-panel-ai"
                  tabIndex={activeTab === "AI" ? 0 : -1}
                  onClick={() => selectTab("AI")}
                  onKeyDown={(e) => onTabKeyDown(e, 0)}
                  className={`px-2.5 min-h-[40px] rounded ${
                    activeTab === "AI" ? "bg-terminal-panel text-sky-700 font-semibold shadow-panel" : "text-terminal-muted"
                  }`}
                >
                  AI Multi-Agent · LLM-gated
                  {provenanceSummary?.newest ? ` · data ${formatIstTime(provenanceSummary.newest)}` : ""}
                </button>
                <button
                  ref={(el) => {
                    tabRefs.current[1] = el;
                  }}
                  type="button"
                  role="tab"
                  id="scanner-tab-screener"
                  aria-selected={activeTab === "SCREENER"}
                  aria-controls="scanner-panel-screener"
                  tabIndex={activeTab === "SCREENER" ? 0 : -1}
                  onClick={() => {
                    selectTab("SCREENER");
                    if (screenerItems === null) void loadScreener();
                  }}
                  onKeyDown={(e) => onTabKeyDown(e, 1)}
                  className={`px-2.5 min-h-[40px] rounded ${
                    activeTab === "SCREENER" ? "bg-terminal-panel text-sky-700 font-semibold shadow-panel" : "text-terminal-muted"
                  }`}
                >
                  Multi-Asset Screener · deterministic
                  {screenerLoadedAt ? ` · loaded ${formatIstTime(screenerLoadedAt)}` : ""}
                </button>
              </div>
              <Button
                variant="primary"
                busy={activeTab === "SCREENER" ? screenerLoading : loading}
                busyLabel={activeTab === "SCREENER" ? "Scanning Screener…" : "Scanning…"}
                onClick={activeTab === "SCREENER" ? () => void loadScreener() : () => void runScan()}
              >
                <Radar className="w-3.5 h-3.5" aria-hidden="true" />
                {activeTab === "SCREENER" ? "Scan Multi-Asset Screener" : "Run Multi-Agent Scan"}
              </Button>
            </div>
          }
        />

        {provenanceSummary && provenanceSummary.oldest !== null && provenanceSummary.newest !== null && (
          <p className="text-[11px] font-mono text-terminal-muted tabular-nums">
            Data provenance across all {provenanceSummary.count} analyses: newest {formatIstTime(provenanceSummary.newest)},
            oldest {formatIstTime(provenanceSummary.oldest)}. Freshness: {provenanceSummary.freshnessText}.
            {provenanceSummary.hasStale && " Some analyses are stale — rescan before staging."}
          </p>
        )}

        {error && <PanelError message={error} onRetry={() => void loadOpenedContext()} />}
        {notice && <NoticeBanner message={notice} tone="info" />}

        {activeTab === "SCREENER" ? (
          <div role="tabpanel" id="scanner-panel-screener" aria-labelledby="scanner-tab-screener" className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 terminal-card p-3">
              <div className="flex items-center gap-2 text-xs font-mono text-terminal-muted">
                <Filter className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Asset Class Filter:</span>
              </div>
              <div className="flex flex-wrap gap-1.5" role="group" aria-label="Asset class filter">
                {(["ALL", "OPTIONS", "FUTURES", "EQUITY"] as const).map((cls) => (
                  <button
                    key={cls}
                    type="button"
                    aria-pressed={assetFilter === cls}
                    onClick={() => {
                      setAssetFilter(cls);
                      void loadScreener(cls);
                    }}
                    className={`px-2.5 min-h-[40px] rounded text-xs font-mono font-semibold border transition-colors ${
                      assetFilter === cls
                        ? "bg-sky-700 border-sky-700 text-white"
                        : "bg-terminal-panel border-terminal-border text-terminal-secondary hover:bg-terminal-surface"
                    }`}
                  >
                    {cls}
                  </button>
                ))}
              </div>
            </div>

            {screenerError && <PanelError message={screenerError} onRetry={() => void loadScreener()} />}
            {screenerLoading && screenerItems === null && (
              <div className="terminal-card p-4">
                <SkeletonRows rows={5} />
              </div>
            )}
            {!screenerLoading && screenerItems === null && !screenerError && (
              <EmptyState
                icon={Radar}
                title="Deterministic Multi-Asset Screener"
                description="Scans NIFTY, BANKNIFTY, FINNIFTY, RELIANCE, and TCS across Options, Futures, and Cash Equity using MTF confluence, OI buildup, Order Flow, Volume Profile, and capital feasibility. No LLM involved."
                action={
                  <Button variant="primary" onClick={() => void loadScreener()}>
                    Run screener
                  </Button>
                }
              />
            )}
            {screenerItems !== null && screenerItems.length === 0 && !screenerLoading && (
              <EmptyState
                icon={Radar}
                title="No screener rows returned"
                description="The screener ran but returned no underlyings for this filter."
              />
            )}
            {screenerItems !== null && screenerItems.length > 0 && (
              <div className="terminal-card overflow-x-auto">
                <table className="w-full text-left text-xs font-mono tabular-nums min-w-[760px]">
                  <caption className="sr-only">
                    Deterministic multi-asset screener results with per-row provenance.
                  </caption>
                  <thead className="terminal-table-head">
                    <tr>
                      <th scope="col" className="px-3 py-2.5">Underlying</th>
                      <th scope="col" className="px-3 py-2.5">Spot / Regime</th>
                      <th scope="col" className="px-3 py-2.5">MTF Score</th>
                      <th scope="col" className="px-3 py-2.5">OI / Order Flow</th>
                      <th scope="col" className="px-3 py-2.5">Top Setup</th>
                      <th scope="col" className="px-3 py-2.5">R:R / Risk</th>
                      <th scope="col" className="px-3 py-2.5">Capital Fit</th>
                      <th scope="col" className="px-3 py-2.5">Score</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {screenerItems.map((it) => (
                      <tr key={it.underlying_name} className="hover:bg-terminal-surface/60">
                        <th scope="row" className="px-3 py-2.5 font-bold text-terminal-text text-left">
                          <div>{it.underlying_name}</div>
                          <div className="flex flex-wrap items-center gap-1 mt-0.5">
                            <ProvenanceBadge label={it.provenance} />
                            <GammaBlastBadge signal={it.gamma_blast} compact />
                          </div>
                        </th>
                        <td className="px-3 py-2.5 text-terminal-secondary">
                          <div>{formatInr(it.spot_price)}</div>
                          <div className="text-[10px] text-terminal-muted">{it.regime}</div>
                        </td>
                        <td className="px-3 py-2.5">
                          <span
                            className={`font-semibold ${
                              it.mtf_bias === "BULLISH"
                                ? "text-profit"
                                : it.mtf_bias === "BEARISH"
                                  ? "text-loss"
                                  : "text-terminal-muted"
                            }`}
                          >
                            {it.mtf_bias} ({it.mtf_alignment_score})
                          </span>
                        </td>
                        <td className="px-3 py-2.5 text-[11px] text-terminal-secondary">
                          <div>{it.oi_dominant_positioning}</div>
                          <div className="text-terminal-muted">Flow: {it.order_flow_pressure}</div>
                        </td>
                        <td className="px-3 py-2.5">
                          <div className="font-semibold text-sky-700">
                            {it.top_strategy || "WAIT"}
                          </div>
                          <div className="text-[10px] text-terminal-muted">
                            {it.top_asset_class} · {it.top_holding_mode}
                          </div>
                        </td>
                        <td className="px-3 py-2.5 text-terminal-secondary">
                          <div>{it.top_reward_to_risk ?? "-"}</div>
                          <div className="text-[10px] text-loss">
                            Max loss {formatInr(it.top_max_loss_inr)}
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <StatusPill tone={it.capital_feasible ? "profit" : "warn"}>
                            {it.capital_feasible ? "FITS" : "LOW CAP"}
                          </StatusPill>
                        </td>
                        <td className="px-3 py-2.5 font-bold text-terminal-text">
                          {it.composite_score}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <div className="px-4 py-2.5 border-t border-terminal-border bg-terminal-bg/50 flex justify-end text-xs">
                  <Link href="/strategy-lab" className="text-sky-700 font-semibold hover:underline">
                    Build Full Payoff &amp; Stage on Strategy Lab →
                  </Link>
                </div>
              </div>
            )}
          </div>
        ) : initialLoading && results.length === 0 && !openedCandidate ? (
          <div className="terminal-card p-4">
            <SkeletonRows rows={6} />
          </div>
        ) : results.length === 0 && !openedCandidate && !error ? (
          <EmptyState
            icon={Radar}
            title="Ready to Run Multi-Agent Scan"
            description="Run a scan across NIFTY, BANKNIFTY, and FINNIFTY to inspect market regime, independent validation verdicts, and invalidation-bound strategy candidates."
            action={
              <Button variant="primary" busy={loading} onClick={() => void runScan()}>
                Run Multi-Agent Scan
              </Button>
            }
          />
        ) : (
          <div role="tabpanel" id="scanner-panel-ai" aria-labelledby="scanner-tab-ai" className="space-y-4">
            {openedCandidate && (
              <div className="terminal-card p-4 space-y-3 ring-2 ring-sky-500 border-sky-400">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="text-[10px] font-mono font-bold uppercase px-2 py-0.5 rounded bg-sky-100 text-sky-800 border border-sky-300">
                        Opened From Notification
                      </span>
                      <span className="text-base font-mono font-bold text-terminal-text">
                        {openedCandidate.underlying_name}
                      </span>
                      <span className="text-xs font-mono font-semibold text-sky-700">
                        {openedCandidate.direction}
                      </span>
                    </div>
                    <div className="text-[11px] font-mono text-terminal-muted mt-0.5">
                      {openedCandidate.strategy_name || openedCandidate.strategy_code} ·{" "}
                      {openedCandidate.holding_mode || "INTRADAY"} · Score{" "}
                      {formatNum(openedCandidate.quality_score, 2)}/100
                    </div>
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {openedCandidate.capital_feasible !== undefined && (
                      <StatusPill tone={openedCandidate.capital_feasible ? "profit" : "warn"}>
                        {openedCandidate.capital_feasible ? "FITS RISK BUDGET" : "EXCEEDS RISK BUDGET"}
                      </StatusPill>
                    )}
                    <StatusPill tone="profit">{openedCandidate.status}</StatusPill>
                  </div>
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] font-mono tabular-nums">
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Entry: </span>
                    <span className="text-terminal-text font-semibold">
                      {formatInr(openedCandidate.proposed_entry_price)}
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">SL / Target: </span>
                    <span className="text-loss font-semibold">
                      {formatInr(openedCandidate.stop_loss_price)}
                    </span>
                    {" / "}
                    <span className="text-profit font-semibold">
                      {formatInr(openedCandidate.target_price)}
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Max Loss / R:R: </span>
                    <span className="text-terminal-text font-semibold">
                      {formatInr(openedCandidate.max_loss_per_lot_inr)} (
                      {openedCandidate.reward_to_risk ?? "-"})
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Est. Margin: </span>
                    <span className="text-terminal-text font-semibold">
                      {formatInr(openedCandidate.estimated_margin_per_lot_inr)}
                    </span>
                  </div>
                </div>

                {openedCandidate.capital_feasible === false && openedCandidate.sizing_note && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warn-border bg-warn-bg px-3 py-2 text-[11px] text-warn">
                    <span>
                      Risk Gate Note: {openedCandidate.sizing_note}. Increase capital or risk % to stage 1 lot.
                    </span>
                    <Link href="/risk" className="font-semibold underline shrink-0">
                      Adjust on Risk Center →
                    </Link>
                  </div>
                )}

                {(openedCandidate.legs_spec?.length ?? 0) > 0 && (
                  <div className="flex flex-wrap gap-2 text-[11px] font-mono">
                    {openedCandidate.legs_spec!.map((leg, idx) => (
                      <span
                        key={`${leg.trading_symbol}-${idx}`}
                        className="px-2 py-1 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary"
                      >
                        {leg.side} {leg.lot_size} {leg.trading_symbol} @ {leg.entry_price ? formatInr(leg.entry_price) : "—"}
                      </span>
                    ))}
                  </div>
                )}

                {stageErrors[`candidate:${openedCandidate.id}`] && (
                  <div role="alert" className="rounded-md border border-loss-border bg-loss-bg text-loss px-3 py-2 text-xs">
                    {stageErrors[`candidate:${openedCandidate.id}`]}
                  </div>
                )}
                {renderStagedResult(`candidate:${openedCandidate.id}`)}

                <div className="flex flex-wrap items-center gap-2 pt-1">
                  <Button
                    variant="primary"
                    busy={stagingKey === `candidate:${openedCandidate.id}`}
                    busyLabel="Staging…"
                    disabled={
                      openedCandidate.capital_feasible === false ||
                      stagingKey !== null ||
                      Boolean(staged[`candidate:${openedCandidate.id}`])
                    }
                    title={openedCandidate.sizing_note || undefined}
                    onClick={() => setStageTarget({ kind: "candidate", cand: openedCandidate })}
                  >
                    {openedCandidate.capital_feasible === false
                      ? "Exceeds Risk Budget"
                      : staged[`candidate:${openedCandidate.id}`]
                        ? "Proposal Staged"
                        : "Stage Risk-Checked Proposal"}
                  </Button>
                  <Button
                    variant="outline"
                    busy={scanningScope === openedCandidate.underlying_name.toUpperCase()}
                    busyLabel={`Scanning ${openedCandidate.underlying_name}…`}
                    disabled={loading}
                    onClick={() => void runScan([openedCandidate.underlying_name], true)}
                  >
                    Run Live AI Scan ({openedCandidate.underlying_name})
                  </Button>
                  <Link
                    href="/strategy-lab"
                    className="ml-auto text-xs font-semibold text-sky-700 hover:underline"
                  >
                    Open in Strategy Lab →
                  </Link>
                </div>
              </div>
            )}

            {results.length > 0 && (
              <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
                {results.map((item) => {
                  const a = item.analysis;
                  const opp = item.opportunity;
                  const key = `analysis:${a.analysis_id}`;
                  const expiresAt = analysisExpiresAtMs(item);
                  const expired = expiresAt !== null && now >= expiresAt;
                  const isHighlighted =
                    Boolean(analysisIdParam && a.analysis_id === analysisIdParam) ||
                    Boolean(
                      !analysisIdParam &&
                        instrumentParam &&
                        a.instrument.toUpperCase() === instrumentParam
                    );

                  return (
                    <div
                      key={item.run_id}
                      className={`terminal-card p-4 space-y-3 ${
                        isHighlighted ? "ring-2 ring-sky-500 border-sky-400" : ""
                      }`}
                    >
                      <div className="flex items-start justify-between gap-2">
                        <div>
                          <div className="flex flex-wrap items-center gap-2 text-base font-mono font-bold text-terminal-text">
                            <span>{a.instrument}</span>
                            {opp?.direction && (
                              <span className="text-xs font-semibold text-sky-700">{opp.direction}</span>
                            )}
                            {isHighlighted && (
                              <span className="text-[10px] font-semibold uppercase px-1.5 py-0.5 rounded bg-sky-100 text-sky-800 border border-sky-300">
                                From Alert
                              </span>
                            )}
                          </div>
                          <div className="text-[11px] font-mono text-terminal-muted tabular-nums">
                            {a.market_regime} · {opp?.strategy_code || "NO_STRATEGY"} · Score{" "}
                            {formatNum(opp?.quality_score ?? 0, 2)}
                          </div>
                        </div>
                        <div className="flex flex-wrap items-center justify-end gap-1.5 shrink-0">
                          {opp?.capital_feasible !== undefined && (
                            <StatusPill tone={opp.capital_feasible ? "profit" : "warn"}>
                              {opp.capital_feasible ? "FITS BUDGET" : "EXCEEDS BUDGET"}
                            </StatusPill>
                          )}
                          <StatusPill tone={decisionTone(a.decision)}>{a.decision}</StatusPill>
                        </div>
                      </div>

                      <p className="text-xs text-terminal-secondary leading-relaxed">{a.explanation}</p>

                      {opp?.capital_feasible === false && opp.sizing_note && (
                        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warn-border bg-warn-bg px-2.5 py-1.5 text-[11px] text-warn">
                          <span>Risk Gate: {opp.sizing_note}</span>
                          <Link href="/risk" className="font-semibold underline shrink-0">
                            Risk Center →
                          </Link>
                        </div>
                      )}

                      <div className="grid grid-cols-2 gap-2 text-[11px] font-mono tabular-nums">
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Entry Range: </span>
                          <span className="text-terminal-text font-semibold">{opp?.entry_range ?? "-"}</span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">SL / Target: </span>
                          <span className="text-loss font-semibold">
                            {formatInr(opp?.stop_loss_price)}
                          </span>
                          {" / "}
                          <span className="text-profit font-semibold">
                            {formatInr(opp?.target_price)}
                          </span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Max Loss / R:R: </span>
                          <span className="text-terminal-text font-semibold">
                            {formatInr(opp?.max_loss_inr)} ({opp?.reward_to_risk ?? "-"})
                          </span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Expiry / Liq: </span>
                          <span className="text-terminal-text font-semibold">
                            {opp?.expiry_date ?? "-"} ({opp?.liquidity_score ?? "-"})
                          </span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Agent / Risk: </span>
                          <span className="text-info font-semibold">
                            {item.validation_verdict} · {opp?.risk_validation ?? "WAIT"}
                          </span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Data as of: </span>
                          <span className="text-terminal-text font-semibold">
                            {opp?.data_timestamp_utc
                              ? formatIstTime(parseMs(opp.data_timestamp_utc))
                              : "Unavailable"}{" "}
                            · {opp?.data_freshness ?? a.data_quality}
                          </span>
                        </div>
                      </div>

                      {expiresAt !== null && a.decision === "CANDIDATE" && (
                        <div className="text-[11px] font-mono">
                          <TtlCountdown expiresAtMs={expiresAt} label="Staging window" />
                        </div>
                      )}

                      {a.strategy_candidates.length > 0 && (
                        <div className="space-y-1.5 border-t border-terminal-border pt-2.5">
                          <div className="text-[11px] font-mono font-semibold uppercase text-terminal-muted">
                            Strategy Candidates
                          </div>
                          {a.strategy_candidates.map((c) => (
                            <div
                              key={c.strategy_code}
                              className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-xs space-y-1"
                            >
                              <div className="flex justify-between gap-2 font-mono font-semibold text-info">
                                <span className="inline-flex items-center gap-1">
                                  {c.strategy_code === "EXPIRY_GAMMA_BLAST" && (
                                    <Zap className="w-3.5 h-3.5 text-violet-700 shrink-0" aria-hidden="true" />
                                  )}
                                  {c.strategy_code}
                                </span>
                                <span>
                                  {c.trading_style} · TTL {c.ttl_seconds}s
                                </span>
                              </div>
                              <div className="text-terminal-secondary">{c.rationale}</div>
                              <div className="text-[11px] font-medium text-warn">
                                Invalidation: {c.invalidation_rule}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}

                      <ConsensusPanel item={item} />

                      {renderMlAndRagPanel(item)}

                      {a.risk_flags.length > 0 && (
                        <div className="text-[11px] font-mono font-medium text-warn bg-warn-bg border border-warn-border rounded px-2 py-1 break-words">
                          Flags: {a.risk_flags.join(", ")}
                        </div>
                      )}

                      {stageErrors[key] && (
                        <div role="alert" className="rounded-md border border-loss-border bg-loss-bg text-loss px-3 py-2 text-xs">
                          {stageErrors[key]}
                        </div>
                      )}
                      {renderStagedResult(key)}

                      {a.decision === "CANDIDATE" && (
                        <div className="flex flex-wrap items-center gap-2">
                          {expired && !staged[key] ? (
                            <>
                              <span className="text-xs font-semibold text-loss">Expired — staging disabled</span>
                              <Button
                                variant="outline"
                                busy={scanningScope === a.instrument.toUpperCase()}
                                busyLabel="Rescanning…"
                                disabled={loading}
                                onClick={() => void runScan([a.instrument], true)}
                              >
                                Rescan {a.instrument}
                              </Button>
                            </>
                          ) : (
                            <Button
                              variant="primary"
                              busy={stagingKey === key}
                              busyLabel="Staging…"
                              disabled={stagingKey !== null || Boolean(staged[key]) || opp?.capital_feasible === false}
                              onClick={() => setStageTarget({ kind: "analysis", item })}
                              className="flex-1"
                            >
                              {staged[key]
                                ? "Proposal Staged"
                                : opp?.capital_feasible === false
                                  ? "Exceeds Risk Budget"
                                  : "Stage Risk-Checked Proposal"}
                            </Button>
                          )}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>

      <ConfirmAction
        open={stageTarget !== null}
        title={
          stageTarget?.kind === "candidate"
            ? `Stage proposal for ${stageTarget.cand.underlying_name}?`
            : stageTarget
              ? `Stage proposal for ${stageTarget.item.analysis.instrument}?`
              : "Stage proposal?"
        }
        tone="default"
        confirmLabel="Stage proposal (no order yet)"
        busy={stagingKey !== null}
        requireCheckboxLabel="I understand staging only creates a proposal; a separate approval on /approvals is required before any order."
        body={stageModalBody()}
        onConfirm={() => void confirmStage()}
        onCancel={() => setStageTarget(null)}
      />
    </AppShell>
  );
}

export default function AIScannerPage() {
  return (
    <Suspense
      fallback={
        <AppShell>
          <div className="terminal-card p-4">
            <SkeletonRows rows={6} />
          </div>
        </AppShell>
      }
    >
      <AIScannerContent />
    </Suspense>
  );
}

function asObj(val: unknown): Record<string, unknown> | null {
  return typeof val === "object" && val !== null ? (val as Record<string, unknown>) : null;
}

function numField(obj: Record<string, unknown> | null, key: string): number | null {
  const v = obj?.[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

function strField(obj: Record<string, unknown> | null, key: string): string | null {
  const v = obj?.[key];
  return typeof v === "string" && v.length > 0 ? v : null;
}

function analogDateRange(mem: Record<string, unknown> | null): string {
  const analogs = Array.isArray(mem?.analogs) ? mem.analogs : [];
  const dates: number[] = [];
  for (const entry of analogs) {
    const rec = asObj(entry);
    if (!rec) continue;
    for (const key of ["trade_date", "entry_ts", "exit_ts", "created_at", "date", "feature_ts"]) {
      const raw = rec[key];
      if (typeof raw === "string") {
        const ms = new Date(raw).getTime();
        if (Number.isFinite(ms)) dates.push(ms);
        break;
      }
    }
  }
  if (dates.length === 0) return "Unavailable";
  const fmt = (ms: number) =>
    new Intl.DateTimeFormat("en-IN", { timeZone: "Asia/Kolkata", day: "2-digit", month: "short", year: "numeric" }).format(new Date(ms));
  const lo = Math.min(...dates);
  const hi = Math.max(...dates);
  return lo === hi ? fmt(lo) : `${fmt(lo)} – ${fmt(hi)}`;
}

function renderMlAndRagPanel(item: unknown) {
  const rec = asObj(item);
  if (!rec) return null;
  const opp = asObj(rec.opportunity);
  const mlPred = asObj(rec.ml_prediction);
  const mem = asObj(rec.trade_memory);

  const rawProb = numField(mlPred, "win_prob_pct") ?? numField(opp, "ml_win_prob_pct");
  const mlDelta = numField(mlPred, "quality_delta") ?? numField(opp, "ml_quality_delta");
  const mlActive = mlPred?.model_active === true;
  const shadowMode = mlPred?.shadow_mode === true;
  const modelVersion = strField(mlPred, "model_version");
  const oosAuc = numField(mlPred, "oos_roc_auc");
  const brier = numField(mlPred, "brier_score");
  const trainingWindow = strField(mlPred, "training_window") ?? strField(mlPred, "trained_at");
  const sampleCount = numField(mlPred, "sample_count");
  const promotionBlockers = Array.isArray(mlPred?.promotion_blockers)
    ? (mlPred.promotion_blockers as unknown[]).filter((b): b is string => typeof b === "string")
    : [];
  const driversRaw = Array.isArray(mlPred?.top_drivers) ? mlPred.top_drivers : [];

  const memCount = numField(mem, "analog_count") ?? 0;
  const memWinRate = numField(mem, "analog_win_rate_pct");
  const memAvgPnl = numField(mem, "analog_avg_pnl_inr");
  const corpus = strField(mem, "corpus");

  if (rawProb === null && memCount === 0) return null;

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-[11px] font-mono space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {rawProb !== null && (
          <span className="font-semibold text-profit">
            LightGBM Win Prob: {rawProb.toFixed(1)}%
            {mlDelta !== null ? ` (${mlDelta >= 0 ? "+" : ""}${mlDelta.toFixed(2)} pts)` : ""}
            {shadowMode ? " [SHADOW — does not affect score]" : mlActive ? "" : " [Fallback prior]"}
          </span>
        )}
        {memCount > 0 && (
          <span className="text-info">
            RAG Trade Memory: {memCount} analog{memCount > 1 ? "s" : ""}
            {memWinRate !== null ? ` · ${memWinRate.toFixed(0)}% WR (n=${memCount})` : ""}
            {memAvgPnl !== null ? ` · Avg ${formatInr(memAvgPnl, 0, { signed: true })}` : ""}
          </span>
        )}
      </div>
      <dl className="grid grid-cols-1 sm:grid-cols-2 gap-x-4 gap-y-0.5 text-terminal-secondary">
        <div>Model version: {modelVersion ?? "Unavailable"}</div>
        <div>Training window: {trainingWindow ?? "Unavailable"}</div>
        <div>
          OOS ROC-AUC: {oosAuc !== null ? oosAuc.toFixed(3) : "Unavailable"}
          {sampleCount !== null ? ` (n=${sampleCount})` : ""}
        </div>
        <div>Calibration (Brier): {brier !== null ? brier.toFixed(3) : "Unavailable"}</div>
        <div>Analog range: {memCount > 0 ? analogDateRange(mem) : "Unavailable"}</div>
        <div>Corpus: {corpus ?? "Unavailable"}</div>
      </dl>
      {promotionBlockers.length > 0 && (
        <div className="text-warn">
          Promotion blockers: {promotionBlockers.join("; ")}
        </div>
      )}
      {driversRaw.length > 0 && (
        <div className="text-terminal-muted">
          ML Drivers:{" "}
          {driversRaw
            .slice(0, 3)
            .map((d) => {
              const drv = asObj(d);
              if (!drv || typeof drv.feature !== "string") return "";
              const imp = typeof drv.impact_logit === "number" ? drv.impact_logit : 0;
              return `${drv.feature} (${imp >= 0 ? "+" : ""}${imp.toFixed(2)})`;
            })
            .filter(Boolean)
            .join(" · ")}
        </div>
      )}
    </div>
  );
}
