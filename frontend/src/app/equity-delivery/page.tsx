"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bot,
  Brain,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  Filter,
  Layers,
  MessageSquare,
  Newspaper,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  TrendingUp,
  XCircle,
} from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { useTerminal } from "@/components/common/TerminalProvider";
import { EmptyState, NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken, subscribeAuthChanges } from "@/lib/api";
import { formatInr } from "@/lib/format";
import type { DataProvenance } from "@/types/trading";

type Horizon = "SWING" | "POSITIONAL" | "BREAKOUT_RADAR";
type ExecutionMode = "PAPER" | "LIVE";

interface FactorBreakdown {
  technical: number;
  volume_delivery: number;
  sector_regime: number;
  fundamental: number;
  news_sentiment: number;
  nim_adjustment?: number;
  regime_label?: string;
}

interface DeliveryAgentReport {
  agent_key: string;
  name: string;
  specialty: string;
  bias: string;
  confidence: number;
  summary: string;
  observations: string[];
  warnings: string[];
  model_id: string | null;
  latency_ms: number;
  used_nim: boolean;
  verdict?: string | null;
  invalidation_rule?: string;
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
  latest_output: DeliveryAgentReport | null;
}

interface LiveNewsHeadline {
  title: string;
  url?: string;
  source?: string;
  published_at?: string;
  sentiment?: string;
  hits?: string[];
}

interface SocialPostItem {
  platform?: string;
  community?: string;
  text?: string;
  sentiment?: string;
  url?: string;
}

interface SocialMetrics {
  news_score?: number;
  social_score?: number;
  buzz_score?: number;
  news_count?: number;
  social_mentions?: number;
  reddit_mentions?: number;
  stocktwits_mentions?: number;
  hard_positive_catalyst?: boolean;
  hard_negative_catalyst?: boolean;
  pump_trap_risk?: boolean;
  hype_score?: number;
  source_status?: string;
  social_posts?: SocialPostItem[];
}

interface AIThesis {
  supporting_evidence?: string[];
  risk_flags?: string[];
  catalyst_summary?: string;
  ai_verdict?: string;
  nim_model_used?: string | null;
  confluence_factors?: number;
  daily_change_pct?: number;
  bb_width_pct?: number | null;
  volume_surge_ratio?: number | null;
  circuit_guarded?: boolean;
  invalidation_rule?: string;
  agreement_pct?: number;
  contradictions?: string[];
  live_news?: LiveNewsHeadline[];
  social_metrics?: SocialMetrics;
  agent_committee?: DeliveryAgentReport[];
}

interface DeliverySignal {
  id: string;
  symbol: string;
  trading_symbol: string;
  exchange: string;
  sector: string;
  horizon: Horizon;
  ai_score: number;
  conviction: "HIGH" | "MEDIUM" | "LOW";
  data_provenance: DataProvenance;
  factor_breakdown: FactorBreakdown;
  ai_thesis: AIThesis;
  entry_price: number;
  live_ltp?: number;
  live_change_pct?: number | null;
  stop_loss: number;
  target_1: number;
  target_2: number;
  atr_14: number;
  suggested_qty: number;
  max_risk_amount: number;
  reward_risk_t1: number;
  reward_risk_t2: number;
  status: "PENDING" | "APPROVED" | "REJECTED" | "EXPIRED";
  rationale: string;
}

interface DeliveryPosition {
  id: string;
  symbol: string;
  trading_symbol: string;
  sector: string;
  horizon: Horizon;
  mode: ExecutionMode;
  product_type: string;
  initial_qty: number;
  qty: number;
  avg_price: number;
  current_price: number;
  highest_price: number;
  initial_stop_loss: number;
  stop_loss: number;
  trailing_sl: number;
  target_1: number;
  target_2: number;
  t1_hit: boolean;
  unrealized_pnl: number;
  realized_pnl: number;
  broker_order_id: string | null;
  exit_reason: string | null;
  status: "OPEN" | "CLOSED";
}

