"use client";

import React, { Suspense, useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Filter, Radar, Zap } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { GammaBlastBadge } from "@/components/common/GammaBlastBadge";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatNumber } from "@/lib/format";
import type { ScreenerItem, ScreenerResponse } from "@/types/v2";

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

function formatNum(val: string | number | null | undefined, digits = 2): string {
  return formatNumber(val, digits);
}

function AIScannerContent() {
  const searchParams = useSearchParams();
  const notificationId = searchParams.get("notification_id");
  const analysisIdParam = searchParams.get("analysis_id");
  const instrumentParam = searchParams.get("instrument")?.trim().toUpperCase() || null;
  const strategyParam = searchParams.get("strategy_code")?.trim().toUpperCase() || null;
  const candidateIdParam = searchParams.get("candidate_id");
  const sourceParam = searchParams.get("source");
  const alertTypeParam = searchParams.get("alert_type");
  const openedFromNotification = Boolean(
    notificationId || analysisIdParam || instrumentParam || strategyParam
  );

  const { activeProvenance } = useTerminal();
  const [activeTab, setActiveTab] = useState<"AI" | "SCREENER">("AI");
  const [results, setResults] = useState<ScanResultItem[]>([]);
  const [openedCandidate, setOpenedCandidate] = useState<StrategyCandidateRow | null>(null);
  const [screenerItems, setScreenerItems] = useState<ScreenerItem[]>([]);
  const [assetFilter, setAssetFilter] = useState<"ALL" | "OPTIONS" | "FUTURES" | "EQUITY">("ALL");
  const [holdingModeChoice, setHoldingModeChoice] = useState<Record<string, "INTRADAY" | "SWING">>({});
  const [initialLoading, setInitialLoading] = useState(false);
  const [scanningScope, setScanningScope] = useState<string | null>(null);
  const [screenerLoading, setScreenerLoading] = useState(false);
  const loading = scanningScope !== null;
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const loadOpenedContext = useCallback(async () => {
    if (!getStoredAccessToken()) {
      if (openedFromNotification) {
        setError("Sign in on /login to view this trade suggestion and run AI market scans.");
      }
      return;
    }

    setInitialLoading(true);
    setError(null);
    try {
      if (notificationId) {
        apiRequest(`/notifications/${encodeURIComponent(notificationId)}/read`, {
          method: "POST",
        }).catch(() => {});
      }

      const [latestRes, exactAnalysis, candidatesRes] = await Promise.all([
        apiRequest<{ count: number; results: ScanResultItem[] }>("/ai/analyses/latest?limit=10").catch(
          () => ({ count: 0, results: [] as ScanResultItem[] })
        ),
        analysisIdParam
          ? apiRequest<ScanResultItem>(`/ai/analyses/${encodeURIComponent(analysisIdParam)}`).catch(
              () => null
            )
          : Promise.resolve(null),
        instrumentParam
          ? apiRequest<StrategyCandidateRow[]>(
              `/strategies/candidates?underlying=${encodeURIComponent(instrumentParam)}&limit=10`
            ).catch(() => [] as StrategyCandidateRow[])
          : Promise.resolve([] as StrategyCandidateRow[]),
      ]);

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

  async function stageFromAnalysis(analysisId: string, strategyCode?: string | null) {
    setNotice(null);
    const chosenMode = holdingModeChoice[analysisId];
    try {
      const res = await apiRequest<{ proposal_id: string; trading_symbol: string; strategy_code: string }>(
        `/ai/analyses/${analysisId}/stage-proposal`,
        {
          method: "POST",
          body: JSON.stringify({
            ...(strategyCode ? { strategy_code: strategyCode } : {}),
            ...(chosenMode ? { holding_mode: chosenMode } : {}),
          }),
        }
      );
      setNotice(`Staged ${res.strategy_code} proposal for ${res.trading_symbol} on /approvals.`);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Could not stage proposal");
    }
  }

  async function stageFromCandidate(cand: StrategyCandidateRow) {
    setNotice(null);
    const legs = cand.legs_spec ?? [];
    if (legs.length === 0) {
      setNotice("No tradable legs stored on this candidate — run a live scan to refresh legs.");
      return;
    }
    try {
      const firstLeg = legs[0];
      const res = await apiRequest<{ id: string; trading_symbol: string }>("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: firstLeg.trading_symbol,
          strategy_code: cand.strategy_code || "LONG_CALL_MOMENTUM",
          side: firstLeg.side,
          order_type: "LIMIT",
          stop_loss_price: cand.stop_loss_price || undefined,
          target_price: cand.target_price || undefined,
          ttl_seconds: cand.holding_mode === "SWING" ? 300 : 120,
          legs: legs.length > 1 ? legs : undefined,
          max_loss_per_lot_inr: legs.length > 1 && cand.max_loss_per_lot_inr ? cand.max_loss_per_lot_inr : undefined,
        }),
      });
      setNotice(`Proposal staged for ${res.trading_symbol} (${res.id.slice(0, 8)}) — review on /approvals.`);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Could not stage proposal from strategy setup");
    }
  }

  async function loadScreener(nextFilter: "ALL" | "OPTIONS" | "FUTURES" | "EQUITY" = assetFilter) {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login to run the Multi-Asset Screener.");
      return;
    }
    setScreenerLoading(true);
    setError(null);
    try {
      const res = await apiRequest<ScreenerResponse>(
        `/market/screener?asset_class=${nextFilter}&timeframe=5m`
      );
      setScreenerItems(res.items);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Screener request failed");
    } finally {
      setScreenerLoading(false);
    }
  }

  async function runScan(targetInstruments?: string[], forceRefresh = false) {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login as TRADER or ADMIN to execute AI market scans.");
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

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="AI Market Scanner"
          subtitle="Multi-agent evaluation gated by Independent Validation — sorted by validated opportunity quality, not raw confidence"
          badge={
            <ProvenanceBadge
              label={
                results[0]?.opportunity?.data_freshness === "STALE"
                  ? "STALE"
                  : activeProvenance
              }
            />
          }
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <div className="inline-flex rounded-md border border-terminal-border bg-terminal-surface p-0.5 text-xs font-mono">
                <button
                  type="button"
                  onClick={() => setActiveTab("AI")}
                  className={`px-2.5 py-1 rounded ${
                    activeTab === "AI" ? "bg-terminal-panel text-sky-700 font-semibold shadow-panel" : "text-terminal-muted"
                  }`}
                >
                  AI Multi-Agent
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setActiveTab("SCREENER");
                    if (screenerItems.length === 0) void loadScreener();
                  }}
                  className={`px-2.5 py-1 rounded ${
                    activeTab === "SCREENER" ? "bg-terminal-panel text-sky-700 font-semibold shadow-panel" : "text-terminal-muted"
                  }`}
                >
                  Multi-Asset Screener
                </button>
              </div>
              <button
                type="button"
                onClick={activeTab === "SCREENER" ? () => loadScreener() : () => void runScan()}
                disabled={loading || screenerLoading}
                className="inline-flex items-center gap-2 px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-xs font-semibold text-white shadow-panel transition-colors"
              >
                <Radar className="w-3.5 h-3.5" aria-hidden="true" />
                <span>
                  {activeTab === "SCREENER"
                    ? screenerLoading
                      ? "Scanning Screener..."
                      : "Scan Multi-Asset Screener"
                    : scanningScope === "ALL"
                      ? "Scanning..."
                      : "Run Multi-Agent Scan"}
                </span>
              </button>
            </div>
          }
        />

        {error && <NoticeBanner message={error} tone="warning" />}
        {notice && <NoticeBanner message={notice} tone="info" />}

        {activeTab === "SCREENER" ? (
          <div className="space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 terminal-card p-3">
              <div className="flex items-center gap-2 text-xs font-mono text-terminal-muted">
                <Filter className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Asset Class Filter:</span>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {(["ALL", "OPTIONS", "FUTURES", "EQUITY"] as const).map((cls) => (
                  <button
                    key={cls}
                    type="button"
                    onClick={() => {
                      setAssetFilter(cls);
                      void loadScreener(cls);
                    }}
                    className={`px-2.5 py-1 rounded text-xs font-mono font-semibold border transition-colors ${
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

            {screenerItems.length === 0 ? (
              <EmptyState
                icon={Radar}
                title="Deterministic Multi-Asset Screener"
                description="Scans NIFTY, BANKNIFTY, FINNIFTY, RELIANCE, and TCS across Options, Futures, and Cash Equity using MTF confluence, OI buildup, Order Flow, Volume Profile, and capital feasibility."
              />
            ) : (
              <div className="terminal-card overflow-x-auto">
                <table className="w-full text-left text-xs font-mono tabular-nums">
                  <thead className="terminal-table-head">
                    <tr>
                      <th className="px-3 py-2.5">Underlying</th>
                      <th className="px-3 py-2.5">Spot / Regime</th>
                      <th className="px-3 py-2.5">MTF Score</th>
                      <th className="px-3 py-2.5">OI / Order Flow</th>
                      <th className="px-3 py-2.5">Top Setup</th>
                      <th className="px-3 py-2.5">R:R / Risk</th>
                      <th className="px-3 py-2.5">Capital Fit</th>
                      <th className="px-3 py-2.5">Score</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-terminal-border">
                    {screenerItems.map((it) => (
                      <tr key={it.underlying_name} className="hover:bg-terminal-surface/60">
                        <td className="px-3 py-2.5 font-bold text-terminal-text">
                          <div>{it.underlying_name}</div>
                          <div className="flex flex-wrap items-center gap-1 mt-0.5">
                            <ProvenanceBadge label={it.provenance} />
                            <GammaBlastBadge signal={it.gamma_blast} compact />
                          </div>
                        </td>
                        <td className="px-3 py-2.5 text-terminal-secondary">
                          <div>₹{it.spot_price}</div>
                          <div className="text-[10px] text-terminal-muted">{it.regime}</div>
                        </td>
                        <td className="px-3 py-2.5">
                          <span
                            className={`font-semibold ${
                              it.mtf_bias === "BULLISH"
                                ? "text-emerald-700"
                                : it.mtf_bias === "BEARISH"
                                  ? "text-rose-700"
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
                          <div className="text-[10px] text-rose-700">
                            MaxLoss ₹{it.top_max_loss_inr ?? "-"}
                          </div>
                        </td>
                        <td className="px-3 py-2.5">
                          <span
                            className={`px-2 py-0.5 rounded border text-[10px] font-semibold ${
                              it.capital_feasible
                                ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                : "border-amber-200 bg-amber-50 text-amber-800"
                            }`}
                          >
                            {it.capital_feasible ? "FITS" : "LOW CAP"}
                          </span>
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
          <div className="terminal-card p-8 text-center text-xs font-mono text-terminal-muted">
            Loading trade suggestion &amp; recent AI scanner analyses...
          </div>
        ) : results.length === 0 && !openedCandidate && !error ? (
          <EmptyState
            icon={Radar}
            title="Ready to Run Multi-Agent Scan"
            description="Run a scan across NIFTY, BANKNIFTY, and FINNIFTY to inspect market regime, independent validation verdicts, and invalidation-bound strategy candidates."
          />
        ) : (
          <div className="space-y-4">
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
                      <span
                        className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                          openedCandidate.capital_feasible
                            ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                            : "border-amber-200 bg-amber-50 text-amber-800"
                        }`}
                      >
                        {openedCandidate.capital_feasible ? "FITS RISK BUDGET" : "EXCEEDS RISK BUDGET"}
                      </span>
                    )}
                    <span className="text-[11px] font-mono font-semibold px-2 py-0.5 rounded border border-emerald-200 bg-emerald-50 text-emerald-800">
                      {openedCandidate.status}
                    </span>
                  </div>
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-[11px] font-mono tabular-nums">
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Entry: </span>
                    <span className="text-terminal-text font-semibold">
                      ₹{formatNum(openedCandidate.proposed_entry_price, 2)}
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">SL / Target: </span>
                    <span className="text-rose-700 font-semibold">
                      ₹{formatNum(openedCandidate.stop_loss_price, 2)}
                    </span>
                    {" / "}
                    <span className="text-emerald-700 font-semibold">
                      ₹{formatNum(openedCandidate.target_price, 2)}
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Max Loss / R:R: </span>
                    <span className="text-terminal-text font-semibold">
                      ₹{formatNum(openedCandidate.max_loss_per_lot_inr, 2)} (
                      {openedCandidate.reward_to_risk ?? "-"})
                    </span>
                  </div>
                  <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                    <span className="text-terminal-muted">Est. Margin: </span>
                    <span className="text-terminal-text font-semibold">
                      ₹{formatNum(openedCandidate.estimated_margin_per_lot_inr, 2)}
                    </span>
                  </div>
                </div>

                {openedCandidate.capital_feasible === false && openedCandidate.sizing_note && (
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50/80 px-3 py-2 text-[11px] text-amber-900">
                    <span>
                      Risk Gate Note: {openedCandidate.sizing_note}. Increase capital or risk % to stage 1 lot.
                    </span>
                    <Link href="/risk" className="font-semibold text-amber-900 underline shrink-0">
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
                        {leg.side} {leg.lot_size} {leg.trading_symbol} @ ₹{leg.entry_price ?? "-"}
                      </span>
                    ))}
                  </div>
                )}

                <div className="flex flex-wrap items-center gap-2 pt-1">
                  <button
                    type="button"
                    disabled={openedCandidate.capital_feasible === false}
                    title={openedCandidate.sizing_note || undefined}
                    onClick={() => void stageFromCandidate(openedCandidate)}
                    className="px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 disabled:opacity-50 disabled:cursor-not-allowed text-white text-xs font-semibold transition-colors"
                  >
                    {openedCandidate.capital_feasible === false
                      ? "Exceeds Risk Budget"
                      : "Stage Risk-Checked Proposal"}
                  </button>
                  <button
                    type="button"
                    disabled={loading}
                    onClick={() => void runScan([openedCandidate.underlying_name], true)}
                    className="px-3 py-1.5 rounded-md border border-sky-300 bg-sky-50 hover:bg-sky-100 text-sky-800 text-xs font-semibold disabled:opacity-60 transition-colors"
                  >
                    {scanningScope === openedCandidate.underlying_name.toUpperCase()
                      ? `Scanning ${openedCandidate.underlying_name}...`
                      : `Run Live AI Scan (${openedCandidate.underlying_name})`}
                  </button>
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
                  const isHighlighted =
                    Boolean(analysisIdParam && a.analysis_id === analysisIdParam) ||
                    Boolean(
                      !analysisIdParam &&
                        instrumentParam &&
                        a.instrument.toUpperCase() === instrumentParam
                    );
                  const decisionStyle =
                    a.decision === "CANDIDATE"
                      ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                      : a.decision === "REJECT"
                        ? "border-rose-200 bg-rose-50 text-rose-800"
                        : "border-amber-200 bg-amber-50 text-amber-800";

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
                            <span
                              className={`text-[10px] font-mono font-semibold px-1.5 py-0.5 rounded border ${
                                opp.capital_feasible
                                  ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                                  : "border-amber-200 bg-amber-50 text-amber-800"
                              }`}
                            >
                              {opp.capital_feasible ? "FITS BUDGET" : "EXCEEDS BUDGET"}
                            </span>
                          )}
                          <span
                            className={`text-[11px] font-mono font-semibold px-2 py-0.5 rounded border ${decisionStyle}`}
                          >
                            {a.decision}
                          </span>
                        </div>
                      </div>

                      <p className="text-xs text-terminal-secondary leading-relaxed">{a.explanation}</p>

                      {opp?.capital_feasible === false && opp.sizing_note && (
                        <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50/80 px-2.5 py-1.5 text-[11px] text-amber-900">
                          <span>Risk Gate: {opp.sizing_note}</span>
                          <Link href="/risk" className="font-semibold text-amber-900 underline shrink-0">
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
                          <span className="text-rose-700 font-semibold">
                            {formatInr(opp?.stop_loss_price)}
                          </span>
                          {" / "}
                          <span className="text-emerald-700 font-semibold">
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
                          <span className="text-sky-700 font-semibold">
                            {item.validation_verdict} · {opp?.risk_validation ?? "WAIT"}
                          </span>
                        </div>
                        <div className="rounded-md bg-terminal-bg border border-terminal-border p-2">
                          <span className="text-terminal-muted">Freshness / TTL: </span>
                          <span className="text-terminal-text font-semibold">
                            {opp?.data_freshness ?? a.data_quality} · {opp?.proposal_ttl_seconds ?? 120}s
                          </span>
                        </div>
                      </div>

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
                              <div className="flex justify-between gap-2 font-mono font-semibold text-sky-800">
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
                              <div className="text-[11px] font-medium text-amber-800">
                                Invalidation: {c.invalidation_rule}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}

                      {item.consensus && (
                        <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-[11px] font-mono space-y-1">
                          <div className="flex items-center justify-between">
                            <span className="text-terminal-muted">7-Agent Consensus</span>
                            <span className="font-semibold text-sky-700 tabular-nums">
                              {item.consensus.consensus_bias} ({item.consensus.agreement_pct}% agree · Score{" "}
                              {formatNum(item.consensus.weighted_score, 2)})
                            </span>
                          </div>
                          {item.consensus.disagreements.length > 0 && (
                            <div className="text-amber-700">
                              Dissent: {item.consensus.disagreements.join(", ")}
                            </div>
                          )}
                        </div>
                      )}

                      {renderMlAndRagPanel(item)}

                      {a.risk_flags.length > 0 && (
                        <div className="text-[11px] font-mono font-medium text-amber-800 bg-amber-50 border border-amber-200 rounded px-2 py-1">
                          Flags: {a.risk_flags.join(", ")}
                        </div>
                      )}

                      {a.decision === "CANDIDATE" && (
                        <div className="flex items-center gap-2">
                          <select
                            aria-label="Staging holding mode"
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
                            className="terminal-input text-xs font-mono"
                          >
                            <option value="INTRADAY">INTRADAY</option>
                            <option value="SWING">SWING</option>
                          </select>
                          <button
                            type="button"
                            onClick={() => stageFromAnalysis(a.analysis_id, opp?.strategy_code)}
                            className="flex-1 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 text-white text-xs font-semibold transition-colors"
                          >
                            Stage Risk-Checked Proposal
                          </button>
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
    </AppShell>
  );
}

export default function AIScannerPage() {
  return (
    <Suspense
      fallback={
        <AppShell>
          <div className="terminal-card p-8 text-center text-xs font-mono text-terminal-muted">
            Loading AI Market Scanner...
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

function renderMlAndRagPanel(item: unknown) {
  const rec = asObj(item);
  if (!rec) return null;
  const opp = asObj(rec.opportunity);
  const mlPred = asObj(rec.ml_prediction);
  const mem = asObj(rec.trade_memory);

  const rawProb =
    typeof mlPred?.win_prob_pct === "number"
      ? mlPred.win_prob_pct
      : typeof opp?.ml_win_prob_pct === "number"
        ? opp.ml_win_prob_pct
        : null;
  const mlDelta =
    typeof mlPred?.quality_delta === "number"
      ? mlPred.quality_delta
      : typeof opp?.ml_quality_delta === "number"
        ? opp.ml_quality_delta
        : null;
  const mlActive = mlPred?.model_active === true;
  const driversRaw = Array.isArray(mlPred?.top_drivers) ? mlPred.top_drivers : [];

  const memCount = typeof mem?.analog_count === "number" ? mem.analog_count : 0;
  const memWinRate = typeof mem?.analog_win_rate_pct === "number" ? mem.analog_win_rate_pct : null;
  const memAvgPnl = typeof mem?.analog_avg_pnl_inr === "number" ? mem.analog_avg_pnl_inr : null;

  if (rawProb === null && memCount === 0) return null;

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 text-[11px] font-mono space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        {rawProb !== null && (
          <span className="font-semibold text-emerald-700">
            LightGBM Win Prob: {rawProb.toFixed(1)}%
            {mlDelta !== null ? ` (${mlDelta >= 0 ? "+" : ""}${mlDelta.toFixed(2)} pts)` : ""}
            {!mlActive ? " [Fallback]" : ""}
          </span>
        )}
        {memCount > 0 && (
          <span className="text-sky-700">
            RAG Trade Memory: {memCount} analog{memCount > 1 ? "s" : ""}
            {memWinRate !== null ? ` · ${memWinRate.toFixed(0)}% WR` : ""}
            {memAvgPnl !== null ? ` · Avg ₹${memAvgPnl.toFixed(0)}` : ""}
          </span>
        )}
      </div>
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
