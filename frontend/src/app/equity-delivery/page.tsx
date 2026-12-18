"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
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
  LineChart,
  MessageSquare,
  Newspaper,
  Pencil,
  RefreshCw,
  ShieldAlert,
  ShieldCheck,
  Sparkles,
  TrendingUp,
  XCircle,
  Zap,
} from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { useTerminal } from "@/components/common/TerminalProvider";
import { EmptyState, NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { PriceLadderBar } from "@/components/equity-delivery/PriceLadderBar";
import { SignalChartDrawer } from "@/components/equity-delivery/SignalChartDrawer";
import type {
  DeliveryAgentCard,
  DeliveryAnalytics,
  DeliveryPosition,
  DeliverySettings,
  DeliverySignal,
  ExecutionMode,
  HoldingRecheckResult,
  Horizon,
  InstrumentOption,
} from "@/components/equity-delivery/types";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { isUserPositionsChannel, useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { ApiError, apiRequest, getStoredAccessToken, subscribeAuthChanges } from "@/lib/api";
import { formatInr } from "@/lib/format";

type VerdictFilter = "ALL" | "STRONG_BUY" | "ACCUMULATE" | "WATCH";
type SignalStatusFilter = "PENDING" | "APPROVED" | "ALL";
type SortField = "ai_score" | "agreement" | "buzz" | "rr_t2" | "daily_chg" | "delivery_pct";

function formatSignalTimeIst(iso?: string | null): string | null {
  if (!iso) return null;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return null;
  return `${d.toLocaleString("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  })} IST`;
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
  const [settings, setSettings] = useState<DeliverySettings>({
    capital_inr: 500000,
    max_sector_pct: 35,
    max_deployed_pct: 85,
    auto_trade_paper: false,
  });
  const [analytics, setAnalytics] = useState<DeliveryAnalytics | null>(null);
  const [signals, setSignals] = useState<DeliverySignal[]>([]);
  const [positions, setPositions] = useState<DeliveryPosition[]>([]);
  const [deliveryAgents, setDeliveryAgents] = useState<DeliveryAgentCard[]>([]);
  const [showCommittee, setShowCommittee] = useState(true);

  const [analyzeSymbol, setAnalyzeSymbol] = useState("");
  const [suggestions, setSuggestions] = useState<InstrumentOption[]>([]);
  const [showSuggestions, setShowSuggestions] = useState(false);
  const [analyzingSym, setAnalyzingSym] = useState(false);

  const [verdictFilter, setVerdictFilter] = useState<VerdictFilter>("ALL");
  const [statusFilter, setStatusFilter] = useState<SignalStatusFilter>("PENDING");
  const [hideTraps, setHideTraps] = useState(false);
  const [sortBy, setSortBy] = useState<SortField>("ai_score");

  const [chartTarget, setChartTarget] = useState<{
    symbol: string;
    entryPrice?: number;
    stopLoss?: number;
    target1?: number;
    target2?: number;
  } | null>(null);

  const [qtyOverrides, setQtyOverrides] = useState<Record<string, number>>({});
  const [sectorBypassSignalId, setSectorBypassSignalId] = useState<string | null>(null);
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const [editingRiskId, setEditingRiskId] = useState<string | null>(null);
  const [riskForm, setRiskForm] = useState<{ stop_loss: number; target_1: number; target_2: number }>({
    stop_loss: 0,
    target_1: 0,
    target_2: 0,
  });
  const [recheckingId, setRecheckingId] = useState<string | null>(null);
  const [recheckResults, setRecheckResults] = useState<Record<string, HoldingRecheckResult>>({});

  const [loading, setLoading] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [monitoring, setMonitoring] = useState(false);
  const [busyId, setBusyId] = useState<string | null>(null);
  const [savingSettings, setSavingSettings] = useState(false);
  const [lastSyncedIst, setLastSyncedIst] = useState<string | null>(null);
  const [notice, setNotice] = useState<{ message: string; tone: "info" | "warning" | "error" | "success" } | null>(null);
  const inFlightRef = useRef(false);
  const abortRef = useRef<AbortController | null>(null);
  const scanningRef = useRef(false);

  useEffect(() => {
    scanningRef.current = scanning;
  }, [scanning]);

  const loadData = useCallback(
    async (showSpinner = true) => {
      if (!getStoredAccessToken()) {
        setNotice({
          message: "Sign in at /login to load live AI Equity Delivery signals and place CNC orders.",
          tone: "warning",
        });
        return;
      }
      if (!showSpinner && (inFlightRef.current || scanningRef.current)) {
        return;
      }
      if (showSpinner && abortRef.current) {
        abortRef.current.abort();
      }
      const controller = new AbortController();
      abortRef.current = controller;
      inFlightRef.current = true;
      if (showSpinner) setLoading(true);
      try {
        const qs = new URLSearchParams({ horizon, status: statusFilter });
        if (sectorFilter) qs.set("sector", sectorFilter);
        if (!showSpinner) qs.set("auto_scan", "false");
        if (showSpinner) {
          const [sigRes, posRes, secRes, agRes, setRes, anRes] = await Promise.all([
            apiRequest<{ signals: DeliverySignal[] }>(`/equity-delivery/signals?${qs.toString()}`, {
              signal: controller.signal,
            }),
            apiRequest<{ positions: DeliveryPosition[] }>("/equity-delivery/positions", {
              signal: controller.signal,
            }),
            apiRequest<{ sectors: string[] }>(`/equity-delivery/sectors?horizon=${horizon}`, {
              signal: controller.signal,
            }),
            apiRequest<{ agents: DeliveryAgentCard[] }>("/equity-delivery/agents", {
              signal: controller.signal,
            }).catch(() => ({ agents: [] })),
            apiRequest<DeliverySettings>("/equity-delivery/settings", {
              signal: controller.signal,
            }).catch(() => null),
            apiRequest<DeliveryAnalytics>("/equity-delivery/analytics", {
              signal: controller.signal,
            }).catch(() => null),
          ]);
          if (controller.signal.aborted) return;
          const loadedSignals = sigRes.signals || [];
          setSignals(loadedSignals);
          setPositions(posRes.positions || []);
          setSectors(secRes.sectors || []);
          setDeliveryAgents(agRes.agents || []);
          if (setRes) {
            setSettings(setRes);
            setCapitalInr(setRes.capital_inr);
          }
          if (anRes) {
            setAnalytics(anRes);
          }
          if (loadedSignals[0]?.data_provenance) {
            setActiveProvenance(loadedSignals[0].data_provenance);
          }
        } else {
          const [sigRes, posRes, anRes] = await Promise.all([
            apiRequest<{ signals: DeliverySignal[] }>(`/equity-delivery/signals?${qs.toString()}`, {
              signal: controller.signal,
            }),
            apiRequest<{ positions: DeliveryPosition[] }>("/equity-delivery/positions", {
              signal: controller.signal,
            }),
            apiRequest<DeliveryAnalytics>("/equity-delivery/analytics", {
              signal: controller.signal,
            }).catch(() => null),
          ]);
          if (controller.signal.aborted) return;
          const loadedSignals = sigRes.signals || [];
          setSignals(loadedSignals);
          setPositions(posRes.positions || []);
          if (anRes) {
            setAnalytics(anRes);
          }
        }
        setLastSyncedIst(
          new Date().toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
        );
        setNotice(null);
      } catch (err) {
        if (controller.signal.aborted || (err instanceof ApiError && err.code === "ABORTED")) {
          return;
        }
        const msg = err instanceof ApiError ? err.message : "Failed to load Equity Delivery data";
        setNotice({ message: msg, tone: "error" });
      } finally {
        if (abortRef.current === controller) {
          inFlightRef.current = false;
        }
        if (showSpinner && !controller.signal.aborted) setLoading(false);
      }
    },
    [horizon, sectorFilter, statusFilter, setActiveProvenance]
  );

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(
    () => (posChannel ? ["market:quotes", posChannel] : ["market:quotes"]),
    [posChannel]
  );
  const { connected: wsConnected } = useLiveStream(streamChannels, {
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
              if (sSym !== und && `${sSym}-EQ` !== tSym) return sig;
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
              if (pSym !== und && `${pSym}-EQ` !== tSym) return pos;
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

        if (isUserPositionsChannel(msg.channel)) {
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
    }, wsConnected ? 12000 : 6000);
    const unsub = subscribeAuthChanges(() => {
      void loadData(true);
    });
    return () => {
      window.clearInterval(timer);
      unsub();
      if (abortRef.current) {
        abortRef.current.abort();
        abortRef.current = null;
      }
      inFlightRef.current = false;
    };
  }, [loadData, wsConnected]);

  // Debounced NSE instrument autocomplete
  useEffect(() => {
    const q = analyzeSymbol.trim();
    if (!q || !getStoredAccessToken()) {
      setSuggestions([]);
      return;
    }
    const timer = window.setTimeout(async () => {
      try {
        const res = await apiRequest<{ instruments: InstrumentOption[] }>(
          `/equity-delivery/instruments?q=${encodeURIComponent(q)}&limit=8`
        );
        setSuggestions(res.instruments || []);
      } catch {
        setSuggestions([]);
      }
    }, 200);
    return () => window.clearTimeout(timer);
  }, [analyzeSymbol]);

  const handleSaveSettings = async (patch: Partial<DeliverySettings>) => {
    const next: DeliverySettings = { ...settings, ...patch };
    setSettings(next);
    setCapitalInr(next.capital_inr);
    setSavingSettings(true);
    try {
      const saved = await apiRequest<DeliverySettings>("/equity-delivery/settings", {
        method: "PUT",
        body: JSON.stringify(next),
      });
      setSettings(saved);
      setNotice({
        message: `Delivery settings saved: Sector Cap ${saved.max_sector_pct}% • Paper Auto-Pilot ${saved.auto_trade_paper ? "ON" : "OFF"}.`,
        tone: "success",
      });
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to save delivery settings",
        tone: "error",
      });
    } finally {
      setSavingSettings(false);
    }
  };

  const handleScan = async () => {
    setScanning(true);
    setNotice(null);
    try {
      const custom_watchlist = watchlistInput
        .split(",")
        .map((s) => s.trim().toUpperCase())
        .filter(Boolean);

      const res = await apiRequest<{ scanned: number; auto_executed?: number; signals: DeliverySignal[] }>(
        "/equity-delivery/scan",
        {
          method: "POST",
          body: JSON.stringify({
            horizon,
            sector_filter: sectorFilter || null,
            custom_watchlist,
            min_score: 58,
            limit: 15,
            capital_inr: capitalInr,
            use_nim_ai: true,
          }),
        }
      );
      setStatusFilter("PENDING");
      setSignals(res.signals || []);
      const autoMsg = res.auto_executed ? ` • Auto-executed ${res.auto_executed} Paper STRONG_BUY setups.` : "";
      setNotice({
        message: `AI Delivery scan complete: ranked ${res.scanned} ${horizon} setups${autoMsg}`,
        tone: "success",
      });
      await loadData(false);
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
    setShowSuggestions(false);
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
      setStatusFilter("PENDING");
      setDeliveryAgents(res.agents || []);
      setSignals((prev) => [res.signal, ...prev.filter((s) => s.id !== res.signal.id)]);
      setExpandedId(res.signal.id);
      setAnalyzeSymbol("");
      setChartTarget({
        symbol: res.signal.symbol,
        entryPrice: res.signal.entry_price,
        stopLoss: res.signal.stop_loss,
        target1: res.signal.target_1,
        target2: res.signal.target_2,
      });
      setNotice({
        message: `7-Agent Committee evaluated ${res.signal.symbol}: AI Score ${res.signal.ai_score.toFixed(1)} (${res.signal.ai_thesis?.ai_verdict || res.signal.conviction}).`,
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

  const handleApprove = async (sig: DeliverySignal, bypassSectorCap = false) => {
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
            bypass_sector_cap: bypassSectorCap,
          }),
        }
      );
      setSectorBypassSignalId(null);
      setNotice({
        message: `${res.position.mode} CNC BUY placed for ${res.position.qty} ${res.position.trading_symbol} @ ${formatInr(res.position.avg_price)}`,
        tone: "success",
      });
      await loadData();
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "Failed to approve CNC order";
      if (msg.toLowerCase().includes("sector cap exceeded")) {
        setSectorBypassSignalId(sig.id);
      }
      setNotice({ message: msg, tone: "error" });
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
      const res = await apiRequest<{
        summary: { checked: number; updated: number; closed: unknown[] };
        positions: DeliveryPosition[];
      }>("/equity-delivery/positions/monitor", { method: "POST" });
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

  const handleSaveRisk = async (pos: DeliveryPosition, customSl?: number) => {
    setBusyId(pos.id);
    const payload = customSl
      ? { stop_loss: customSl, target_1: pos.target_1, target_2: pos.target_2 }
      : riskForm;
    try {
      await apiRequest(`/equity-delivery/positions/${pos.id}/risk`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      setEditingRiskId(null);
      setNotice({
        message: `Updated ${pos.symbol} risk levels: SL ₹${payload.stop_loss.toFixed(2)} • T1 ₹${payload.target_1.toFixed(2)} • T2 ₹${payload.target_2.toFixed(2)}.`,
        tone: "success",
      });
      await loadData(false);
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to update SL/Targets",
        tone: "error",
      });
    } finally {
      setBusyId(null);
    }
  };

  const handleRecheckHolding = async (pos: DeliveryPosition) => {
    setRecheckingId(pos.id);
    try {
      const res = await apiRequest<HoldingRecheckResult>(`/equity-delivery/positions/${pos.id}/recheck`, {
        method: "POST",
        body: JSON.stringify({ use_nim_ai: true }),
      });
      setRecheckResults((prev) => ({ ...prev, [pos.id]: res }));
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : `Failed to re-check ${pos.symbol}`,
        tone: "error",
      });
    } finally {
      setRecheckingId(null);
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

  const sectorBreadth = useMemo(() => {
    const map = new Map<string, { count: number; totalScore: number }>();
    for (const sig of signals) {
      const prev = map.get(sig.sector) || { count: 0, totalScore: 0 };
      map.set(sig.sector, { count: prev.count + 1, totalScore: prev.totalScore + sig.ai_score });
    }
    return Array.from(map.entries())
      .map(([sector, st]) => ({
        sector,
        count: st.count,
        avgScore: Math.round(st.totalScore / st.count),
      }))
      .sort((a, b) => b.count - a.count || b.avgScore - a.avgScore)
      .slice(0, 8);
  }, [signals]);

  const filteredSignals = useMemo(() => {
    const list = signals.filter((sig) => {
      if (verdictFilter !== "ALL") {
        const verdict = (sig.ai_thesis?.ai_verdict || "").toUpperCase();
        if (verdict !== verdictFilter) return false;
      }
      if (hideTraps) {
        const sm = sig.ai_thesis?.social_metrics;
        if (sm?.pump_trap_risk || sm?.hard_negative_catalyst) return false;
      }
      return true;
    });
    return [...list].sort((a, b) => {
      if (sortBy === "agreement") return (b.ai_thesis?.agreement_pct || 0) - (a.ai_thesis?.agreement_pct || 0);
      if (sortBy === "buzz") {
        return (b.ai_thesis?.social_metrics?.buzz_score || 0) - (a.ai_thesis?.social_metrics?.buzz_score || 0);
      }
      if (sortBy === "rr_t2") return b.reward_risk_t2 - a.reward_risk_t2;
      if (sortBy === "daily_chg") {
        return (
          (b.live_change_pct ?? b.ai_thesis?.daily_change_pct ?? 0) -
          (a.live_change_pct ?? a.ai_thesis?.daily_change_pct ?? 0)
        );
      }
      if (sortBy === "delivery_pct") return (b.ai_thesis?.delivery_pct || 0) - (a.ai_thesis?.delivery_pct || 0);
      return b.ai_score - a.ai_score;
    });
  }, [signals, verdictFilter, hideTraps, sortBy]);

  return (
    <AppShell>
      <div className="space-y-5">
        <PageHeader
          title="AI Equity Delivery (CNC) Pro"
          subtitle="MTF (1W+1D) • NSE Bhavcopy Delivery% • Live Fundamentals & News/Social • 7-Agent Committee • ATR Trailing SL"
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
                      horizon === h.id ? h.activeCls : "text-terminal-muted hover:text-terminal-text"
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
            message="Breakout Radar Guardrails Active: Scans liquid high-momentum small/mid-caps for MTF + VCP BB-Squeeze + Volume Surge. Risk capped at 0.5%/trade (8% max allocation) with Circuit-Proximity Penalty above +7% intraday move."
          />
        )}

        {/* Macro Regime, Portfolio Utilization & Paper Auto-Pilot Risk Strip */}
        <section className="terminal-card p-3 flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-[11px]">
              NIFTY: <strong>{analytics?.regime?.nifty_regime || "NEUTRAL"}</strong>
            </span>
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-[11px]">
              FII/DII: <strong>{analytics?.regime?.fii_bias || "NEUTRAL"}</strong>
            </span>
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-[11px]">
              NSE Bhavcopy:{" "}
              <strong>
                {analytics?.regime?.nse_bhav_symbols
                  ? `${analytics.regime.nse_bhav_symbols} EQ (Avg ${analytics.regime.avg_delivery_pct ?? "-"}%)`
                  : "Proxy Ready"}
              </strong>
            </span>
            {analytics && analytics.closed_trades > 0 && (
              <span className="rounded bg-emerald-500/15 px-2 py-1 font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
                Hit Rate: <strong>{analytics.win_rate_pct}%</strong> ({analytics.closed_trades} closed • PF{" "}
                {analytics.profit_factor}x)
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-center gap-1.5 text-[11px] font-mono">
              <span className="text-terminal-muted">Deployed:</span>
              <strong>{analytics?.deployed_pct ?? 0}%</strong>
              <span className="text-terminal-muted">/ {settings.max_deployed_pct}%</span>
            </div>

            <div className="flex items-center gap-1.5 text-[11px]">
              <span className="text-terminal-muted">Max Sector %:</span>
              <select
                value={settings.max_sector_pct}
                disabled={savingSettings}
                onChange={(e) => void handleSaveSettings({ max_sector_pct: Number(e.target.value) })}
                className="rounded border border-terminal-border bg-terminal-bg px-1.5 py-0.5 text-[11px] font-mono text-terminal-text"
              >
                {[25, 35, 50, 75, 100].map((v) => (
                  <option key={v} value={v}>
                    {v}%
                  </option>
                ))}
              </select>
            </div>

            <label
              className="inline-flex items-center gap-1.5 rounded border border-terminal-border bg-terminal-surface px-2 py-1 text-[11px] cursor-pointer"
              title="Paper Mode ONLY: automatically executes up to 2 STRONG_BUY setups (>=80% agreement, zero vetoes) per scan."
            >
              <input
                type="checkbox"
                checked={settings.auto_trade_paper}
                disabled={savingSettings}
                onChange={(e) => void handleSaveSettings({ auto_trade_paper: e.target.checked })}
                className="accent-sky-600"
              />
              <Zap className={`w-3 h-3 ${settings.auto_trade_paper ? "text-amber-500" : "text-terminal-muted"}`} />
              <span className="font-semibold text-terminal-text">Paper Auto-Pilot</span>
              {mode === "LIVE" && (
                <span className="text-[9px] font-mono text-rose-500">(Live stays manual)</span>
              )}
            </label>
          </div>
        </section>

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

        {/* Scanner & 7-Agent Single-Stock Analyzer + Autocomplete Controls */}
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
                onBlur={() => {
                  if (capitalInr !== settings.capital_inr) {
                    void handleSaveSettings({ capital_inr: capitalInr });
                  }
                }}
                className="w-28 rounded-md border border-terminal-border bg-terminal-bg px-2 py-1.5 text-xs font-mono text-terminal-text"
              />
            </div>

            <form onSubmit={handleAnalyzeSymbol} className="relative flex items-center gap-1.5">
              <div className="relative">
                <input
                  type="text"
                  value={analyzeSymbol}
                  onFocus={() => setShowSuggestions(true)}
                  onBlur={() => window.setTimeout(() => setShowSuggestions(false), 180)}
                  onChange={(e) => {
                    setAnalyzeSymbol(e.target.value.toUpperCase());
                    setShowSuggestions(true);
                  }}
                  placeholder="Ask 7 Agents: e.g. IRFC"
                  className="w-44 rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-xs font-mono text-terminal-text placeholder:text-terminal-muted"
                />
                {showSuggestions && suggestions.length > 0 && (
                  <div className="absolute left-0 top-full mt-1 z-30 w-56 rounded-md border border-terminal-border bg-terminal-panel shadow-lg max-h-52 overflow-y-auto">
                    {suggestions.map((opt) => (
                      <button
                        key={`${opt.exchange}-${opt.token}`}
                        type="button"
                        onMouseDown={(e) => {
                          e.preventDefault();
                          setAnalyzeSymbol(opt.symbol);
                          setShowSuggestions(false);
                        }}
                        className="w-full px-2.5 py-1.5 text-left text-xs hover:bg-terminal-surface flex items-center justify-between"
                      >
                        <span className="font-mono font-semibold text-terminal-text">{opt.symbol}</span>
                        <span className="text-[10px] text-terminal-muted">{opt.trading_symbol}</span>
                      </button>
                    ))}
                  </div>
                )}
              </div>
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

          {sectorBreadth.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-terminal-border/60 text-[11px]">
              <span className="text-terminal-muted mr-1">Sector Breadth:</span>
              <button
                type="button"
                onClick={() => setSectorFilter("")}
                className={`rounded px-2 py-0.5 font-medium transition ${
                  sectorFilter === ""
                    ? "bg-indigo-600 text-white"
                    : "bg-terminal-surface text-terminal-muted hover:text-terminal-text"
                }`}
              >
                All ({signals.length})
              </button>
              {sectorBreadth.map((sb) => (
                <button
                  key={sb.sector}
                  type="button"
                  onClick={() => setSectorFilter(sectorFilter === sb.sector ? "" : sb.sector)}
                  className={`rounded px-2 py-0.5 font-mono transition ${
                    sectorFilter === sb.sector
                      ? "bg-indigo-600 text-white"
                      : "bg-terminal-surface text-terminal-muted hover:text-terminal-text"
                  }`}
                >
                  {sb.sector} ({sb.count} · {sb.avgScore})
                </button>
              ))}
            </div>
          )}
        </div>

        {/* Interactive Chart & 90D Backtest Drawer */}
        {chartTarget && (
          <SignalChartDrawer
            symbol={chartTarget.symbol}
            horizon={horizon}
            capitalInr={capitalInr}
            entryPrice={chartTarget.entryPrice}
            stopLoss={chartTarget.stopLoss}
            target1={chartTarget.target1}
            target2={chartTarget.target2}
            onClose={() => setChartTarget(null)}
          />
        )}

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
                    <div className="text-[10px] text-indigo-600 dark:text-indigo-400 font-medium">{ag.specialty}</div>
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
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border px-4 py-3">
            <div className="flex items-center gap-2">
              <Brain className="w-4 h-4 text-indigo-500" />
              <h2 className="text-sm font-semibold text-terminal-text">
                AI Delivery Signals ({filteredSignals.length}/{signals.length})
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <div className="flex rounded border border-terminal-border bg-terminal-bg p-0.5">
                {(["PENDING", "APPROVED", "ALL"] as SignalStatusFilter[]).map((sf) => (
                  <button
                    key={sf}
                    type="button"
                    onClick={() => setStatusFilter(sf)}
                    className={`px-2 py-0.5 text-[10px] font-mono rounded transition ${
                      statusFilter === sf
                        ? "bg-sky-600 text-white"
                        : "text-terminal-muted hover:text-terminal-text"
                    }`}
                  >
                    {sf === "PENDING" ? "Active" : sf}
                  </button>
                ))}
              </div>

              <div className="flex rounded border border-terminal-border bg-terminal-bg p-0.5">
                {(["ALL", "STRONG_BUY", "ACCUMULATE", "WATCH"] as VerdictFilter[]).map((vf) => (
                  <button
                    key={vf}
                    type="button"
                    onClick={() => setVerdictFilter(vf)}
                    className={`px-2 py-0.5 text-[10px] font-mono rounded transition ${
                      verdictFilter === vf
                        ? "bg-indigo-600 text-white"
                        : "text-terminal-muted hover:text-terminal-text"
                    }`}
                  >
                    {vf}
                  </button>
                ))}
              </div>

              <label className="inline-flex items-center gap-1 text-[11px] text-terminal-muted cursor-pointer">
                <input
                  type="checkbox"
                  checked={hideTraps}
                  onChange={(e) => setHideTraps(e.target.checked)}
                  className="accent-rose-600"
                />
                <span>Hide Pump/Veto</span>
              </label>

              <select
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as SortField)}
                className="rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-[11px] text-terminal-text"
              >
                <option value="ai_score">Sort: AI Score</option>
                <option value="agreement">Sort: Agreement %</option>
                <option value="buzz">Sort: Social Buzz</option>
                <option value="rr_t2">Sort: R:R (T2)</option>
                <option value="daily_chg">Sort: Daily %</option>
                <option value="delivery_pct">Sort: Delivery %</option>
              </select>

              <button
                onClick={() => void loadData(true)}
                disabled={loading}
                className="inline-flex items-center gap-1 rounded-md border border-terminal-border px-2 py-1 text-[11px] text-terminal-muted hover:text-terminal-text"
              >
                <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin" : ""}`} />
                <span>Refresh</span>
              </button>
            </div>
          </div>

          {filteredSignals.length === 0 ? (
            <div className="p-4">
              <EmptyState
                icon={TrendingUp}
                title="No matching Equity Delivery signals"
                description="Click 'Run AI Scan' or broaden your Verdict / Hide Pump filters to view setups."
              />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="bg-terminal-surface/60 text-[11px] uppercase text-terminal-muted border-b border-terminal-border">
                  <tr>
                    <th className="py-2.5 px-4">Stock / Sector</th>
                    <th className="py-2.5 px-3">AI Score</th>
                    <th className="py-2.5 px-3">5-Factor &amp; MTF</th>
                    <th className="py-2.5 px-3">Live / Entry</th>
                    <th className="py-2.5 px-3">SL – T1 – T2 Ladder</th>
                    <th className="py-2.5 px-3">Qty &amp; Est. Fees</th>
                    <th className="py-2.5 px-4 text-right">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-terminal-border">
                  {filteredSignals.map((sig) => {
                    const isExpanded = expandedId === sig.id;
                    const qtyVal = qtyOverrides[sig.id] ?? sig.suggested_qty;
                    const ltpNow = sig.live_ltp ?? sig.entry_price;
                    const estCharges = sig.est_charges_buy?.total_charges ?? 0;
                    const scaledCharges =
                      sig.suggested_qty > 0 ? (estCharges * qtyVal) / sig.suggested_qty : estCharges;
                    const socialPosts = sig.ai_thesis?.social_metrics?.social_posts || [];
                    return (
                      <React.Fragment key={sig.id}>
                        <tr className="hover:bg-terminal-surface/40 transition">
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
                              <div className="text-[11px] text-terminal-muted flex flex-wrap items-center gap-1">
                                <span>{sig.sector}</span>
                                {sig.ai_thesis?.mtf?.alignment_label && (
                                  <span
                                    className={`rounded px-1 py-0.2 text-[9px] font-mono font-semibold ${
                                      sig.ai_thesis.mtf.alignment_label === "WEEKLY_DAILY_ALIGNED"
                                        ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                                        : "bg-sky-500/15 text-sky-700 dark:text-sky-300"
                                    }`}
                                  >
                                    {sig.ai_thesis.mtf.weekly_bias === "BULLISH" ? "1W+1D" : "MTF"}
                                  </span>
                                )}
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
                              {sig.ai_score.toFixed(1)} • {sig.ai_thesis?.ai_verdict || sig.conviction}
                            </span>
                            {typeof sig.ai_thesis?.agreement_pct === "number" && (
                              <div className="text-[10px] font-mono text-terminal-muted mt-0.5">
                                Agree {sig.ai_thesis.agreement_pct.toFixed(0)}%
                                {sig.ai_thesis?.ml_model_active &&
                                  typeof sig.ai_thesis?.ml_win_prob_pct === "number" && (
                                    <span className="ml-1.5 text-emerald-700 dark:text-emerald-300 font-semibold">
                                      · ML {sig.ai_thesis.ml_win_prob_pct.toFixed(0)}%
                                    </span>
                                  )}
                              </div>
                            )}
                          </td>
                          <td className="py-3 px-3 space-y-1">
                            <div className="flex flex-wrap gap-1">
                              <FactorPill label="T" value={sig.factor_breakdown.technical || 0} />
                              <FactorPill label="D%" value={sig.factor_breakdown.volume_delivery || 0} />
                              <FactorPill label="S" value={sig.factor_breakdown.sector_regime || 0} />
                              <FactorPill label="F" value={sig.factor_breakdown.fundamental || 0} />
                              <FactorPill label="N" value={sig.factor_breakdown.news_sentiment || 0} />
                            </div>
                            {typeof sig.ai_thesis?.delivery_pct === "number" && (
                              <div className="text-[10px] font-mono text-terminal-muted">
                                Del {sig.ai_thesis.delivery_pct.toFixed(1)}% (
                                {sig.ai_thesis.delivery_source === "NSE_BHAVCOPY" ? "NSE" : "Proxy"})
                              </div>
                            )}
                          </td>
                          <td className="py-3 px-3 font-mono">
                            <div className="text-terminal-text font-semibold">
                              {formatInr(ltpNow)}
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
                            {formatSignalTimeIst(sig.created_at) && (
                              <div className="text-[9px] text-terminal-muted/80">
                                {formatSignalTimeIst(sig.created_at)}
                              </div>
                            )}
                          </td>
                          <td className="py-3 px-3">
                            <PriceLadderBar
                              stopLoss={sig.stop_loss}
                              entry={sig.entry_price}
                              ltp={ltpNow}
                              target1={sig.target_1}
                              target2={sig.target_2}
                            />
                          </td>
                          <td className="py-3 px-3">
                            {sig.status === "PENDING" ? (
                              <div className="space-y-0.5">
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
                                {scaledCharges > 0 && (
                                  <div className="text-[9px] font-mono text-terminal-muted">
                                    Fees ~₹{Math.round(scaledCharges)}
                                  </div>
                                )}
                              </div>
                            ) : (
                              <span className="font-mono">{sig.suggested_qty}</span>
                            )}
                          </td>
                          <td className="py-3 px-4 text-right whitespace-nowrap space-x-1">
                            <button
                              type="button"
                              onClick={() =>
                                setChartTarget({
                                  symbol: sig.symbol,
                                  entryPrice: sig.entry_price,
                                  stopLoss: sig.stop_loss,
                                  target1: sig.target_1,
                                  target2: sig.target_2,
                                })
                              }
                              title="Open Candlestick Chart & 90D Backtest"
                              className="inline-flex items-center gap-1 rounded border border-terminal-border bg-terminal-surface hover:bg-terminal-border/40 px-2 py-1 text-[11px] text-sky-600 dark:text-sky-400"
                            >
                              <LineChart className="w-3 h-3" />
                              <span>Chart</span>
                            </button>
                            {sig.status === "PENDING" ? (
                              <>
                                <button
                                  onClick={() => void handleApprove(sig, sectorBypassSignalId === sig.id)}
                                  disabled={busyId === sig.id}
                                  className={`inline-flex items-center gap-1 rounded px-2.5 py-1 text-[11px] font-semibold text-white disabled:opacity-50 ${
                                    sectorBypassSignalId === sig.id
                                      ? "bg-amber-600 hover:bg-amber-500"
                                      : "bg-emerald-600 hover:bg-emerald-500"
                                  }`}
                                >
                                  <CheckCircle2 className="w-3 h-3" />
                                  <span>
                                    {sectorBypassSignalId === sig.id ? "Override Cap & Buy" : `Approve (${mode})`}
                                  </span>
                                </button>
                                <button
                                  onClick={() => void handleReject(sig.id)}
                                  disabled={busyId === sig.id}
                                  className="inline-flex items-center gap-1 rounded border border-terminal-border bg-terminal-surface hover:bg-terminal-border/40 px-2 py-1 text-[11px] text-terminal-muted"
                                >
                                  <XCircle className="w-3 h-3" />
                                </button>
                              </>
                            ) : (
                              <span className="text-[11px] font-semibold text-terminal-muted">{sig.status}</span>
                            )}
                          </td>
                        </tr>
                        {isExpanded && (
                          <tr className="bg-terminal-surface/30">
                            <td colSpan={7} className="px-4 py-3 text-xs space-y-2.5">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-semibold text-terminal-text">
                                    AI Ensemble Rationale ({sig.ai_thesis?.ai_verdict || sig.conviction})
                                  </span>
                                  {formatSignalTimeIst(sig.created_at) && (
                                    <span className="rounded bg-terminal-surface px-2 py-0.5 text-[10px] font-mono text-terminal-muted">
                                      Generated {formatSignalTimeIst(sig.created_at)}
                                    </span>
                                  )}
                                  {typeof sig.ai_thesis?.agreement_pct === "number" && (
                                    <span className="rounded bg-indigo-500/15 px-2 py-0.5 text-[10px] font-mono font-semibold text-indigo-700 dark:text-indigo-300">
                                      Committee Agreement {sig.ai_thesis.agreement_pct.toFixed(0)}%
                                    </span>
                                  )}
                                  {sig.ai_thesis?.mtf?.alignment_label && (
                                    <span className="rounded bg-sky-500/15 px-2 py-0.5 text-[10px] font-mono font-semibold text-sky-700 dark:text-sky-300">
                                      MTF: {sig.ai_thesis.mtf.alignment_label} (W-RSI {sig.ai_thesis.mtf.weekly_rsi14})
                                    </span>
                                  )}
                                  {sig.ai_thesis?.ml_model_active &&
                                    typeof sig.ai_thesis?.ml_win_prob_pct === "number" && (
                                      <span className="rounded bg-emerald-500/15 px-2 py-0.5 text-[10px] font-mono font-semibold text-emerald-700 dark:text-emerald-300">
                                        LightGBM Win Prob {sig.ai_thesis.ml_win_prob_pct.toFixed(1)}%
                                        {(sig.ai_thesis.ml_top_drivers?.length ?? 0) > 0 &&
                                          ` (${sig.ai_thesis.ml_top_drivers!
                                            .slice(0, 2)
                                            .map((d) => {
                                              const imp = typeof d.impact_logit === "number" ? d.impact_logit : 0;
                                              return `${d.feature}:${imp >= 0 ? "+" : ""}${imp.toFixed(2)}`;
                                            })
                                            .join(", ")})`}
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
                                socialPosts.length > 0 ||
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
                                  {socialPosts.length > 0 && (
                                    <div className="grid grid-cols-1 md:grid-cols-2 gap-1.5 pt-1 border-t border-terminal-border/50">
                                      {socialPosts.slice(0, 4).map((sp, idx) => (
                                        <div
                                          key={idx}
                                          className="flex items-start justify-between gap-2 rounded border border-terminal-border/50 bg-terminal-surface/30 px-2 py-1 text-[10px]"
                                        >
                                          <div className="space-y-0.5 min-w-0">
                                            <div className="text-[9px] font-mono text-indigo-500">
                                              {sp.platform || "Social"} • {sp.community || "Trader Stream"}
                                            </div>
                                            <p className="text-terminal-muted line-clamp-2">{sp.text}</p>
                                          </div>
                                          {sp.sentiment && (
                                            <span
                                              className={`shrink-0 rounded px-1 py-0.5 text-[9px] font-mono font-bold ${
                                                sp.sentiment === "BULLISH"
                                                  ? "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300"
                                                  : sp.sentiment === "BEARISH"
                                                    ? "bg-rose-500/15 text-rose-700 dark:text-rose-300"
                                                    : "bg-terminal-surface text-terminal-muted"
                                              }`}
                                            >
                                              {sp.sentiment}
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
                                          <span className="font-semibold text-terminal-text truncate">{rep.name}</span>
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
                    <th className="py-2.5 px-3">SL – T1 – T2 Ladder</th>
                    <th className="py-2.5 px-3">Unrealized / Realized</th>
                    <th className="py-2.5 px-3">Status</th>
                    <th className="py-2.5 px-4 text-right">Manage &amp; AI Re-Check</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-terminal-border">
                  {positions.map((pos) => {
                    const isEditing = editingRiskId === pos.id;
                    const recheck = recheckResults[pos.id];
                    return (
                      <React.Fragment key={pos.id}>
                        <tr className="hover:bg-terminal-surface/40">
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
                          <td className="py-3 px-3 space-y-1">
                            <PriceLadderBar
                              stopLoss={pos.trailing_sl}
                              entry={pos.avg_price}
                              ltp={pos.current_price}
                              target1={pos.target_1}
                              target2={pos.target_2}
                            />
                            <div className="text-[10px] font-mono text-amber-600 dark:text-amber-300">
                              Trail SL {formatInr(pos.trailing_sl)} {pos.t1_hit ? "· T1 ✓" : ""}
                            </div>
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
                          <td className="py-3 px-4 text-right whitespace-nowrap space-x-1">
                            {pos.status === "OPEN" && (
                              <>
                                <button
                                  type="button"
                                  onClick={() =>
                                    setChartTarget({
                                      symbol: pos.symbol,
                                      entryPrice: pos.avg_price,
                                      stopLoss: pos.trailing_sl,
                                      target1: pos.target_1,
                                      target2: pos.target_2,
                                    })
                                  }
                                  className="rounded border border-terminal-border bg-terminal-surface px-2 py-1 text-[11px] text-sky-600 dark:text-sky-400"
                                >
                                  Chart
                                </button>
                                <button
                                  type="button"
                                  onClick={() => {
                                    if (isEditing) {
                                      setEditingRiskId(null);
                                    } else {
                                      setEditingRiskId(pos.id);
                                      setRiskForm({
                                        stop_loss: pos.trailing_sl,
                                        target_1: pos.target_1,
                                        target_2: pos.target_2,
                                      });
                                    }
                                  }}
                                  className="inline-flex items-center gap-1 rounded border border-terminal-border bg-terminal-surface px-2 py-1 text-[11px] text-terminal-text"
                                >
                                  <Pencil className="w-3 h-3" />
                                  <span>Edit SL</span>
                                </button>
                                <button
                                  type="button"
                                  onClick={() => void handleRecheckHolding(pos)}
                                  disabled={recheckingId === pos.id}
                                  className="inline-flex items-center gap-1 rounded bg-indigo-600 hover:bg-indigo-500 disabled:opacity-50 px-2 py-1 text-[11px] font-semibold text-white"
                                >
                                  <Bot className="w-3 h-3" />
                                  <span>{recheckingId === pos.id ? "Checking..." : "AI Re-Check"}</span>
                                </button>
                                <button
                                  onClick={() => void handleExit(pos.id)}
                                  disabled={busyId === pos.id}
                                  className="rounded bg-rose-600 hover:bg-rose-500 disabled:opacity-50 px-2.5 py-1 text-[11px] font-semibold text-white"
                                >
                                  Exit
                                </button>
                              </>
                            )}
                          </td>
                        </tr>
                        {isEditing && pos.status === "OPEN" && (
                          <tr className="bg-terminal-surface/40">
                            <td colSpan={8} className="px-4 py-2.5">
                              <div className="flex flex-wrap items-center gap-3 text-xs font-mono">
                                <span className="font-sans font-semibold text-terminal-text">
                                  Edit {pos.symbol} Risk Levels:
                                </span>
                                <label className="flex items-center gap-1">
                                  <span className="text-terminal-muted">SL ₹</span>
                                  <input
                                    type="number"
                                    step="0.05"
                                    value={riskForm.stop_loss}
                                    onChange={(e) =>
                                      setRiskForm((f) => ({ ...f, stop_loss: Number(e.target.value) || 0 }))
                                    }
                                    className="w-24 rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-terminal-text"
                                  />
                                </label>
                                <label className="flex items-center gap-1">
                                  <span className="text-terminal-muted">T1 ₹</span>
                                  <input
                                    type="number"
                                    step="0.05"
                                    value={riskForm.target_1}
                                    onChange={(e) =>
                                      setRiskForm((f) => ({ ...f, target_1: Number(e.target.value) || 0 }))
                                    }
                                    className="w-24 rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-terminal-text"
                                  />
                                </label>
                                <label className="flex items-center gap-1">
                                  <span className="text-terminal-muted">T2 ₹</span>
                                  <input
                                    type="number"
                                    step="0.05"
                                    value={riskForm.target_2}
                                    onChange={(e) =>
                                      setRiskForm((f) => ({ ...f, target_2: Number(e.target.value) || 0 }))
                                    }
                                    className="w-24 rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-terminal-text"
                                  />
                                </label>
                                <button
                                  type="button"
                                  disabled={busyId === pos.id}
                                  onClick={() => void handleSaveRisk(pos)}
                                  className="rounded bg-emerald-600 hover:bg-emerald-500 px-3 py-1 font-sans text-xs font-semibold text-white"
                                >
                                  Save Levels
                                </button>
                                <button
                                  type="button"
                                  onClick={() => setEditingRiskId(null)}
                                  className="rounded border border-terminal-border px-2.5 py-1 font-sans text-xs text-terminal-muted"
                                >
                                  Cancel
                                </button>
                              </div>
                            </td>
                          </tr>
                        )}
                        {recheck && pos.status === "OPEN" && (
                          <tr className="bg-indigo-500/5">
                            <td colSpan={8} className="px-4 py-2.5 text-xs space-y-1.5">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <ShieldAlert className="w-4 h-4 text-indigo-500" />
                                  <span
                                    className={`rounded px-2 py-0.5 font-mono text-[11px] font-bold ${
                                      recheck.recommendation === "EXIT_NOW"
                                        ? "bg-rose-500/20 text-rose-700 dark:text-rose-300"
                                        : recheck.recommendation === "TRAIL_SL_TIGHTER" ||
                                            recheck.recommendation === "BOOK_PARTIAL"
                                          ? "bg-amber-500/20 text-amber-700 dark:text-amber-300"
                                          : "bg-emerald-500/20 text-emerald-700 dark:text-emerald-300"
                                    }`}
                                  >
                                    AI Holding Action: {recheck.recommendation}
                                  </span>
                                  <span className="font-mono text-[11px] text-terminal-muted">
                                    P&amp;L {recheck.pnl_pct >= 0 ? "+" : ""}
                                    {recheck.pnl_pct}% • Agreement {recheck.agreement_pct.toFixed(0)}%
                                  </span>
                                </div>
                                <div className="flex items-center gap-2">
                                  {recheck.suggested_trailing_sl > pos.trailing_sl && (
                                    <button
                                      type="button"
                                      onClick={() => void handleSaveRisk(pos, recheck.suggested_trailing_sl)}
                                      className="rounded bg-amber-600 hover:bg-amber-500 px-2.5 py-1 text-[11px] font-semibold text-white"
                                    >
                                      Apply Tighter SL ₹{recheck.suggested_trailing_sl}
                                    </button>
                                  )}
                                  {recheck.recommendation === "EXIT_NOW" && (
                                    <button
                                      type="button"
                                      onClick={() => void handleExit(pos.id)}
                                      className="rounded bg-rose-600 hover:bg-rose-500 px-2.5 py-1 text-[11px] font-semibold text-white"
                                    >
                                      Exit Now
                                    </button>
                                  )}
                                </div>
                              </div>
                              <p className="text-terminal-text">{recheck.headline}</p>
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
      </div>
    </AppShell>
  );
}