function FactorPill({ label, value }: { label: string; value: number }) {
  const tone =
    value >= 75
      ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300 border-emerald-500/30"
      : value >= 55
        ? "bg-sky-500/15 text-sky-700 dark:text-sky-300 border-sky-500/30"
        : "bg-amber-500/15 text-amber-700 dark:text-amber-300 border-amber-500/30";
  return (
    <span className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-[10px] font-mono ${tone}`}>
      <span>{label}</span>
      <strong>{Math.round(value)}</strong>
    </span>
  );
}

export default function EquityDeliveryPage() {
  const { setActiveProvenance } = useTerminal();
  const [horizon, setHorizon] = useState<Horizon>("SWING");
  const [mode, setMode] = useState<ExecutionMode>("PAPER");
  const [sectorFilter, setSectorFilter] = useState<string>("");
  const [sectors, setSectors] = useState<string[]>([]);
  const [watchlistInput, setWatchlistInput] = useState<string>("");
  const [capitalInr, setCapitalInr] = useState<number>(500000);
  const [signals, setSignals] = useState<DeliverySignal[]>([]);
  const [positions, setPositions] = useState<DeliveryPosition[]>([]);
  const [deliveryAgents, setDeliveryAgents] = useState<DeliveryAgentCard[]>([]);
  const [showCommittee, setShowCommittee] = useState(true);
  const [analyzeSymbol, setAnalyzeSymbol] = useState("");
  const [analyzingSym, setAnalyzingSym] = useState(false);
  const [qtyOverrides, setQtyOverrides] = useState<Record<string, number>>({});
  const [expandedId, setExpandedId] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [monitoring, setMonitoring] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [lastSyncedIst, setLastSyncedIst] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ message: string; tone: "info" | "warning" | "error" | "success" } | null>(null);

  const loadData = useCallback(async (showSpinner = true) => {
    if (!getStoredAccessToken()) {
      setNotice({
        message: "Sign in at /login to load live AI Equity Delivery signals and place CNC orders.",
        tone: "warning",
      });
      return;
    }
    if (showSpinner) setLoading(true);
    try {
      const qs = new URLSearchParams({ horizon });
      if (sectorFilter) qs.set("sector", sectorFilter);
      const [sigRes, posRes, secRes, agRes] = await Promise.all([
        apiRequest<{ signals: DeliverySignal[] }>(`/equity-delivery/signals?${qs.toString()}`),
        apiRequest<{ positions: DeliveryPosition[] }>("/equity-delivery/positions"),
        apiRequest<{ sectors: string[] }>(`/equity-delivery/sectors?horizon=${horizon}`),
        apiRequest<{ agents: DeliveryAgentCard[] }>("/equity-delivery/agents").catch(() => ({ agents: [] })),
      ]);
      const loadedSignals = sigRes.signals || [];
      setSignals(loadedSignals);
      setPositions(posRes.positions || []);
      setSectors(secRes.sectors || []);
      setDeliveryAgents(agRes.agents || []);
      if (loadedSignals[0]?.data_provenance) {
        setActiveProvenance(loadedSignals[0].data_provenance);
      }
      setLastSyncedIst(
        new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
      );
      setNotice(null);
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "Failed to load Equity Delivery data";
      setNotice({ message: msg, tone: "error" });
    } finally {
      if (showSpinner) setLoading(false);
    }
  }, [horizon, sectorFilter, setActiveProvenance]);

  const { connected: wsConnected } = useLiveStream(["market:quotes", "positions:updates"], {
    onMessage: useCallback(
      (msg: LiveStreamMessage) => {
        if (msg.channel === "market:quotes" && msg.event_type === "QUOTE_UPDATE") {
          const p = msg.payload;
          const und = typeof p.underlying_name === "string" ? p.underlying_name.toUpperCase() : "";
          const tSym = typeof p.trading_symbol === "string" ? p.trading_symbol.toUpperCase() : "";
          const ltp = Number(p.ltp);
          if (!Number.isFinite(ltp) || ltp <= 0 || (!und && !tSym)) return;
          const chgPct = p.change_pct != null ? Number(p.change_pct) : null;

          setSignals((prev) =>
            prev.map((sig) => {
              const sSym = sig.symbol.toUpperCase();
              const match = sSym === und || `${sSym}-EQ` === tSym;
              if (!match) return sig;
              return {
                ...sig,
                live_ltp: ltp,
                live_change_pct: Number.isFinite(chgPct) ? chgPct : sig.live_change_pct,
              };
            })
          );
          setPositions((prev) =>
            prev.map((pos) => {
              if (pos.status !== "OPEN") return pos;
              const pSym = pos.symbol.toUpperCase();
              const match = pSym === und || `${pSym}-EQ` === tSym;
              if (!match) return pos;
              const pnl = (ltp - pos.avg_price) * pos.qty;
              return {
                ...pos,
                current_price: ltp,
                highest_price: Math.max(pos.highest_price, ltp),
                unrealized_pnl: Number(pnl.toFixed(2)),
              };
            })
          );
          setLastSyncedIst(
            new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
          );
          return;
        }

        if (msg.channel === "positions:updates") {
          const p = msg.payload;
          const delMtm = Array.isArray(p.delivery_mtm)
            ? (p.delivery_mtm as Array<{
                id: string;
                current_price: number;
                highest_price: number;
                trailing_sl: number;
                unrealized_pnl: number;
                realized_pnl: number;
                t1_hit: boolean;
                qty: number;
              }>)
            : [];
          if (delMtm.length > 0) {
            const byId = new Map(delMtm.map((m) => [m.id, m]));
            setPositions((prev) =>
              prev.map((pos) => {
                const upd = byId.get(pos.id);
                return upd ? { ...pos, ...upd } : pos;
              })
            );
            setLastSyncedIst(
              new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
            );
          }
          const closedList = Array.isArray(p.live_closed) ? p.live_closed : [];
          if (closedList.length > 0) {
            void loadData(false);
          }
        }
      },
      [loadData]
    ),
  });

  useEffect(() => {
    void loadData(true);
    const timer = window.setInterval(() => {
      void loadData(false);
    }, 4000);
    const unsub = subscribeAuthChanges(() => {
      void loadData(true);
    });
    return () => {
      window.clearInterval(timer);
      unsub();
    };
  }, [loadData]);

  const handleScan = async () => {
    setScanning(true);
    setNotice(null);
    try {
      const customWatchlist = watchlistInput
        .split(",")
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);
      const res = await apiRequest<{ scanned: number; signals: DeliverySignal[] }>("/equity-delivery/scan", {
        method: "POST",
        body: JSON.stringify({
          horizon,
          sector_filter: sectorFilter || null,
          custom_watchlist: customWatchlist,
          min_score: 60,
          limit: 15,
          capital_inr: capitalInr,
          use_nim_ai: true,
        }),
      });
      setSignals(res.signals || []);
      setNotice({
        message: `AI Ensemble scan completed across NSE universe: ${res.scanned} high-conviction ${horizon} signals ranked.`,
        tone: "success",
      });
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "AI Delivery scan failed",
        tone: "error",
      });
    } finally {
      setScanning(false);
    }
  };

  const handleAnalyzeSymbol = async (e: React.FormEvent) => {
    e.preventDefault();
    const sym = analyzeSymbol.trim().toUpperCase().replace(/-EQ$/, "");
    if (!sym) return;
    setAnalyzingSym(true);
    setNotice(null);
    try {
      const res = await apiRequest<{ signal: DeliverySignal; agents: DeliveryAgentCard[] }>(
        `/equity-delivery/analyze/${encodeURIComponent(sym)}`,
        {
          method: "POST",
          body: JSON.stringify({
            horizon,
            capital_inr: capitalInr,
            use_nim_ai: true,
            refresh_sentiment: true,
          }),
        }
      );
      setDeliveryAgents(res.agents || []);
      setSignals((prev) => [res.signal, ...prev.filter((s) => s.id !== res.signal.id)]);
      setExpandedId(res.signal.id);
      setAnalyzeSymbol("");
      setNotice({
        message: `7-Agent Delivery Committee evaluated ${res.signal.symbol}: AI Score ${res.signal.ai_score.toFixed(1)} (${res.signal.ai_thesis?.ai_verdict || res.signal.conviction}).`,
        tone: "success",
      });
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : `Failed to analyze ${sym}`,
        tone: "error",
      });
    } finally {
      setAnalyzingSym(false);
    }
  };

  const handleApprove = async (sig: DeliverySignal) => {
    setBusyId(sig.id);
    setNotice(null);
    try {
      const override = qtyOverrides[sig.id];
      const res = await apiRequest<{ status: string; position: DeliveryPosition }>(
        `/equity-delivery/signals/${sig.id}/approve`,
        {
          method: "POST",
          body: JSON.stringify({
            mode,
            qty_override: override && override >= 1 ? override : null,
          }),
        }
      );
      setNotice({
        message: `${res.position.mode} CNC BUY placed for ${res.position.qty} ${res.position.trading_symbol} @ ${formatInr(res.position.avg_price)}`,
        tone: "success",
      });
      await loadData();
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to approve CNC order",
        tone: "error",
      });
    } finally {
      setBusyId(null);
    }
  };

  const handleReject = async (signalId: string) => {
    setBusyId(signalId);
    try {
      await apiRequest(`/equity-delivery/signals/${signalId}/reject`, { method: "POST" });
      await loadData();
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to reject signal",
        tone: "error",
      });
    } finally {
      setBusyId(null);
    }
  };

  const handleMonitorPositions = async () => {
    setMonitoring(true);
    try {
      const res = await apiRequest<{ summary: { checked: number; updated: number; closed: unknown[] }; positions: DeliveryPosition[] }>(
        "/equity-delivery/positions/monitor",
        { method: "POST" }
      );
      setPositions(res.positions || []);
      setNotice({
        message: `Monitored ${res.summary.checked} positions • ${res.summary.closed.length} exited on T2/Trailing SL.`,
        tone: "info",
      });
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to monitor positions",
        tone: "error",
      });
    } finally {
      setMonitoring(false);
    }
  };

  const handleExit = async (positionId: string) => {
    setBusyId(positionId);
    try {
      await apiRequest(`/equity-delivery/positions/${positionId}/exit`, { method: "POST" });
      setNotice({ message: "Equity Delivery position exited.", tone: "info" });
      await loadData();
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to exit position",
        tone: "error",
      });
    } finally {
      setBusyId(null);
    }
  };

  const metrics = useMemo(() => {
    const openPos = positions.filter((p) => p.status === "OPEN");
    const totalUnrealized = openPos.reduce((acc, p) => acc + Number(p.unrealized_pnl || 0), 0);
    const totalRealized = positions.reduce((acc, p) => acc + Number(p.realized_pnl || 0), 0);
    const deployedCapital = openPos.reduce((acc, p) => acc + Number(p.avg_price) * Number(p.qty), 0);
    const highConviction = signals.filter((s) => s.status === "PENDING" && s.ai_score >= 75).length;
    return { openCount: openPos.length, totalUnrealized, totalRealized, deployedCapital, highConviction };
  }, [positions, signals]);

  return (
    <AppShell>
      <div className="space-y-5">
        <PageHeader
          title="AI Equity Delivery (CNC)"
          subtitle="Multi-Factor AI Ensemble (Tech • Volume/Delivery% • Sector/Regime • Fundamentals • NIM AI) • ATR Sizing • Trailing SL & Staged T1/T2"
          badge={
            <div className="flex items-center gap-2">
              <ProvenanceBadge label={signals[0]?.data_provenance || "PAPER"} />
              <span className="inline-flex items-center gap-1.5 text-[11px] font-mono text-terminal-muted">
                <span
                  className={`w-1.5 h-1.5 rounded-full ${wsConnected ? "bg-emerald-500 animate-pulse" : "bg-amber-500"}`}
                />
                {wsConnected ? "Real-Time WS" : "Polling"}
                {lastSyncedIst ? ` · ${lastSyncedIst} IST` : ""}
              </span>
            </div>
          }
          actions={
            <div className="flex flex-wrap items-center gap-2">
              <div className="flex rounded-lg border border-terminal-border bg-terminal-surface p-0.5">
                {(
                  [
                    { id: "SWING", label: "Swing (3–15d)", activeCls: "bg-emerald-600 text-white" },
                    { id: "POSITIONAL", label: "Positional (2–12w)", activeCls: "bg-emerald-600 text-white" },
                    { id: "BREAKOUT_RADAR", label: "Breakout Radar (10%+)", activeCls: "bg-amber-600 text-white" },
                  ] as const
                ).map((h) => (
                  <button
                    key={h.id}
                    onClick={() => {
                      setHorizon(h.id);
                      setSectorFilter("");
                    }}
                    className={`px-3 py-1 text-xs font-semibold rounded-md transition ${
                      horizon === h.id
                        ? h.activeCls
                        : "text-terminal-muted hover:text-terminal-text"
                    }`}
                  >
                    {h.label}
                  </button>
                ))}
              </div>

              <div className="flex rounded-lg border border-terminal-border bg-terminal-surface p-0.5">
                {(["PAPER", "LIVE"] as ExecutionMode[]).map((m) => (
                  <button
                    key={m}
                    onClick={() => setMode(m)}
                    className={`px-3 py-1 text-xs font-semibold rounded-md transition ${
                      mode === m
                        ? m === "LIVE"
                          ? "bg-rose-600 text-white"
                          : "bg-sky-600 text-white"
                        : "text-terminal-muted hover:text-terminal-text"
                    }`}
                  >
                    {m === "LIVE" ? "Live CNC" : "Paper Mode"}
                  </button>
                ))}
              </div>

              <button
                onClick={handleScan}
                disabled={scanning}
                className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 px-3.5 py-1.5 text-xs font-semibold text-white transition"
              >
                <Sparkles className="w-3.5 h-3.5" />
                <span>{scanning ? "Scanning AI..." : "Run AI Scan"}</span>
              </button>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice.message} tone={notice.tone} />}

        {horizon === "BREAKOUT_RADAR" && (
          <NoticeBanner
            tone="info"
            message="Breakout Radar Guardrails Active: Scans liquid high-momentum small/mid-caps for VCP BB-Squeeze + Volume Surge. Risk capped at 0.5%/trade (8% max allocation) with Circuit-Proximity Penalty above +7% intraday move."
          />
        )}

        {/* Summary KPI Strip */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="terminal-card p-3.5">
            <div className="text-[11px] uppercase text-terminal-muted font-medium">High-Conviction Setups</div>
            <div className="text-xl font-bold text-terminal-text mt-1">{metrics.highConviction}</div>
            <div className="text-[11px] text-terminal-muted">AI Score ≥ 75 ({horizon})</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-[11px] uppercase text-terminal-muted font-medium">Open CNC Holdings</div>
            <div className="text-xl font-bold text-terminal-text mt-1">{metrics.openCount}</div>
            <div className="text-[11px] text-terminal-muted">Deployed {formatInr(metrics.deployedCapital)}</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-[11px] uppercase text-terminal-muted font-medium">Unrealized MTM</div>
            <div className={`text-xl font-bold mt-1 font-mono ${pnlTone(metrics.totalUnrealized)}`}>
              {formatInr(metrics.totalUnrealized)}
            </div>
            <div className="text-[11px] text-terminal-muted">Live Trailing SL Protected</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-[11px] uppercase text-terminal-muted font-medium">Realized Delivery P&amp;L</div>
            <div className={`text-xl font-bold mt-1 font-mono ${pnlTone(metrics.totalRealized)}`}>
              {formatInr(metrics.totalRealized)}
            </div>
            <div className="text-[11px] text-terminal-muted">Includes 50% T1 bookings</div>
          </div>
        </div>

        {/* Scanner & 7-Agent Single-Stock Analyzer Controls */}
        <div className="terminal-card p-3.5 space-y-3">
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-center gap-1.5 text-xs font-medium text-terminal-muted">
              <Filter className="w-3.5 h-3.5" />
              <span>Filters:</span>
            </div>
            <select
              value={sectorFilter}
              onChange={(e) => setSectorFilter(e.target.value)}
              className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs text-terminal-text"
            >
              <option value="">
                {horizon === "BREAKOUT_RADAR" ? "All Sectors (Small-Cap Radar)" : "All Sectors (Nifty 200)"}
              </option>
              {sectors.map((sec) => (
                <option key={sec} value={sec}>
                  {sec}
                </option>
              ))}
            </select>

            <input
              type="text"
              value={watchlistInput}
              onChange={(e) => setWatchlistInput(e.target.value)}
              placeholder="Custom Watchlist (e.g. ZOMATO, TRENT, BEL)"
              className="flex-1 min-w-[200px] rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs text-terminal-text placeholder:text-terminal-muted"
            />

            <div className="flex items-center gap-1.5 text-xs">
              <span className="text-terminal-muted">Capital ₹:</span>
              <input
                type="number"
                min={10000}
                step={50000}
                value={capitalInr}
                onChange={(e) => setCapitalInr(Number(e.target.value) || 500000)}
                className="w-28 rounded-md border border-terminal-border bg-terminal-bg px-2 py-1.5 text-xs font-mono text-terminal-text"
              />
            </div>

            <form onSubmit={handleAnalyzeSymbol} className="flex items-center gap-1.5">
              <input
                type="text"
                value={analyzeSymbol}
                onChange={(e) => setAnalyzeSymbol(e.target.value.toUpperCase())}
                placeholder="Ask 7 Agents: e.g. IRFC"
                className="w-40 rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs font-mono text-terminal-text placeholder:text-terminal-muted"
              />
              <button
                type="submit"
                disabled={analyzingSym || !analyzeSymbol.trim()}
                className="inline-flex items-center gap-1 rounded-md bg-sky-600 hover:bg-sky-500 disabled:opacity-50 px-3 py-1.5 text-xs font-semibold text-white"
              >
                <Bot className="w-3.5 h-3.5" />
                <span>{analyzingSym ? "Analyzing..." : "Ask 7 Agents"}</span>
              </button>
            </form>
          </div>
        </div>

        {/* Specialized 7-Agent Equity Delivery Committee */}
        {deliveryAgents.length > 0 && (
          <section className="terminal-card overflow-hidden">
            <button
              type="button"
              onClick={() => setShowCommittee((v) => !v)}
              className="w-full flex items-center justify-between px-4 py-2.5 border-b border-terminal-border text-left hover:bg-terminal-surface/40 transition-colors"
            >
              <div className="flex items-center gap-2">
                <Bot className="w-4 h-4 text-emerald-500" />
                <span className="text-xs font-semibold text-terminal-text">
                  Equity Delivery AI Agent Committee ({deliveryAgents.length} Specialists)
                </span>
                <span className="text-[11px] text-terminal-muted hidden sm:inline">
                  Trend/VCP • Delivery% • Fundamentals • Live News • Social Buzz • Circuit-Guard • Debate Judge
                </span>
              </div>
              {showCommittee ? (
                <ChevronUp className="w-4 h-4 text-terminal-muted" />
              ) : (
                <ChevronDown className="w-4 h-4 text-terminal-muted" />
              )}
            </button>
            {showCommittee && (
              <div className="p-3 grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7 gap-2.5">
                {deliveryAgents.map((ag) => (
                  <div
                    key={ag.agent_key}
                    className="rounded-lg border border-terminal-border bg-terminal-bg/60 p-2.5 space-y-1.5 text-[11px]"
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-semibold text-terminal-text truncate">{ag.name}</span>
                      <span
                        className={`shrink-0 rounded px-1.5 py-0.5 text-[9px] font-mono font-bold ${
                          ag.latest_used_nim
                            ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                            : "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                        }`}
                      >
                        {ag.latest_status}
                      </span>
                    </div>
                    <div className="text-[10px] text-indigo-600 dark:text-indigo-400 font-medium">
                      {ag.specialty}
                    </div>
                    <p className="text-[10px] text-terminal-muted line-clamp-2">
                      {ag.latest_output?.summary || ag.role_description}
                    </p>
                    {ag.latest_symbol && ag.latest_output && (
                      <div className="flex items-center justify-between pt-1 border-t border-terminal-border/60 font-mono text-[10px]">
                        <span className="text-terminal-text font-semibold">{ag.latest_symbol}</span>
                        <span className="text-emerald-600 dark:text-emerald-400">
                          {ag.latest_output.verdict || ag.latest_output.bias} · {ag.latest_output.confidence}%
                        </span>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </section>
        )}

        {/* AI Conviction Signals */}
        <section className="terminal-card overflow-hidden">
          <div className="flex items-center justify-between border-b border-terminal-border px-4 py-3">
            <div className="flex items-center gap-2">
              <Brain className="w-4 h-4 text-indigo-500" />
              <h2 className="text-sm font-semibold text-terminal-text">AI Conviction Signals</h2>
            </div>
            <span className="text-xs text-terminal-muted">
              {loading ? "Refreshing..." : `${signals.length} signals`}
            </span>
          </div>

          {signals.length === 0 ? (
            <div className="p-4">
              <EmptyState
                icon={TrendingUp}
                title="No Equity Delivery signals yet"
                description="Click 'Run AI Scan' to evaluate the NSE Equity universe across Technicals, Delivery%, Sector Regime, Fundamentals & NIM AI."
              />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-terminal-surface/60 text-[11px] uppercase text-terminal-muted border-b border-terminal-border">
                  <tr>
                    <th className="py-2.5 px-4">Stock</th>
                    <th className="py-2.5 px-3">AI Score</th>
                    <th className="py-2.5 px-3">5-Factor Ensemble</th>
                    <th className="py-2.5 px-3">Entry / ATR</th>
                    <th className="py-2.5 px-3">Hard SL</th>
                    <th className="py-2.5 px-3">T1 (50%) / T2</th>
                    <th className="py-2.5 px-3">Qty</th>
                    <th className="py-2.5 px-4 text-right">1-Click CNC Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-terminal-border">
                  {signals.map((sig) => {
                    const isExpanded = expandedId === sig.id;
                    const qtyVal = qtyOverrides[sig.id] ?? sig.suggested_qty;
                    return (
                      <React.Fragment key={sig.id}>
                        <tr className="hover:bg-terminal-surface/40 transition-colors">
                          <td className="py-3 px-4">
                            <button
                              type="button"
                              onClick={() => setExpandedId(isExpanded ? null : sig.id)}
                              className="text-left group"
                            >
                              <div className="font-semibold text-terminal-text group-hover:text-indigo-500 flex items-center gap-1.5">
                                <span>{sig.symbol}</span>
                                {typeof sig.ai_thesis?.daily_change_pct === "number" && (
                                  <span
                                    className={`text-[10px] font-mono ${
                                      sig.ai_thesis.daily_change_pct >= 0
                                        ? "text-emerald-600 dark:text-emerald-400"
                                        : "text-rose-600 dark:text-rose-400"
                                    }`}
                                  >
                                    {sig.ai_thesis.daily_change_pct >= 0 ? "+" : ""}
                                    {sig.ai_thesis.daily_change_pct.toFixed(1)}%
                                  </span>
                                )}
                              </div>
                              <div className="text-[11px] text-terminal-muted flex flex-wrap items-center gap-1.5">
                                <span>{sig.sector}</span>
                                {sig.ai_thesis?.circuit_guarded && (
                                  <span className="rounded bg-rose-500/15 px-1 py-0.2 text-[9px] font-semibold text-rose-700 dark:text-rose-300">
                                    CIRCUIT GUARD
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.pump_trap_risk && (
                                  <span className="rounded bg-rose-500/15 px-1 py-0.2 text-[9px] font-semibold text-rose-700 dark:text-rose-300">
                                    PUMP TRAP
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.hard_negative_catalyst && (
                                  <span className="rounded bg-rose-500/15 px-1 py-0.2 text-[9px] font-semibold text-rose-700 dark:text-rose-300">
                                    NEWS VETO
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.hard_positive_catalyst && (
                                  <span className="rounded bg-emerald-500/15 px-1 py-0.2 text-[9px] font-semibold text-emerald-700 dark:text-emerald-300">
                                    CATALYST
                                  </span>
                                )}
                                {typeof sig.ai_thesis?.social_metrics?.buzz_score === "number" &&
                                  sig.ai_thesis.social_metrics.source_status &&
                                  sig.ai_thesis.social_metrics.source_status !== "UNAVAILABLE" && (
                                    <span className="rounded bg-sky-500/15 px-1 py-0.2 text-[9px] font-mono text-sky-700 dark:text-sky-300">
                                      Buzz {Math.round(sig.ai_thesis.social_metrics.buzz_score)}
                                    </span>
                                  )}
                              </div>
                            </button>
                          </td>
                          <td className="py-3 px-3">
                            <span
                              className={`inline-flex items-center px-2 py-0.5 rounded font-bold text-[11px] ${
                                sig.ai_score >= 75
                                  ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                                  : "bg-amber-500/15 text-amber-700 dark:text-amber-300"
                              }`}
                            >
                              {sig.ai_score.toFixed(1)} • {sig.conviction}
                            </span>
                          </td>
                          <td className="py-3 px-3">
                            <div className="flex flex-wrap gap-1">
                              <FactorPill label="T" value={sig.factor_breakdown.technical || 0} />
                              <FactorPill label="D%" value={sig.factor_breakdown.volume_delivery || 0} />
                              <FactorPill label="S" value={sig.factor_breakdown.sector_regime || 0} />
                              <FactorPill label="F" value={sig.factor_breakdown.fundamental || 0} />
                              <FactorPill label="N" value={sig.factor_breakdown.news_sentiment || 0} />
                            </div>
                          </td>
                          <td className="py-3 px-3 font-mono">
                            <div className="text-terminal-text font-semibold">
                              {formatInr(sig.live_ltp ?? sig.entry_price)}
                              {typeof sig.live_change_pct === "number" && (
                                <span
                                  className={`ml-1 text-[10px] ${
                                    sig.live_change_pct >= 0
                                      ? "text-emerald-600 dark:text-emerald-400"
                                      : "text-rose-600 dark:text-rose-400"
                                  }`}
                                >
                                  ({sig.live_change_pct >= 0 ? "+" : ""}
                                  {sig.live_change_pct.toFixed(2)}%)
                                </span>
                              )}
                            </div>
                            <div className="text-[10px] text-terminal-muted">
                              Entry {formatInr(sig.entry_price)} • ATR ₹{sig.atr_14}
                            </div>
                          </td>
                          <td className="py-3 px-3 font-mono text-rose-600 dark:text-rose-400">
                            {formatInr(sig.stop_loss)}
                          </td>
                          <td className="py-3 px-3 font-mono text-emerald-600 dark:text-emerald-400">
                            <div>{formatInr(sig.target_1)}</div>
                            <div className="text-[10px] opacity-80">{formatInr(sig.target_2)}</div>
                          </td>
                          <td className="py-3 px-3">
                            {sig.status === "PENDING" ? (
                              <input
                                type="number"
                                min={1}
                                value={qtyVal}
                                onChange={(e) =>
                                  setQtyOverrides((prev) => ({
                                    ...prev,
                                    [sig.id]: Math.max(1, Number(e.target.value) || 1),
                                  }))
                                }
                                className="w-16 rounded border border-terminal-border bg-terminal-bg px-1.5 py-1 font-mono text-xs text-terminal-text"
                              />
                            ) : (
                              <span className="font-mono">{sig.suggested_qty}</span>
                            )}
                          </td>
                          <td className="py-3 px-4 text-right whitespace-nowrap space-x-1.5">
                            {sig.status === "PENDING" ? (
                              <>
                                <button
                                  onClick={() => handleApprove(sig)}
                                  disabled={busyId === sig.id}
                                  className="inline-flex items-center gap-1 rounded bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 px-2.5 py-1 text-[11px] font-semibold text-white"
                                >
                                  <CheckCircle2 className="w-3 h-3" />
                                  <span>Approve ({mode})</span>
                                </button>
                                <button
                                  onClick={() => handleReject(sig.id)}
                                  disabled={busyId === sig.id}
                                  className="inline-flex items-center gap-1 rounded border border-terminal-border bg-terminal-surface hover:bg-terminal-border/40 px-2 py-1 text-[11px] text-terminal-muted"
                                >
                                  <XCircle className="w-3 h-3" />
                                  <span>Reject</span>
                                </button>
                              </>
                            ) : (
                              <span className="text-[11px] font-semibold text-terminal-muted">{sig.status}</span>
                            )}
                          </td>
                        </tr>
                        {isExpanded && (
                          <tr className="bg-terminal-surface/30">
                            <td colSpan={8} className="px-4 py-3 text-xs space-y-2.5">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-semibold text-terminal-text">
                                    AI Ensemble Rationale ({sig.ai_thesis?.ai_verdict || sig.conviction})
                                  </span>
                                  {typeof sig.ai_thesis?.agreement_pct === "number" && (
                                    <span className="rounded bg-indigo-500/15 px-2 py-0.5 text-[10px] font-mono font-semibold text-indigo-700 dark:text-indigo-300">
                                      Committee Agreement {sig.ai_thesis.agreement_pct.toFixed(0)}%
                                    </span>
                                  )}
                                </div>
                                {sig.ai_thesis?.invalidation_rule && (
                                  <span className="text-[11px] font-mono text-rose-600 dark:text-rose-400">
                                    Invalidation: {sig.ai_thesis.invalidation_rule}
                                  </span>
                                )}
                              </div>
                              <p className="text-terminal-muted">{sig.rationale}</p>
                              {sig.ai_thesis?.contradictions && sig.ai_thesis.contradictions.length > 0 && (
                                <div className="rounded-md border border-amber-500/40 bg-amber-500/10 p-2 space-y-1">
                                  <div className="flex items-center gap-1.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300">
                                    <AlertTriangle className="w-3.5 h-3.5" />
                                    <span>Debate Contradictions &amp; Veto Checks</span>
                                  </div>
                                  <ul className="list-disc pl-4 space-y-0.5 text-[11px] text-amber-900 dark:text-amber-200">
                                    {sig.ai_thesis.contradictions.map((c, idx) => (
                                      <li key={idx}>{c}</li>
                                    ))}
                                  </ul>
                                </div>
                              )}
                              {((sig.ai_thesis?.live_news && sig.ai_thesis.live_news.length > 0) ||
                                (sig.ai_thesis?.social_metrics && sig.ai_thesis.social_metrics.source_status)) && (
                                <div className="rounded-md border border-terminal-border/80 bg-terminal-bg/60 p-2.5 space-y-2">
                                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                                    <div className="flex items-center gap-1.5 font-semibold text-terminal-text">
                                      <Newspaper className="w-3.5 h-3.5 text-sky-500" />
                                      <span>Live News &amp; Social Sentiment Feeds</span>
                                      <span className="rounded bg-terminal-surface px-1.5 py-0.5 text-[9px] font-mono text-terminal-muted">
                                        {sig.ai_thesis?.social_metrics?.source_status || "LIVE"}
                                      </span>
                                    </div>
                                    <div className="flex flex-wrap items-center gap-2 font-mono text-[10px] text-terminal-muted">
                                      <span>
                                        News:{" "}
                                        <strong className="text-terminal-text">
                                          {sig.ai_thesis?.social_metrics?.news_score ?? "-"}
                                        </strong>{" "}
                                        ({sig.ai_thesis?.social_metrics?.news_count ?? 0})
                                      </span>
                                      <span className="inline-flex items-center gap-1">
                                        <MessageSquare className="w-3 h-3 text-indigo-400" />
                                        Social:{" "}
                                        <strong className="text-terminal-text">
                                          {sig.ai_thesis?.social_metrics?.social_score ?? "-"}
                                        </strong>{" "}
                                        (R:{sig.ai_thesis?.social_metrics?.reddit_mentions ?? 0} • ST:
                                        {sig.ai_thesis?.social_metrics?.stocktwits_mentions ?? 0})
                                      </span>
                                      <span>
                                        Buzz:{" "}
                                        <strong className="text-sky-600 dark:text-sky-400">
                                          {sig.ai_thesis?.social_metrics?.buzz_score ?? 0}/100
                                        </strong>
                                      </span>
                                    </div>
                                  </div>
                                  {sig.ai_thesis?.live_news && sig.ai_thesis.live_news.length > 0 && (
                                    <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5">
                                      {sig.ai_thesis.live_news.slice(0, 4).map((hl, idx) => (
                                        <div
                                          key={idx}
                                          className="flex items-start justify-between gap-2 rounded border border-terminal-border/60 bg-terminal-surface/40 px-2 py-1 text-[10px]"
                                        >
                                          <div className="space-y-0.5 min-w-0">
                                            {hl.url && hl.url.startsWith("http") ? (
                                              <a
                                                href={hl.url}
                                                target="_blank"
                                                rel="noopener noreferrer"
                                                className="font-medium text-terminal-text hover:text-sky-500 inline-flex items-center gap-1 line-clamp-2"
                                              >
                                                <span>{hl.title}</span>
                                                <ExternalLink className="w-2.5 h-2.5 shrink-0" />
                                              </a>
                                            ) : (
                                              <div className="font-medium text-terminal-text line-clamp-2">
                                                {hl.title}
                                              </div>
                                            )}
                                            <div className="text-[9px] text-terminal-muted">
                                              {hl.source || "News"}
                                              {hl.published_at ? ` • ${hl.published_at}` : ""}
                                            </div>
                                          </div>
                                          {hl.sentiment && (
                                            <span
                                              className={`shrink-0 rounded px-1 py-0.5 text-[9px] font-mono font-bold ${
                                                hl.sentiment === "BULLISH"
                                                  ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                                                  : hl.sentiment === "BEARISH"
                                                    ? "bg-rose-500/15 text-rose-700 dark:text-rose-300"
                                                    : "bg-terminal-surface text-terminal-muted"
                                              }`}
                                            >
                                              {hl.sentiment}
                                            </span>
                                          )}
                                        </div>
                                      ))}
                                    </div>
                                  )}
                                </div>
                              )}
                              {sig.ai_thesis?.supporting_evidence && sig.ai_thesis.supporting_evidence.length > 0 && (
                                <div className="flex flex-wrap gap-1.5 pt-1">
                                  {sig.ai_thesis.supporting_evidence.map((ev, i) => (
                                    <span
                                      key={i}
                                      className="rounded bg-emerald-500/10 px-2 py-0.5 text-[11px] text-emerald-700 dark:text-emerald-300"
                                    >
                                      ✓ {ev}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {sig.ai_thesis?.risk_flags && sig.ai_thesis.risk_flags.length > 0 && (
                                <div className="flex flex-wrap gap-1.5">
                                  {sig.ai_thesis.risk_flags.map((rf, i) => (
                                    <span
                                      key={i}
                                      className="rounded bg-amber-500/10 px-2 py-0.5 text-[11px] text-amber-700 dark:text-amber-300"
                                    >
                                      ⚠ {rf}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {sig.ai_thesis?.agent_committee && sig.ai_thesis.agent_committee.length > 0 && (
                                <div className="pt-2 border-t border-terminal-border/70">
                                  <div className="text-[11px] font-semibold text-terminal-text mb-2">
                                    7-Agent Equity Delivery Committee Breakdown
                                  </div>
                                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7 gap-2">
                                    {sig.ai_thesis.agent_committee.map((rep) => (
                                      <div
                                        key={rep.agent_key}
                                        className="rounded border border-terminal-border bg-terminal-bg/80 p-2 space-y-1 text-[11px]"
                                      >
                                        <div className="flex items-center justify-between gap-1">
                                          <span className="font-semibold text-terminal-text truncate">
                                            {rep.name}
                                          </span>
                                          <span className="font-mono text-[10px] text-emerald-600 dark:text-emerald-400">
                                            {rep.verdict || rep.bias} {rep.confidence}%
                                          </span>
                                        </div>
                                        <p className="text-[10px] text-terminal-muted">{rep.summary}</p>
                                        <div className="text-[9px] font-mono text-terminal-muted/80">
                                          {rep.model_id || "quant"} • {rep.latency_ms}ms
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                </div>
                              )}
                            </td>
                          </tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </section>

        {/* Open & Closed Delivery Positions */}
        <section className="terminal-card overflow-hidden">
          <div className="flex items-center justify-between border-b border-terminal-border px-4 py-3">
            <div className="flex items-center gap-2">
              <ShieldCheck className="w-4 h-4 text-emerald-500" />
              <h2 className="text-sm font-semibold text-terminal-text">
                Delivery Holdings &amp; Trailing Stop-Loss Monitor
              </h2>
            </div>
            <button
              onClick={handleMonitorPositions}
              disabled={monitoring}
              className="inline-flex items-center gap-1.5 rounded-md border border-terminal-border bg-terminal-surface hover:bg-terminal-border/40 px-2.5 py-1 text-xs font-medium text-terminal-text"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${monitoring ? "animate-spin" : ""}`} />
              <span>{monitoring ? "Checking MTM..." : "Refresh MTM & Trail SL"}</span>
            </button>
          </div>

          {positions.length === 0 ? (
            <div className="p-4">
              <EmptyState
                icon={Layers}
                title="No Equity Delivery positions yet"
                description="Approve any AI Delivery signal above to place a CNC BUY order with automated ATR Stop-Loss, 50% T1 profit booking, and Trailing Stop-Loss."
              />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-terminal-surface/60 text-[11px] uppercase text-terminal-muted border-b border-terminal-border">
                  <tr>
                    <th className="py-2.5 px-4">Symbol</th>
                    <th className="py-2.5 px-3">Mode / Order</th>
                    <th className="py-2.5 px-3">Qty</th>
                    <th className="py-2.5 px-3">Avg / LTP</th>
                    <th className="py-2.5 px-3">Trailing SL</th>
                    <th className="py-2.5 px-3">T1 / T2</th>
                    <th className="py-2.5 px-3">Unrealized / Realized</th>
                    <th className="py-2.5 px-3">Status</th>
                    <th className="py-2.5 px-4 text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-terminal-border">
                  {positions.map((pos) => (
                    <tr key={pos.id} className="hover:bg-terminal-surface/40">
                      <td className="py-3 px-4">
                        <div className="font-semibold text-terminal-text">{pos.symbol}</div>
                        <div className="text-[11px] text-terminal-muted">
                          {pos.horizon} • {pos.sector}
                        </div>
                      </td>
                      <td className="py-3 px-3">
                        <span
                          className={`inline-flex rounded px-1.5 py-0.5 text-[10px] font-bold ${
                            pos.mode === "LIVE"
                              ? "bg-rose-500/15 text-rose-700 dark:text-rose-300"
                              : "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                          }`}
                        >
                          {pos.mode} {pos.product_type}
                        </span>
                        {pos.broker_order_id && (
                          <div className="text-[10px] font-mono text-terminal-muted mt-0.5">
                            {pos.broker_order_id}
                          </div>
                        )}
                      </td>
                      <td className="py-3 px-3 font-mono">
                        {pos.qty}
                        {pos.qty !== pos.initial_qty && (
                          <span className="text-[10px] text-terminal-muted"> / {pos.initial_qty}</span>
                        )}
                      </td>
                      <td className="py-3 px-3 font-mono">
                        <div>{formatInr(pos.avg_price)}</div>
                        <div className="text-[11px] text-terminal-muted">LTP {formatInr(pos.current_price)}</div>
                      </td>
                      <td className="py-3 px-3 font-mono text-amber-600 dark:text-amber-300">
                        <div>{formatInr(pos.trailing_sl)}</div>
                        <div className="text-[10px] text-terminal-muted">High {formatInr(pos.highest_price)}</div>
                      </td>
                      <td className="py-3 px-3 font-mono">
                        <div className={pos.t1_hit ? "text-emerald-600 dark:text-emerald-400 font-semibold" : "text-terminal-muted"}>
                          T1 {formatInr(pos.target_1)} {pos.t1_hit ? "✓" : ""}
                        </div>
                        <div className="text-emerald-600 dark:text-emerald-400">T2 {formatInr(pos.target_2)}</div>
                      </td>
                      <td className="py-3 px-3 font-mono">
                        <div className={pnlTone(pos.unrealized_pnl)}>{formatInr(pos.unrealized_pnl)}</div>
                        {pos.realized_pnl !== 0 && (
                          <div className={`text-[10px] ${pnlTone(pos.realized_pnl)}`}>
                            Realized {formatInr(pos.realized_pnl)}
                          </div>
                        )}
                      </td>
                      <td className="py-3 px-3">
                        <span className="inline-flex items-center gap-1 text-[11px] font-semibold">
                          <Activity className="w-3 h-3 text-emerald-500" />
                          <span>{pos.status}</span>
                        </span>
                        {pos.exit_reason && (
                          <div className="text-[10px] text-terminal-muted">{pos.exit_reason}</div>
                        )}
                      </td>
                      <td className="py-3 px-4 text-right">
                        {pos.status === "OPEN" && (
                          <button
                            onClick={() => handleExit(pos.id)}
                            disabled={busyId === pos.id}
                            className="rounded bg-rose-600 hover:bg-rose-500 disabled:opacity-50 px-2.5 py-1 text-[11px] font-semibold text-white"
                          >
                            Exit CNC
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </section>
      </div>
    </AppShell>
  );
}
