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
import { ConfirmAction } from "@/components/common/ConfirmAction";
import {
  Button,
  EmptyState,
  NoticeBanner,
  PageHeader,
  PanelError,
  SkeletonRows,
  StaleChip,
  StatusPill,
  pnlTone,
} from "@/components/common/TerminalUI";
import { useKillSwitch } from "@/components/common/TerminalProvider";
import { PriceLadderBar } from "@/components/equity-delivery/PriceLadderBar";
import dynamic from "next/dynamic";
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
import { ApiError, apiRequest, getStoredAccessToken, setStoredTokens, subscribeAuthChanges } from "@/lib/api";
import { describeActionFailure, isOutcomeUnknownError } from "@/lib/outcomes";
import { formatInr } from "@/lib/format";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import {
  AdvanceSettingsForm,
  JournalSection,
  PaperProofSection,
  PlansSection,
  PortfolioRiskSection,
  PositionAdvanceCell,
  SignalAdvanceBadges,
  WalkForwardPanel,
} from "@/components/equity-delivery/AdvanceSections";
import { apiRequestParsed, DeliveryPaperProofSchema } from "@/lib/schemas";
import { paperProofHeadline, type PaperProof } from "@/lib/delivery-advance";
import { IconButton } from "@/components/common/ui";

// The chart drawer (and lightweight-charts inside it) loads on first
// open only, keeping it out of the equity-delivery first-load bundle
// (D1). ssr:false because the chart requires window/DOM.
const SignalChartDrawer = dynamic(
  () =>
    import("@/components/equity-delivery/SignalChartDrawer").then((m) => m.SignalChartDrawer),
  {
    ssr: false,
    loading: () => (
      <div className="terminal-card p-4" aria-busy="true">
        <SkeletonRows rows={5} />
      </div>
    ),
  }
);

type VerdictFilter = "ALL" | "STRONG_BUY" | "ACCUMULATE" | "WATCH";
type SignalStatusFilter = "PENDING" | "APPROVED" | "ALL";
type SortField = "ai_score" | "agreement" | "buzz" | "rr_t2" | "daily_chg" | "delivery_pct";
type AdvanceTab = "plans" | "scanner" | "portfolio" | "journal" | "proof";
const ADVANCE_TABS: Array<{ id: AdvanceTab; label: string }> = [
  { id: "plans", label: "Trade Plans" },
  { id: "scanner", label: "Scanner" },
  { id: "portfolio", label: "Portfolio" },
  { id: "journal", label: "Journal" },
  { id: "proof", label: "Paper Proof" },
];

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

const FACTOR_NAMES: Record<string, string> = {
  T: "Technical",
  "D%": "Delivery %",
  S: "Sector regime",
  F: "Fundamentals",
  N: "News sentiment",
};

function FactorPill({ label, value }: { label: string; value: number | null }) {
  const fullName = FACTOR_NAMES[label] ?? label;
  if (value == null) {
    return (
      <span
        className="inline-flex items-center gap-1 rounded border border-terminal-border bg-terminal-bg px-1.5 py-0.5 text-meta font-mono text-terminal-muted"
        title={`${fullName}: unavailable (factor excluded)`}
        aria-label={`${fullName} factor unavailable`}
      >
        <span>{fullName}</span>
        <strong>n/a</strong>
      </span>
    );
  }
  const tone =
    value >= 75
      ? "bg-profit/15 text-profit border-profit/30"
      : value >= 55
        ? "bg-info/15 text-info border-info/30"
        : "bg-warn/15 text-warn border-warn/30";
  return (
    <span
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-meta font-mono ${tone}`}
      title={`${fullName}: ${Math.round(value)} / 100`}
      aria-label={`${fullName} factor score ${Math.round(value)} out of 100`}
    >
      <span>{fullName}</span>
      <strong>{Math.round(value)}</strong>
    </span>
  );
}

function SignedPnl({ value }: { value: number }) {
  const arrow = value > 0 ? "▲" : value < 0 ? "▼" : "●";
  return (
    <span className={`font-semibold tabular-nums ${pnlTone(value)}`}>
      <span aria-hidden="true">{arrow} </span>
      {formatInr(value, 2, { signed: true })}
    </span>
  );
}

interface CapExposure {
  currentSectorPct: number;
  projectedSectorPct: number;
  capPct: number;
  currentDeployedPct: number;
  projectedDeployedPct: number;
  deployedCapPct: number;
}

export default function EquityDeliveryPage() {
  const { setActiveProvenance } = useTerminal();
  const [advanceTab, setAdvanceTab] = useState<AdvanceTab>("plans");
  const [paperProof, setPaperProof] = useState<PaperProof | null>(null);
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

  const [qtyText, setQtyText] = useState<Record<string, string>>({});
  const [capOverride, setCapOverride] = useState<{ sig: DeliverySignal; exposure: CapExposure } | null>(null);
  const [approveConfirm, setApproveConfirm] = useState<DeliverySignal | null>(null);
  const [rejectConfirm, setRejectConfirm] = useState<DeliverySignal | null>(null);
  const [exitConfirm, setExitConfirm] = useState<DeliveryPosition | null>(null);
  const [tighterSlConfirm, setTighterSlConfirm] = useState<{ pos: DeliveryPosition; newSl: number } | null>(null);
  const [riskConfirm, setRiskConfirm] = useState<{
    pos: DeliveryPosition;
    payload: { stop_loss: number; target_1: number; target_2: number };
    oldRiskInr: number;
    newRiskInr: number;
  } | null>(null);
  const [riskFormText, setRiskFormText] = useState<{ stop_loss: string; target_1: string; target_2: string }>({
    stop_loss: "",
    target_1: "",
    target_2: "",
  });
  const [liveModeConfirm, setLiveModeConfirm] = useState(false);
  const [liveTotp, setLiveTotp] = useState("");
  const [liveMfaBusy, setLiveMfaBusy] = useState(false);
  const [liveMfaError, setLiveMfaError] = useState<string | null>(null);
  const [mfaExpiresAtMs, setMfaExpiresAtMs] = useState<number | null>(null);
  const [mfaActive, setMfaActive] = useState(false);
  const [settingsDraft, setSettingsDraft] = useState<{ capital: string; sectorPct: number; autoPilot: boolean } | null>(null);
  const [autoPilotConfirm, setAutoPilotConfirm] = useState(false);
  const [lastSyncedMs, setLastSyncedMs] = useState<number | null>(null);
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  const [partialLoadWarning, setPartialLoadWarning] = useState<string | null>(null);
  const killSwitch = useKillSwitch();
  const [expandedId, setExpandedId] = useState<string | null>(null);

  const [editingRiskId, setEditingRiskId] = useState<string | null>(null);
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

  useEffect(() => {
    if (mfaExpiresAtMs === null) {
      setMfaActive(false);
      return;
    }
    const remain = mfaExpiresAtMs - Date.now();
    if (remain <= 0) {
      setMfaActive(false);
      return;
    }
    setMfaActive(true);
    const t = window.setTimeout(() => setMfaActive(false), remain);
    return () => window.clearTimeout(t);
  }, [mfaExpiresAtMs]);

  // Live-lock state from the backend paper-proof gate (honest lock UI):
  // unknown (fetch failed) never blocks, locked always blocks LIVE switch.
  useEffect(() => {
    if (!getStoredAccessToken()) return;
    let cancelled = false;
    apiRequestParsed<PaperProof>("/equity-delivery/paper-proof", DeliveryPaperProofSchema)
      .then((proof) => {
        if (!cancelled) setPaperProof(proof);
      })
      .catch(() => {
        if (!cancelled) setPaperProof(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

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
            }).then(
              (v) => ({ ok: true as const, v }),
              () => ({ ok: false as const, v: { sectors: [] as string[] } })
            ),
            apiRequest<{ agents: DeliveryAgentCard[] }>("/equity-delivery/agents", {
              signal: controller.signal,
            }).then(
              (v) => ({ ok: true as const, v }),
              () => ({ ok: false as const, v: { agents: [] as DeliveryAgentCard[] } })
            ),
            apiRequest<DeliverySettings>("/equity-delivery/settings", {
              signal: controller.signal,
            }).then(
              (v) => ({ ok: true as const, v }),
              () => ({ ok: false as const, v: null })
            ),
            apiRequest<DeliveryAnalytics>("/equity-delivery/analytics", {
              signal: controller.signal,
            }).then(
              (v) => ({ ok: true as const, v }),
              () => ({ ok: false as const, v: null })
            ),
          ]);
          if (controller.signal.aborted) return;
          const loadedSignals = sigRes.signals || [];
          setSignals(loadedSignals);
          setPositions(posRes.positions || []);
          if (secRes.ok) setSectors(secRes.v.sectors || []);
          setDeliveryAgents(agRes.v.agents || []);
          if (setRes.ok && setRes.v) {
            setSettings(setRes.v);
            setCapitalInr(setRes.v.capital_inr);
            setSettingsLoaded(true);
          } else {
            setSettingsLoaded(false);
          }
          if (anRes.ok && anRes.v) {
            setAnalytics(anRes.v);
          }
          const partialFailures = [
            !secRes.ok ? "sector filter" : null,
            !agRes.ok ? "agent committee" : null,
            !setRes.ok ? "delivery settings" : null,
            !anRes.ok ? "analytics" : null,
          ].filter(Boolean);
          if (partialFailures.length > 0) {
            setPartialLoadWarning(
              `Some panels failed to load (${partialFailures.join(", ")}). Signals and holdings below are current; settings Save stays disabled until settings load.`
            );
          } else {
            setPartialLoadWarning(null);
          }
          // Page provenance is derived from the whole loaded set below —
          // never from the first signal alone (C14).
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
            }).then(
              (v) => ({ ok: true as const, v }),
              () => ({ ok: false as const, v: null })
            ),
          ]);
          if (controller.signal.aborted) return;
          const loadedSignals = sigRes.signals || [];
          setSignals(loadedSignals);
          setPositions(posRes.positions || []);
          if (anRes.ok && anRes.v) {
            setAnalytics(anRes.v);
          }
        }
        setLastSyncedMs(Date.now());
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
    [horizon, sectorFilter, statusFilter]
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
          // Stamp sync freshness from the quote's own timestamp and
          // provenance, never receipt time: a stale tick must not read
          // as freshly synced (M9).
          const quoteTsRaw =
            typeof p.quote_ts_utc === "string"
              ? p.quote_ts_utc
              : typeof p.quote_ts_ist === "string"
                ? p.quote_ts_ist
                : null;
          const quoteTsMs = quoteTsRaw ? new Date(quoteTsRaw).getTime() : NaN;
          const provenance = typeof p.provenance === "string" ? p.provenance.toUpperCase() : "";
          const quoteFresh =
            p.is_fresh !== false &&
            p.is_valid !== false &&
            provenance !== "STALE" &&
            (!Number.isFinite(quoteTsMs) || Date.now() - quoteTsMs <= 30_000);
          if (quoteFresh) {
            const stampDate = Number.isFinite(quoteTsMs) ? new Date(quoteTsMs) : new Date();
            setLastSyncedIst(
              stampDate.toLocaleTimeString("en-IN", { timeZone: "Asia/Kolkata", hour12: false })
            );
            setLastSyncedMs(stampDate.getTime());
          }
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
        setNotice({
          message: "Symbol suggestions unavailable — type the full symbol and press Ask 7 Agents.",
          tone: "warning",
        });
      }
    }, 200);
    return () => window.clearTimeout(timer);
  }, [analyzeSymbol]);

  const handleSaveSettings = async (patch: Partial<DeliverySettings>) => {
    const prevSettings = settings;
    const prevCapital = capitalInr;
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
      // Revert the optimistic update: displayed settings must match the server.
      setSettings(prevSettings);
      setCapitalInr(prevCapital);
      setSettingsDraft(null);
      setNotice({
        message: `${err instanceof ApiError ? err.message : "Failed to save delivery settings"} — settings unchanged.`,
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

  const parseQty = useCallback(
    (sig: DeliverySignal): { qty: number | null; error: string | null } => {
      const raw = qtyText[sig.id];
      if (raw === undefined) return { qty: sig.suggested_qty, error: null };
      if (raw.trim() === "") return { qty: null, error: "Quantity is required." };
      const n = Number(raw);
      if (!Number.isFinite(n) || !Number.isInteger(n)) return { qty: null, error: "Quantity must be a whole number." };
      if (n < 1) return { qty: null, error: "Quantity must be at least 1." };
      const perShareRisk = Math.max(0, sig.entry_price - sig.stop_loss);
      const riskInr = perShareRisk * n;
      const budget = sig.max_risk_amount;
      if (perShareRisk > 0 && budget > 0 && riskInr > budget) {
        const maxQty = Math.floor(budget / perShareRisk);
        return {
          qty: null,
          error:
            maxQty >= 1
              ? `Qty breaches the per-trade risk budget ${formatInr(budget, 0)} for this signal — max ${maxQty} shares at this stop-loss.`
              : `Even 1 share risks ${formatInr(perShareRisk, 0)}, above the per-trade budget ${formatInr(budget, 0)} for this signal — this trade cannot be sized within budget.`,
        };
      }
      return { qty: n, error: null };
    },
    [qtyText]
  );

  const handleApprove = async (sig: DeliverySignal, bypassSectorCap = false) => {
    if (busyId) return;
    const { qty, error: qtyError } = parseQty(sig);
    if (qty === null) {
      setNotice({ message: qtyError ?? "Invalid quantity.", tone: "error" });
      return;
    }
    setBusyId(sig.id);
    setNotice(null);
    try {
      const res = await apiRequest<{ status: string; position: DeliveryPosition }>(
        `/equity-delivery/signals/${sig.id}/approve`,
        {
          method: "POST",
          body: JSON.stringify({
            mode,
            qty_override: qty !== sig.suggested_qty ? qty : null,
            bypass_sector_cap: bypassSectorCap,
          }),
        }
      );
      setApproveConfirm(null);
      setCapOverride(null);
      setNotice({
        message: `${res.position.mode} CNC BUY placed for ${res.position.qty} ${res.position.trading_symbol} @ ${formatInr(res.position.avg_price)}${res.position.mode === "LIVE" ? " — real-money delivery order." : " — simulated paper order."}`,
        tone: "success",
      });
      await loadData();
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : "Failed to approve CNC order";
      const lower = msg.toLowerCase();
      if (lower.includes("sector cap exceeded") || lower.includes("deployment cap exceeded")) {
        // Explicit override dialog with computed exposure — never a silent
        // relabelled second click on the same button (C6). A cap refusal
        // is the server rejecting before submission, so "NOT placed" is
        // proven here.
        setApproveConfirm(null);
        setCapOverride({ sig, exposure: computeCapExposure(sig, qty, sig.live_ltp ?? sig.entry_price) });
        setNotice({ message: `Order NOT placed: ${msg}`, tone: "error" });
      } else if (isOutcomeUnknownError(err)) {
        // Timeout/network/5xx proves nothing: a LIVE CNC order may exist.
        const outcome = describeActionFailure(err, {
          actionLabel: mode === "LIVE" ? "LIVE CNC order" : "Paper CNC order",
          symbol: sig.symbol,
          verifyHint:
            "check the positions below (refreshed) and, for LIVE, your broker order book before retrying.",
          fallback: "Failed to approve CNC order",
        });
        setNotice({ message: outcome.message, tone: outcome.tone });
        setApproveConfirm(null);
        void loadData(false);
      } else {
        setNotice({ message: `Order NOT placed — the server refused it: ${msg}`, tone: "error" });
      }
    } finally {
      setBusyId(null);
    }
  };

  const handleReject = async (signalId: string) => {
    setBusyId(signalId);
    try {
      await apiRequest(`/equity-delivery/signals/${signalId}/reject`, { method: "POST" });
      setRejectConfirm(null);
      setNotice({ message: "Signal rejected. No order was placed.", tone: "success" });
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

  const handleExit = async (pos: DeliveryPosition) => {
    if (busyId) return;
    setBusyId(pos.id);
    try {
      await apiRequest(`/equity-delivery/positions/${pos.id}/exit`, { method: "POST" });
      setExitConfirm(null);
      setNotice({
        message:
          pos.mode === "LIVE"
            ? `LIVE CNC exit submitted for ${pos.qty} ${pos.symbol}. Verify the sell fill with your broker.`
            : `Paper position exited for ${pos.symbol}. No real order was placed.`,
        tone: "success",
      });
      await loadData();
    } catch (err) {
      if (isOutcomeUnknownError(err)) {
        const outcome = describeActionFailure(err, {
          actionLabel: pos.mode === "LIVE" ? "LIVE CNC exit" : "Paper exit",
          symbol: pos.symbol,
          verifyHint:
            "check the positions below (refreshed) and, for LIVE, your broker order book before retrying the exit.",
          fallback: "Failed to exit position",
        });
        setNotice({ message: outcome.message, tone: outcome.tone });
        setExitConfirm(null);
        void loadData(false);
      } else {
        setNotice({
          message: `Exit NOT submitted for ${pos.symbol} — the server refused it: ${err instanceof ApiError ? err.message : "Failed to exit position"} The position may still be open.`,
          tone: "error",
        });
      }
    } finally {
      setBusyId(null);
    }
  };

  const validateRiskForm = (pos: DeliveryPosition): { payload: { stop_loss: number; target_1: number; target_2: number } | null; errors: string[]; warnings: string[] } => {
    const errors: string[] = [];
    const warnings: string[] = [];
    const sl = Number(riskFormText.stop_loss);
    const t1 = Number(riskFormText.target_1);
    const t2 = Number(riskFormText.target_2);
    if (riskFormText.stop_loss.trim() === "" || !Number.isFinite(sl) || sl <= 0) errors.push("Stop-loss must be a number greater than ₹0.");
    if (riskFormText.target_1.trim() === "" || !Number.isFinite(t1) || t1 <= 0) errors.push("Target 1 must be a number greater than ₹0.");
    if (riskFormText.target_2.trim() === "" || !Number.isFinite(t2) || t2 <= 0) errors.push("Target 2 must be a number greater than ₹0.");
    if (errors.length > 0) return { payload: null, errors, warnings };
    if (!(sl < t1 && t1 < t2)) errors.push(`Levels must be ordered SL < T1 < T2 (entered SL ${formatInr(sl)}, T1 ${formatInr(t1)}, T2 ${formatInr(t2)}).`);
    if (sl >= pos.current_price) errors.push(`Stop-loss ${formatInr(sl)} is at/above LTP ${formatInr(pos.current_price)} — saving it would exit the position immediately.`);
    if (t1 <= pos.current_price) warnings.push(`Target 1 ${formatInr(t1)} is at/below LTP ${formatInr(pos.current_price)} — it would trigger immediately.`);
    if (t2 <= pos.current_price) warnings.push(`Target 2 ${formatInr(t2)} is at/below LTP ${formatInr(pos.current_price)} — it would trigger immediately.`);
    if (sl > pos.avg_price) warnings.push(`Stop-loss ${formatInr(sl)} is above your average price ${formatInr(pos.avg_price)} — this locks in profit if hit.`);
    const distPct = ((pos.current_price - sl) / pos.current_price) * 100;
    if (distPct < 1) warnings.push(`Stop-loss is only ${distPct.toFixed(2)}% below LTP — normal noise may trigger it.`);
    return { payload: errors.length === 0 ? { stop_loss: sl, target_1: t1, target_2: t2 } : null, errors, warnings };
  };

  const saveRiskPayload = async (pos: DeliveryPosition, payload: { stop_loss: number; target_1: number; target_2: number }) => {
    if (busyId) return;
    setBusyId(pos.id);
    try {
      await apiRequest(`/equity-delivery/positions/${pos.id}/risk`, {
        method: "PATCH",
        body: JSON.stringify(payload),
      });
      setEditingRiskId(null);
      setRiskConfirm(null);
      setTighterSlConfirm(null);
      setNotice({
        message: `Updated ${pos.symbol} risk levels: SL ${formatInr(payload.stop_loss)} • T1 ${formatInr(payload.target_1)} • T2 ${formatInr(payload.target_2)}.`,
        tone: "success",
      });
      await loadData(false);
    } catch (err) {
      setNotice({
        message: err instanceof ApiError ? err.message : "Failed to update SL/Targets — levels unchanged",
        tone: "error",
      });
    } finally {
      setBusyId(null);
    }
  };

  const handleSaveRisk = async (pos: DeliveryPosition) => {
    const { payload, errors } = validateRiskForm(pos);
    if (!payload) {
      setNotice({ message: `Risk levels NOT saved: ${errors[0] ?? "Invalid levels."}`, tone: "error" });
      return;
    }
    const oldRiskInr = Math.max(0, pos.avg_price - pos.trailing_sl) * pos.qty;
    const newRiskInr = Math.max(0, pos.avg_price - payload.stop_loss) * pos.qty;
    const adverse = payload.stop_loss < pos.trailing_sl;
    if (adverse) {
      // Widening the stop increases max loss — confirm with the ₹ delta (H14).
      setRiskConfirm({ pos, payload, oldRiskInr, newRiskInr });
      return;
    }
    await saveRiskPayload(pos, payload);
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

  const provenanceLabel = useMemo(() => {
    const uniq = Array.from(new Set(signals.map((x) => x.data_provenance).filter(Boolean)));
    if (uniq.length === 0) return null;
    if (uniq.length === 1) return uniq[0];
    return "MIXED";
  }, [signals]);

  useEffect(() => {
    if (provenanceLabel && provenanceLabel !== "MIXED") {
      setActiveProvenance(provenanceLabel);
    }
  }, [provenanceLabel, setActiveProvenance]);

  // Settings draft mirrors saved settings until the user edits (explicit Save, L4).
  useEffect(() => {
    setSettingsDraft((prev) => {
      const next = {
        capital: String(settings.capital_inr),
        sectorPct: settings.max_sector_pct,
        autoPilot: settings.auto_trade_paper,
      };
      if (
        prev &&
        (prev.capital !== String(settings.capital_inr) ||
          prev.sectorPct !== settings.max_sector_pct ||
          prev.autoPilot !== settings.auto_trade_paper)
      ) {
        // Keep the user's in-progress draft; only initialise when absent.
        return prev;
      }
      return next;
    });
  }, [settings]);

  const settingsDirty = settingsDraft
    ? settingsDraft.capital !== String(settings.capital_inr) ||
      settingsDraft.sectorPct !== settings.max_sector_pct ||
      settingsDraft.autoPilot !== settings.auto_trade_paper
    : false;
  const capitalDraftNum = settingsDraft ? Number(settingsDraft.capital) : NaN;
  const capitalDraftError =
    settingsDraft && settingsDraft.capital.trim() !== "" && (!Number.isFinite(capitalDraftNum) || capitalDraftNum < 10000)
      ? "Capital must be at least ₹10,000."
      : settingsDraft && settingsDraft.capital.trim() === ""
        ? "Capital is required."
        : null;

  async function saveSettingsDraft() {
    if (!settingsDraft || capitalDraftError || savingSettings) return;
    await handleSaveSettings({
      capital_inr: Math.round(capitalDraftNum),
      max_sector_pct: settingsDraft.sectorPct,
      auto_trade_paper: settingsDraft.autoPilot,
    });
    setSettingsDraft(null);
  }

  function computeCapExposure(sig: DeliverySignal, qty: number, price: number): CapExposure {
    const cap = Math.max(10000, capitalInr);
    const open = positions.filter((x) => x.status === "OPEN");
    const sectorTotal = open
      .filter((x) => x.sector.trim().toLowerCase() === sig.sector.trim().toLowerCase())
      .reduce((acc, x) => acc + x.avg_price * Math.max(x.qty, x.initial_qty), 0);
    const deployedTotal = open.reduce((acc, x) => acc + x.avg_price * Math.max(x.qty, x.initial_qty), 0);
    const proposed = qty * price;
    return {
      currentSectorPct: Math.round((sectorTotal / cap) * 1000) / 10,
      projectedSectorPct: Math.round(((sectorTotal + proposed) / cap) * 1000) / 10,
      capPct: settings.max_sector_pct,
      currentDeployedPct: Math.round((deployedTotal / cap) * 1000) / 10,
      projectedDeployedPct: Math.round(((deployedTotal + proposed) / cap) * 1000) / 10,
      deployedCapPct: settings.max_deployed_pct,
    };
  }

  async function confirmLiveMode() {
    if (liveMfaBusy) return;
    if (!mfaActive && !/^\d{6}$/.test(liveTotp.trim())) {
      setLiveMfaError("Enter the 6-digit TOTP to step up MFA before enabling LIVE CNC mode.");
      return;
    }
    setLiveMfaBusy(true);
    setLiveMfaError(null);
    try {
      if (!mfaActive) {
        const res = await apiRequest<{ access_token?: string; mfa_verified_at?: string; expires_in_seconds?: number }>(
          "/auth/mfa/step-up",
          { method: "POST", body: JSON.stringify({ code: liveTotp.trim() }) }
        );
        if (res.access_token && typeof window !== "undefined") {
          const refTok = window.localStorage.getItem("aioi_refresh_token") || "";
          setStoredTokens(res.access_token, refTok, false);
        }
        const ttlSec = res.expires_in_seconds && res.expires_in_seconds > 0 ? res.expires_in_seconds : 300;
        const verifiedMs = res.mfa_verified_at ? new Date(res.mfa_verified_at).getTime() : NaN;
        setMfaExpiresAtMs((Number.isFinite(verifiedMs) ? verifiedMs : Date.now()) + ttlSec * 1000);
        setLiveTotp("");
      }
      setMode("LIVE");
      setLiveModeConfirm(false);
      setNotice({
        message: "LIVE CNC mode enabled with fresh MFA. Approvals now place real-money delivery orders.",
        tone: "warning",
      });
    } catch (err) {
      setLiveMfaError(
        `${err instanceof Error ? err.message : "MFA step-up failed"} LIVE mode was NOT enabled.`
      );
    } finally {
      setLiveMfaBusy(false);
    }
  }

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
          subtitle="MTF (1W+1D) • NSE Bhavcopy Delivery% Live Fundamentals & News/Social 7-Agent Committee ATR Trailing SL"
          badge={
            <div className="flex flex-wrap items-center gap-2">
              {provenanceLabel === "MIXED" ? (
                <StatusPill tone="warn">PROVENANCE MIXED</StatusPill>
              ) : provenanceLabel ? (
                <ProvenanceBadge label={provenanceLabel} />
              ) : (
                <StatusPill tone="warn">PROVENANCE UNKNOWN</StatusPill>
              )}
              <StaleChip updatedAt={lastSyncedMs} staleAfterMs={30000} warnAfterMs={15000} />
              <span className="inline-flex items-center gap-1.5 text-data font-mono text-terminal-muted">
                <span
                  className={`w-1.5 h-1.5 rounded-full ${wsConnected ? "bg-profit-solid animate-pulse" : "bg-warn-solid"}`}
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
                    { id: "SWING", label: "Swing (3–15d)" },
                    { id: "POSITIONAL", label: "Positional (2–12w)" },
                    { id: "BREAKOUT_RADAR", label: "Breakout Radar (10%+)" },
                  ] as const
                ).map((h) => (
                  <Button variant="tab" size="sm" pressed={horizon === h.id} key={h.id} onClick={() => {
                      setHorizon(h.id);
                      setSectorFilter("");
                    }}>
                    {h.label}
                  </Button>
                ))}
              </div>

              <div className="flex rounded-lg border border-terminal-border bg-terminal-surface p-0.5">
                {(["PAPER", "LIVE"] as ExecutionMode[]).map((m) => (
                  <Button
                    variant={mode === m ? (m === "LIVE" ? "live" : "primary") : "tab"}
                    size="sm"
                    pressed={mode === m}
                    key={m}
                    onClick={() => {
                      if (m === "LIVE" && mode !== "LIVE" && paperProof?.live_locked) {
                        setAdvanceTab("proof");
                        setNotice({
                          message: `${paperProofHeadline(paperProof)} Live CNC stays locked until every paper-proof criterion is met — see the Paper Proof tab.`,
                          tone: "warning",
                        });
                      } else if (m === "LIVE" && mode !== "LIVE") {
                        setLiveMfaError(null);
                        setLiveModeConfirm(true);
                      } else if (m === "PAPER" && mode !== "PAPER") {
                        setMode("PAPER");
                        setNotice({ message: "Paper mode restored. Approvals are simulated again.", tone: "success" });
                      }
                    }}>
                    {m === "LIVE" ? "Live CNC" : "Paper Mode"}
                  </Button>
                ))}
              </div>

              <Button variant="ai" className="transition" onClick={handleScan} disabled={scanning}>
                <Sparkles className="w-3.5 h-3.5" />
                <span>{scanning ? "Scanning AI..." : "Run AI Scan"}</span>
              </Button>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice.message} tone={notice.tone} />}
        {partialLoadWarning && (
          <NoticeBanner tone="warning" message={partialLoadWarning} action={{ label: "Retry load", onClick: () => void loadData(true) }} />
        )}

        {mode === "LIVE" && (
          <div
            role="alert"
            className="rounded-lg border border-live-border bg-live-bg px-4 py-3 text-sm font-bold text-live"
          >
            LIVE CNC MODE — approvals place real-money delivery orders with your broker.
            {mfaActive ? " MFA step-up is active." : " MFA step-up has expired — live approvals will be rejected until you re-verify."}
          </div>
        )}
        {paperProof?.live_locked && mode !== "LIVE" && (
          <NoticeBanner
            tone="warning"
            message={`${paperProofHeadline(paperProof)} Paper results are simulated evidence only — they are not live results.`}
            action={{ label: "View Paper Proof", onClick: () => setAdvanceTab("proof") }}
          />
        )}
        {killSwitch.active && (
          <NoticeBanner
            tone="error"
            message="Kill switch is ACTIVE — live CNC approvals are blocked by the risk engine. Paper remain available."
            action={{ label: "Open Risk Center", href: "/risk" }}
          />
        )}

        {horizon === "BREAKOUT_RADAR" && (
          <NoticeBanner
            tone="info"
            message="Breakout Radar Guardrails Active: Scans liquid high-momentum small/mid-caps for MTF + VCP BB-Squeeze Volume Surge. Risk capped at 0.5%/trade (8% max allocation) with Circuit-Proximity Penalty above +7% intraday move."
          />
        )}

        {/* Macro Regime, Portfolio Utilization & Paper Auto-Pilot Risk Strip */}
        <section className="terminal-card p-3 flex flex-wrap items-center justify-between gap-3 text-xs">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-data">
              NIFTY: <strong>{analytics?.regime?.nifty_regime || "NEUTRAL"}</strong>
            </span>
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-data">
              FII/DII: <strong>{analytics?.regime?.fii_bias || "NEUTRAL"}</strong>
            </span>
            <span className="rounded bg-terminal-surface border border-terminal-border px-2 py-1 font-mono text-data">
              NSE Bhavcopy:{" "}
              <strong>
                {analytics?.regime?.nse_bhav_symbols
                  ? `${analytics.regime.nse_bhav_symbols} EQ (Avg ${analytics.regime.avg_delivery_pct ?? "-"}%)`
                  : "Proxy Ready"}
              </strong>
            </span>
            {analytics && analytics.closed_trades > 0 && (
              <span className="rounded bg-profit/15 px-2 py-1 font-mono text-data text-profit">
                Hit Rate: <strong>{analytics.win_rate_pct}%</strong> ({analytics.closed_trades} closed • PF{" "}
                {analytics.profit_factor}x)
              </span>
            )}
          </div>

          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-center gap-1.5 text-data font-mono">
              <span className="text-terminal-muted">Deployed:</span>
              <strong>{analytics?.deployed_pct ?? 0}%</strong>
              <span className="text-terminal-muted">/ {settings.max_deployed_pct}%</span>
            </div>

            <div className="flex items-center gap-1.5 text-data">
              <span className="text-terminal-muted">Max Sector %:</span>
              <select
                aria-label="Max sector percent"
                value={settingsDraft?.sectorPct ?? settings.max_sector_pct}
                disabled={savingSettings || !settingsDraft}
                onChange={(e) =>
                  setSettingsDraft((d) => (d ? { ...d, sectorPct: Number(e.target.value) } : d))
                }
                className="rounded border border-terminal-border bg-terminal-bg px-1.5 py-0.5 text-data font-mono text-terminal-text min-h-[40px]"
              >
                {[25, 35, 50, 75, 100].map((v) => (
                  <option key={v} value={v}>
                    {v}%
                  </option>
                ))}
              </select>
              <span className="text-terminal-muted">saved: {settings.max_sector_pct}%</span>
            </div>

            <label className="inline-flex min-h-[40px] items-center gap-1.5 rounded border border-terminal-border bg-terminal-surface px-2 py-1 text-data cursor-pointer">
              <input
                type="checkbox"
                checked={settingsDraft?.autoPilot ?? settings.auto_trade_paper}
                disabled={savingSettings || !settingsDraft}
                onChange={(e) => {
                  if (e.target.checked && !settings.auto_trade_paper) {
                    // Enabling Auto-Pilot needs an explicit rules confirmation (L4).
                    setAutoPilotConfirm(true);
                  } else {
                    setSettingsDraft((d) => (d ? { ...d, autoPilot: e.target.checked } : d));
                  }
                }}
                className="accent-info"
              />
              <Zap className={`w-3 h-3 ${(settingsDraft?.autoPilot ?? settings.auto_trade_paper) ? "text-warn" : "text-terminal-muted"}`} />
              <span className="font-semibold text-terminal-text">Paper Auto-Pilot</span>
              <span className="text-terminal-muted">
                (paper only: auto-buys up to 2 STRONG_BUY setups with ≥80% committee agreement and zero vetoes per scan)
              </span>
              {mode === "LIVE" && (
                <span className="text-meta font-mono text-live font-semibold">(Live stays manual)</span>
              )}
            </label>
            <Button
              variant="primary"
              busy={savingSettings}
              busyLabel="Saving…"
              disabled={!settingsDirty || Boolean(capitalDraftError) || !settingsLoaded}
              onClick={() => void saveSettingsDraft()}
            >
              Save settings
            </Button>
            {settingsDirty && (
              <span className="text-data font-semibold text-warn" role="status">
                Unsaved changes — nothing is applied until you save.
              </span>
            )}
          </div>
        </section>

        {/* Summary KPI Strip */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="terminal-card p-3.5">
            <div className="text-data uppercase text-terminal-muted font-medium">High-Conviction Setups</div>
            <div className="text-xl font-bold text-terminal-text mt-1">{metrics.highConviction}</div>
            <div className="text-data text-terminal-muted">AI Score ≥ 75 ({horizon})</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-data uppercase text-terminal-muted font-medium">Open CNC Holdings</div>
            <div className="text-xl font-bold text-terminal-text mt-1">{metrics.openCount}</div>
            <div className="text-data text-terminal-muted">Deployed {formatInr(metrics.deployedCapital)}</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-data uppercase text-terminal-muted font-medium">Unrealized MTM</div>
            <div className={`text-xl font-bold mt-1 font-mono ${pnlTone(metrics.totalUnrealized)}`}>
              {formatInr(metrics.totalUnrealized)}
            </div>
            <div className="text-data text-terminal-muted">Live Trailing SL Protected</div>
          </div>
          <div className="terminal-card p-3.5">
            <div className="text-data uppercase text-terminal-muted font-medium">Realized Delivery P&amp;L</div>
            <div className={`text-xl font-bold mt-1 font-mono ${pnlTone(metrics.totalRealized)}`}>
              {formatInr(metrics.totalRealized)}
            </div>
            <div className="text-data text-terminal-muted">Includes 50% T1 bookings</div>
          </div>
        </div>

        {/* Advance tabs: Trade Plans | Scanner | Portfolio | Journal | Paper Proof */}
        <div
          className="flex flex-wrap gap-1 rounded-lg border border-terminal-border bg-terminal-surface p-1"
          role="tablist"
          aria-label="Equity delivery sections"
        >
          {ADVANCE_TABS.map((t) => (
            <Button
              key={t.id}
              variant="tab"
              pressed={advanceTab === t.id}
              aria-selected={advanceTab === t.id}
              role="tab"
              onClick={() => setAdvanceTab(t.id)}
            >
              {t.label}
              {t.id === "proof" && paperProof?.live_locked ? " (live locked)" : ""}
            </Button>
          ))}
        </div>

        {advanceTab === "plans" && <PlansSection />}

        {advanceTab === "scanner" && (
          <>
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
              <label htmlFor="delivery-capital" className="text-terminal-muted">Capital ₹:</label>
              <input
                id="delivery-capital"
                type="number"
                min={10000}
                step={50000}
                aria-invalid={capitalDraftError ? true : undefined}
                aria-describedby={capitalDraftError ? "delivery-capital-error" : undefined}
                value={settingsDraft?.capital ?? String(capitalInr)}
                onChange={(e) =>
                  setSettingsDraft((d) => (d ? { ...d, capital: e.target.value } : d))
                }
                className="w-28 rounded-md border border-terminal-border bg-terminal-bg px-2 py-1.5 text-xs font-mono text-terminal-text min-h-[40px]"
              />
              <span className="text-terminal-muted">saved: {formatInr(settings.capital_inr, 0)}</span>
              {capitalDraftError && (
                <span id="delivery-capital-error" role="alert" className="font-semibold text-loss">
                  {capitalDraftError}
                </span>
              )}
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
                      <Button variant="ghost" className="w-full text-left justify-between" key={`${opt.exchange}-${opt.token}`} onMouseDown={(e) => {
                          e.preventDefault();
                          setAnalyzeSymbol(opt.symbol);
                          setShowSuggestions(false);
                        }}>
                        <span className="font-mono font-semibold text-terminal-text">{opt.symbol}</span>
                        <span className="text-meta text-terminal-muted">{opt.trading_symbol}</span>
                      </Button>
                    ))}
                  </div>
                )}
              </div>
              <Button variant="primary" type="submit" disabled={analyzingSym || !analyzeSymbol.trim()}>
                <Bot className="w-3.5 h-3.5" />
                <span>{analyzingSym ? "Analyzing..." : "Ask 7 Agents"}</span>
              </Button>
            </form>
          </div>

          {sectorBreadth.length > 0 && (
            <div className="flex flex-wrap items-center gap-1.5 pt-2 border-t border-terminal-border/60 text-data">
              <span className="text-terminal-muted mr-1">Sector Breadth:</span>
              <Button variant="tab" size="sm" pressed={sectorFilter === ""} onClick={() => setSectorFilter("")}>
                All ({signals.length})
              </Button>
              {sectorBreadth.map((sb) => (
                <Button variant="tab" size="sm" pressed={sectorFilter === sb.sector} className="font-mono" key={sb.sector} onClick={() => setSectorFilter(sectorFilter === sb.sector ? "" : sb.sector)}>
                  {sb.sector} ({sb.count} · {sb.avgScore})
                </Button>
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
            <Button variant="outline" className="w-full justify-between text-left" onClick={() => setShowCommittee((v) => !v)}>
              <div className="flex items-center gap-2">
                <Bot className="w-4 h-4 text-profit" />
                <span className="text-xs font-semibold text-terminal-text">
                  Equity Delivery AI Agent Committee ({deliveryAgents.length} Specialists)
                </span>
                <span className="text-data text-terminal-muted hidden sm:inline">
                  Trend/VCP • Delivery% • Fundamentals • Live News • Social Buzz • Circuit-Guard • Debate Judge
                </span>
              </div>
              {showCommittee ? (
                <ChevronUp className="w-4 h-4 text-terminal-muted" />
              ) : (
                <ChevronDown className="w-4 h-4 text-terminal-muted" />
              )}
            </Button>
            {showCommittee && (
              <div className="p-3 grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7 gap-2.5">
                {deliveryAgents.map((ag) => (
                  <div
                    key={ag.agent_key}
                    className="rounded-lg border border-terminal-border bg-terminal-bg/60 p-2.5 space-y-1.5 text-data"
                  >
                    <div className="flex items-center justify-between gap-1">
                      <span className="font-semibold text-terminal-text truncate">{ag.name}</span>
                      <span
                        className={`shrink-0 rounded px-1.5 py-0.5 text-meta font-mono font-bold ${
                          ag.latest_used_nim
                            ? "bg-profit/15 text-profit"
                            : "bg-info/15 text-info"
                        }`}
                      >
                        {ag.latest_status}
                      </span>
                    </div>
                    <div className="text-meta text-violet font-medium">{ag.specialty}</div>
                    <p className="text-meta text-terminal-muted line-clamp-2">
                      {ag.latest_output?.summary || ag.role_description}
                    </p>
                    {ag.latest_symbol && ag.latest_output && (
                      <div className="flex items-center justify-between pt-1 border-t border-terminal-border/60 font-mono text-meta">
                        <span className="text-terminal-text font-semibold">{ag.latest_symbol}</span>
                        <span className="text-profit">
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
              <Brain className="w-4 h-4 text-violet" />
              <h2 className="text-sm font-semibold text-terminal-text">
                AI Delivery Signals ({filteredSignals.length}/{signals.length})
              </h2>
            </div>

            <div className="flex flex-wrap items-center gap-2 text-xs">
              <div className="flex rounded border border-terminal-border bg-terminal-bg p-0.5">
                {(["PENDING", "APPROVED", "ALL"] as SignalStatusFilter[]).map((sf) => (
                  <Button variant="tab" size="sm" pressed={statusFilter === sf} className="font-mono" key={sf} onClick={() => setStatusFilter(sf)}>
                    {sf === "PENDING" ? "Active" : sf}
                  </Button>
                ))}
              </div>

              <div className="flex rounded border border-terminal-border bg-terminal-bg p-0.5">
                {(["ALL", "STRONG_BUY", "ACCUMULATE", "WATCH"] as VerdictFilter[]).map((vf) => (
                  <Button variant="tab" size="sm" pressed={verdictFilter === vf} className="font-mono" key={vf} onClick={() => setVerdictFilter(vf)}>
                    {vf}
                  </Button>
                ))}
              </div>

              <label className="inline-flex items-center gap-1 text-data text-terminal-muted cursor-pointer">
                <input
                  type="checkbox"
                  checked={hideTraps}
                  onChange={(e) => setHideTraps(e.target.checked)}
                  className="accent-loss"
                />
                <span>Hide Pump/Veto</span>
              </label>

              <select
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as SortField)}
                aria-label="Sort signals by"
                className="min-h-[40px] rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-data text-terminal-text"
              >
                <option value="ai_score">Sort: AI Score</option>
                <option value="agreement">Sort: Agreement %</option>
                <option value="buzz">Sort: Social Buzz</option>
                <option value="rr_t2">Sort: R:R (T2)</option>
                <option value="daily_chg">Sort: Daily %</option>
                <option value="delivery_pct">Sort: Delivery %</option>
              </select>

              <Button variant="outline" className="text-data" onClick={() => void loadData(true)} disabled={loading}>
                <RefreshCw className={`w-3 h-3 ${loading ? "animate-spin" : ""}`} />
                <span>Refresh</span>
              </Button>
            </div>
          </div>

          {loading && signals.length === 0 ? (
            <div className="p-4">
              <SkeletonRows rows={4} />
            </div>
          ) : filteredSignals.length === 0 && notice?.tone === "error" ? (
            <div className="p-4">
              <PanelError message={notice.message} onRetry={() => void loadData(true)} />
            </div>
          ) : filteredSignals.length === 0 ? (
            <div className="p-4">
              <EmptyState
                icon={TrendingUp}
                title="No matching Equity Delivery signals"
                description="Click 'Run AI Scan' or broaden your Verdict / Hide Pump filters to view setups."
              />
            </div>
          ) : (
            <div className="overflow-x-auto">
              <p className="px-4 pt-2 text-data text-terminal-muted">
                Factor scores (0–100): Technical · Delivery % · Sector regime · Fundamentals · News sentiment.
                Risk line under Qty shows max loss at the stop-loss and reward:risk to T1/T2 at the entered quantity.
              </p>
              <Table
                caption={
                  <>
                    AI equity delivery signals with factor scores, live price, stop-loss ladder, quantity risk and approval actions. Sorted by{" "}
                    {sortBy === "ai_score"
                      ? "AI score"
                      : sortBy === "agreement"
                        ? "agreement percent"
                        : sortBy === "buzz"
                          ? "social buzz"
                          : sortBy === "rr_t2"
                            ? "reward to risk to target 2"
                            : sortBy === "daily_chg"
                              ? "daily percent change"
                              : "delivery percent"}{" "}
                    descending.
                  </>
                }
                className="min-w-[980px]"
              >
                <TableHead>
                  <Tr>
                    <Th scope="col" className="sticky left-0 z-10 bg-terminal-surface">Stock / Sector</Th>
                    <Th scope="col" className="">AI Score</Th>
                    <Th scope="col" className="">5-Factor &amp; MTF</Th>
                    <Th scope="col" className="">Live / Entry</Th>
                    <Th scope="col" className="">SL – T1 – T2 Ladder</Th>
                    <Th scope="col" className="">Qty, Risk &amp; Est. Fees</Th>
                    <Th scope="col" className="text-right">Action</Th>
                  </Tr>
                </TableHead>
                <tbody className="divide-y divide-terminal-border">
                  {filteredSignals.map((sig) => {
                    const isExpanded = expandedId === sig.id;
                    const qtyParsed = parseQty(sig);
                    const qtyVal = qtyParsed.qty ?? sig.suggested_qty;
                    const ltpNow = sig.live_ltp ?? sig.entry_price;
                    const estCharges = sig.est_charges_buy?.total_charges ?? 0;
                    const scaledCharges =
                      sig.suggested_qty > 0 ? (estCharges * qtyVal) / sig.suggested_qty : estCharges;
                    const perShareRisk = Math.max(0, sig.entry_price - sig.stop_loss);
                    const riskInr = perShareRisk * qtyVal;
                    const riskPctCapital = capitalInr > 0 ? (riskInr / capitalInr) * 100 : 0;
                    const rrT1 = perShareRisk > 0 ? (sig.target_1 - sig.entry_price) / perShareRisk : null;
                    const rrT2 = perShareRisk > 0 ? (sig.target_2 - sig.entry_price) / perShareRisk : null;
                    const liveBlocked = mode === "LIVE" && (killSwitch.active || !mfaActive);
                    const socialPosts = sig.ai_thesis?.social_metrics?.social_posts || [];
                    return (
                      <React.Fragment key={sig.id}>
                        <Tr className="hover:bg-terminal-surface/40 transition">
                          <Td className="">
                            <IconButton label={`${isExpanded ? "Collapse" : "Expand"} AI rationale for ${sig.symbol}`} aria-expanded={isExpanded} onClick={() => setExpandedId(isExpanded ? null : sig.id)}>
                              <div className="font-semibold text-terminal-text group-hover:text-violet flex items-center gap-1.5">
                                <span>{sig.symbol}</span>
                                {typeof sig.ai_thesis?.daily_change_pct === "number" && (
                                  <span
                                    className={`text-meta font-mono ${
                                      sig.ai_thesis.daily_change_pct >= 0
                                        ? "text-profit"
                                        : "text-loss"
                                    }`}
                                  >
                                    {sig.ai_thesis.daily_change_pct >= 0 ? "+" : ""}
                                    {sig.ai_thesis.daily_change_pct.toFixed(1)}%
                                  </span>
                                )}
                              </div>
                              <div className="text-data text-terminal-muted flex flex-wrap items-center gap-1">
                                <span>{sig.sector}</span>
                                {sig.ai_thesis?.mtf?.alignment_label && (
                                  <span
                                    className={`rounded px-1 py-0.2 text-meta font-mono font-semibold ${
                                      sig.ai_thesis.mtf.alignment_label === "WEEKLY_DAILY_ALIGNED"
                                        ? "bg-profit/15 text-profit"
                                        : "bg-info/15 text-info"
                                    }`}
                                  >
                                    {sig.ai_thesis.mtf.weekly_bias === "BULLISH" ? "1W+1D" : "MTF"}
                                  </span>
                                )}
                                {sig.ai_thesis?.circuit_guarded && (
                                  <span className="rounded bg-loss/15 px-1 py-0.2 text-meta font-semibold text-loss">
                                    CIRCUIT GUARD
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.pump_trap_risk && (
                                  <span className="rounded bg-loss/15 px-1 py-0.2 text-meta font-semibold text-loss">
                                    PUMP TRAP
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.hard_negative_catalyst && (
                                  <span className="rounded bg-loss/15 px-1 py-0.2 text-meta font-semibold text-loss">
                                    NEWS VETO
                                  </span>
                                )}
                                {sig.ai_thesis?.social_metrics?.hard_positive_catalyst && (
                                  <span className="rounded bg-profit/15 px-1 py-0.2 text-meta font-semibold text-profit">
                                    CATALYST
                                  </span>
                                )}
                                {typeof sig.ai_thesis?.social_metrics?.buzz_score === "number" &&
                                  sig.ai_thesis.social_metrics.source_status &&
                                  sig.ai_thesis.social_metrics.source_status !== "UNAVAILABLE" && (
                                    <span className="rounded bg-info/15 px-1 py-0.2 text-meta font-mono text-info">
                                      Buzz {Math.round(sig.ai_thesis.social_metrics.buzz_score)}
                                    </span>
                                  )}
                              </div>
                            </IconButton>
                            <SignalAdvanceBadges signal={sig} />
                          </Td>
                          <Td className="">
                            <span
                              className={`inline-flex items-center px-2 py-0.5 rounded font-bold text-data ${
                                sig.ai_score >= 75
                                  ? "bg-profit/15 text-profit"
                                  : "bg-warn/15 text-warn"
                              }`}
                            >
                              {sig.ai_score.toFixed(1)} • {sig.ai_thesis?.ai_verdict || sig.conviction}
                            </span>
                            {typeof sig.ai_thesis?.agreement_pct === "number" && (
                              <div className="text-meta font-mono text-terminal-muted mt-0.5">
                                Agree {sig.ai_thesis.agreement_pct.toFixed(0)}%
                                {sig.ai_thesis?.ml_model_active &&
                                  typeof sig.ai_thesis?.ml_win_prob_pct === "number" && (
                                    <span className="ml-1.5 text-profit font-semibold">
                                      · ML {sig.ai_thesis.ml_win_prob_pct.toFixed(0)}%
                                    </span>
                                  )}
                              </div>
                            )}
                          </Td>
                          <Td className="space-y-1">
                            <div className="flex flex-wrap gap-1">
                              <FactorPill label="T" value={sig.factor_breakdown.technical || 0} />
                              <FactorPill label="D%" value={sig.factor_breakdown.volume_delivery || 0} />
                              <FactorPill label="S" value={sig.factor_breakdown.sector_regime || 0} />
                              <FactorPill label="F" value={sig.factor_breakdown.fundamental || 0} />
                              <FactorPill label="N" value={sig.factor_breakdown.news_sentiment ?? null} />
                            </div>
                            {typeof sig.ai_thesis?.delivery_pct === "number" && (
                              <div className="text-meta font-mono text-terminal-muted">
                                Del {sig.ai_thesis.delivery_pct.toFixed(1)}% (
                                {sig.ai_thesis.delivery_source === "NSE_BHAVCOPY" ? "NSE" : "Proxy"})
                              </div>
                            )}
                          </Td>
                          <Td className="font-mono">
                            <div className="text-terminal-text font-semibold">
                              {formatInr(ltpNow)}
                              {typeof sig.live_change_pct === "number" && (
                                <span
                                  className={`ml-1 text-meta ${
                                    sig.live_change_pct >= 0
                                      ? "text-profit"
                                      : "text-loss"
                                  }`}
                                >
                                  ({sig.live_change_pct >= 0 ? "+" : ""}
                                  {sig.live_change_pct.toFixed(2)}%)
                                </span>
                              )}
                            </div>
                            <div className="text-meta text-terminal-muted">
                              Entry {formatInr(sig.entry_price)} • ATR ₹{sig.atr_14}
                            </div>
                            {formatSignalTimeIst(sig.created_at) && (
                              <div className="text-meta text-terminal-muted/80">
                                {formatSignalTimeIst(sig.created_at)}
                              </div>
                            )}
                          </Td>
                          <Td className="">
                            <PriceLadderBar
                              stopLoss={sig.stop_loss}
                              entry={sig.entry_price}
                              ltp={ltpNow}
                              target1={sig.target_1}
                              target2={sig.target_2}
                            />
                          </Td>
                          <Td className="">
                            {sig.status === "PENDING" ? (
                              <div className="space-y-1">
                                <label className="sr-only" htmlFor={`qty-${sig.id}`}>
                                  Quantity for {sig.symbol}
                                </label>
                                <input
                                  id={`qty-${sig.id}`}
                                  type="number"
                                  min={1}
                                  step={1}
                                  value={qtyText[sig.id] ?? String(sig.suggested_qty)}
                                  aria-invalid={qtyParsed.error ? true : undefined}
                                  aria-describedby={qtyParsed.error ? `qty-${sig.id}-error` : undefined}
                                  onChange={(e) =>
                                    setQtyText((prev) => ({ ...prev, [sig.id]: e.target.value }))
                                  }
                                  className="w-20 rounded border border-terminal-border bg-terminal-bg px-1.5 py-1 font-mono text-xs text-terminal-text min-h-[40px]"
                                />
                                {qtyParsed.error ? (
                                  <div id={`qty-${sig.id}-error`} role="alert" className="text-data font-semibold text-loss max-w-[180px]">
                                    {qtyParsed.error}
                                  </div>
                                ) : (
                                  <div className="text-meta font-mono text-terminal-secondary max-w-[200px]">
                                    Risk{" "}
                                    <span className="font-semibold text-loss">{formatInr(riskInr, 0)}</span>{" "}
                                    ({riskPctCapital.toFixed(2)}% of capital) · R:R T1{" "}
                                    {rrT1 !== null ? rrT1.toFixed(2) : "—"} / T2{" "}
                                    {rrT2 !== null ? rrT2.toFixed(2) : "—"}
                                  </div>
                                )}
                                <div className="text-meta font-mono text-terminal-muted">
                                  Deploys {formatInr(qtyVal * sig.entry_price, 0)}
                                  {scaledCharges > 0 ? ` · Fees ~${formatInr(scaledCharges, 0)}` : ""}
                                </div>
                              </div>
                            ) : (
                              <span className="font-mono">{sig.suggested_qty}</span>
                            )}
                          </Td>
                          <Td className="text-right whitespace-nowrap">
                            <div className="flex flex-wrap justify-end gap-1.5">
                            <Button variant="outline" className="text-data" aria-label={`Open candlestick chart and 90-day backtest for ${sig.symbol}`} onClick={() =>
                                setChartTarget({
                                  symbol: sig.symbol,
                                  entryPrice: sig.entry_price,
                                  stopLoss: sig.stop_loss,
                                  target1: sig.target_1,
                                  target2: sig.target_2,
                                })
                              }>
                              <LineChart className="w-3 h-3" aria-hidden="true" />
                              <span>Chart</span>
                            </Button>
                            {sig.status === "PENDING" ? (
                              <>
                                <Button
                                  variant={mode === "LIVE" ? "live" : "primary"}
                                  busy={busyId === sig.id}
                                  busyLabel="Placing…"
                                  disabled={busyId !== null || qtyParsed.error !== null || liveBlocked}
                                  onClick={() => setApproveConfirm(sig)}
                                >
                                  <CheckCircle2 className="w-3 h-3" aria-hidden="true" />
                                  <span>Approve ({mode})</span>
                                </Button>
                                <IconButton label={`Reject signal for ${sig.symbol}`} variant="outline" onClick={() => setRejectConfirm(sig)} disabled={busyId !== null}>
                                  <XCircle className="w-3.5 h-3.5" aria-hidden="true" />
                                </IconButton>
                              </>
                            ) : (
                              <span className="text-data font-semibold text-terminal-muted">{sig.status}</span>
                            )}
                            </div>
                            {liveBlocked && sig.status === "PENDING" && (
                              <p className="mt-1 text-meta font-semibold text-loss whitespace-normal max-w-[220px] ml-auto">
                                {killSwitch.active
                                  ? "Kill switch active — live approvals blocked."
                                  : "MFA step-up expired — switch to PAPER and back to LIVE to re-verify."}
                              </p>
                            )}
                          </Td>
                        </Tr>
                        {isExpanded && (
                          <Tr className="bg-terminal-surface/30">
                            <Td colSpan={7} className="text-xs space-y-2.5">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex flex-wrap items-center gap-2">
                                  <span className="font-semibold text-terminal-text">
                                    AI Ensemble Rationale ({sig.ai_thesis?.ai_verdict || sig.conviction})
                                  </span>
                                  {formatSignalTimeIst(sig.created_at) && (
                                    <span className="rounded bg-terminal-surface px-2 py-0.5 text-meta font-mono text-terminal-muted">
                                      Generated {formatSignalTimeIst(sig.created_at)}
                                    </span>
                                  )}
                                  {typeof sig.ai_thesis?.agreement_pct === "number" && (
                                    <span className="rounded bg-violet/15 px-2 py-0.5 text-meta font-mono font-semibold text-violet">
                                      Committee Agreement {sig.ai_thesis.agreement_pct.toFixed(0)}%
                                    </span>
                                  )}
                                  {sig.ai_thesis?.mtf?.alignment_label && (
                                    <span className="rounded bg-info/15 px-2 py-0.5 text-meta font-mono font-semibold text-info">
                                      MTF: {sig.ai_thesis.mtf.alignment_label} (W-RSI {sig.ai_thesis.mtf.weekly_rsi14})
                                    </span>
                                  )}
                                  {sig.ai_thesis?.ml_model_active &&
                                    typeof sig.ai_thesis?.ml_win_prob_pct === "number" && (
                                      <span className="rounded bg-profit/15 px-2 py-0.5 text-meta font-mono font-semibold text-profit">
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
                                  <span className="text-data font-mono text-loss">
                                    Invalidation: {sig.ai_thesis.invalidation_rule}
                                  </span>
                                )}
                              </div>
                              <p className="text-terminal-muted">{sig.rationale}</p>
                              {sig.ai_thesis?.contradictions && sig.ai_thesis.contradictions.length > 0 && (
                                <div className="rounded-md border border-warn/40 bg-warn/10 p-2 space-y-1">
                                  <div className="flex items-center gap-1.5 text-data font-semibold text-warn">
                                    <AlertTriangle className="w-3.5 h-3.5" />
                                    <span>Debate Contradictions &amp; Veto Checks</span>
                                  </div>
                                  <ul className="list-disc pl-4 space-y-0.5 text-data text-warn">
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
                                  <div className="flex flex-wrap items-center justify-between gap-2 text-data">
                                    <div className="flex items-center gap-1.5 font-semibold text-terminal-text">
                                      <Newspaper className="w-3.5 h-3.5 text-info" />
                                      <span>Live News &amp; Social Sentiment Feeds</span>
                                      <span className="rounded bg-terminal-surface px-1.5 py-0.5 text-meta font-mono text-terminal-muted">
                                        {sig.ai_thesis?.social_metrics?.source_status || "LIVE"}
                                      </span>
                                    </div>
                                    <div className="flex flex-wrap items-center gap-2 font-mono text-meta text-terminal-muted">
                                      <span>
                                        News:{" "}
                                        <strong className="text-terminal-text">
                                          {sig.ai_thesis?.social_metrics?.news_score ?? "-"}
                                        </strong>{" "}
                                        ({sig.ai_thesis?.social_metrics?.news_count ?? 0})
                                      </span>
                                      <span className="inline-flex items-center gap-1">
                                        <MessageSquare className="w-3 h-3 text-violet" />
                                        Social:{" "}
                                        <strong className="text-terminal-text">
                                          {sig.ai_thesis?.social_metrics?.social_score ?? "-"}
                                        </strong>{" "}
                                        (R:{sig.ai_thesis?.social_metrics?.reddit_mentions ?? 0} • ST:
                                        {sig.ai_thesis?.social_metrics?.stocktwits_mentions ?? 0})
                                      </span>
                                      <span>
                                        Buzz:{" "}
                                        <strong className="text-info">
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
                                          className="flex items-start justify-between gap-2 rounded border border-terminal-border/60 bg-terminal-surface/40 px-2 py-1 text-meta"
                                        >
                                          <div className="space-y-0.5 min-w-0">
                                            {hl.url && hl.url.startsWith("http") ? (
                                              <a
                                                href={hl.url}
                                                target="_blank"
                                                rel="noopener noreferrer"
                                                className="font-medium text-terminal-text hover:text-info inline-flex items-center gap-1 line-clamp-2"
                                              >
                                                <span>{hl.title}</span>
                                                <ExternalLink className="w-2.5 h-2.5 shrink-0" />
                                              </a>
                                            ) : (
                                              <div className="font-medium text-terminal-text line-clamp-2">
                                                {hl.title}
                                              </div>
                                            )}
                                            <div className="text-meta text-terminal-muted">
                                              {hl.source || "News"}
                                              {hl.published_at ? ` • ${hl.published_at}` : ""}
                                            </div>
                                          </div>
                                          {hl.sentiment && (
                                            <span
                                              className={`shrink-0 rounded px-1 py-0.5 text-meta font-mono font-bold ${
                                                hl.sentiment === "BULLISH"
                                                  ? "bg-profit/15 text-profit"
                                                  : hl.sentiment === "BEARISH"
                                                    ? "bg-loss/15 text-loss"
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
                                          className="flex items-start justify-between gap-2 rounded border border-terminal-border/50 bg-terminal-surface/30 px-2 py-1 text-meta"
                                        >
                                          <div className="space-y-0.5 min-w-0">
                                            <div className="text-meta font-mono text-violet">
                                              {sp.platform || "Social"} • {sp.community || "Trader Stream"}
                                            </div>
                                            <p className="text-terminal-muted line-clamp-2">{sp.text}</p>
                                          </div>
                                          {sp.sentiment && (
                                            <span
                                              className={`shrink-0 rounded px-1 py-0.5 text-meta font-mono font-bold ${
                                                sp.sentiment === "BULLISH"
                                                  ? "bg-profit/15 text-profit"
                                                  : sp.sentiment === "BEARISH"
                                                    ? "bg-loss/15 text-loss"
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
                                      className="rounded bg-profit/10 px-2 py-0.5 text-data text-profit"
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
                                      className="rounded bg-warn/10 px-2 py-0.5 text-data text-warn"
                                    >
                                      ⚠ {rf}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {sig.ai_thesis?.agent_committee && sig.ai_thesis.agent_committee.length > 0 && (
                                <div className="pt-2 border-t border-terminal-border/70">
                                  <div className="text-data font-semibold text-terminal-text mb-2">
                                    7-Agent Equity Delivery Committee Breakdown
                                  </div>
                                  <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 xl:grid-cols-7 gap-2">
                                    {sig.ai_thesis.agent_committee.map((rep) => (
                                      <div
                                        key={rep.agent_key}
                                        className="rounded border border-terminal-border bg-terminal-bg/80 p-2 space-y-1 text-data"
                                      >
                                        <div className="flex items-center justify-between gap-1">
                                          <span className="font-semibold text-terminal-text truncate">{rep.name}</span>
                                          <span className="font-mono text-meta text-profit">
                                            {rep.verdict || rep.bias} {rep.confidence}%
                                          </span>
                                        </div>
                                        <p className="text-meta text-terminal-muted">{rep.summary}</p>
                                        <div className="text-meta font-mono text-terminal-muted/80">
                                          {rep.model_id || "quant"} • {rep.latency_ms}ms
                                        </div>
                                      </div>
                                    ))}
                                  </div>
                                </div>
                              )}
                            </Td>
                          </Tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </Table>
            </div>
          )}
        </section>
          </>
        )}

        {advanceTab === "portfolio" && (
          <>
            <PortfolioRiskSection />
        {/* Open & Closed Delivery Positions */}
        <section className="terminal-card overflow-hidden">
          <div className="flex items-center justify-between border-b border-terminal-border px-4 py-3">
            <div className="flex items-center gap-2">
              <ShieldCheck className="w-4 h-4 text-profit" />
              <h2 className="text-sm font-semibold text-terminal-text">
                Delivery Holdings &amp; Trailing Stop-Loss Monitor
              </h2>
            </div>
            <Button variant="outline" className="font-medium" onClick={handleMonitorPositions} disabled={monitoring}>
              <RefreshCw className={`w-3.5 h-3.5 ${monitoring ? "animate-spin" : ""}`} />
              <span>{monitoring ? "Checking MTM..." : "Refresh MTM & Trail SL"}</span>
            </Button>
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
              <Table caption="Equity delivery holdings with trailing stop-loss ladder, P&L, status and management actions" className="min-w-[980px]">
                
                <TableHead>
                  <Tr>
                    <Th scope="col" className="sticky left-0 z-10 bg-terminal-surface">Symbol</Th>
                    <Th scope="col" className="">Mode / Order</Th>
                    <Th scope="col" className="">Qty</Th>
                    <Th scope="col" className="">Avg / LTP</Th>
                    <Th scope="col" className="">SL – T1 – T2 Ladder</Th>
                    <Th scope="col" className="">Unrealized / Realized</Th>
                    <Th scope="col" className="">Status</Th>
                    <Th scope="col" className="text-right">Manage &amp; AI Re-Check</Th>
                  </Tr>
                </TableHead>
                <tbody className="divide-y divide-terminal-border">
                  {positions.map((pos) => {
                    const isEditing = editingRiskId === pos.id;
                    const recheck = recheckResults[pos.id];
                    return (
                      <React.Fragment key={pos.id}>
                        <Tr className={`hover:bg-terminal-surface/40 ${pos.mode === "LIVE" ? "border-l-4 border-l-live-border bg-live-bg/30" : ""}`}>
                          <Td className="">
                            <div className="font-semibold text-terminal-text">{pos.symbol}</div>
                            <div className="text-data text-terminal-muted">
                              {pos.horizon} • {pos.sector}
                            </div>
                          </Td>
                          <Td className="">
                            <span
                              className={`inline-flex rounded px-1.5 py-0.5 text-meta font-bold ${
                                pos.mode === "LIVE"
                                  ? "bg-loss/15 text-loss"
                                  : "bg-info/15 text-info"
                              }`}
                            >
                              {pos.mode} {pos.product_type}
                            </span>
                            {pos.broker_order_id && (
                              <div className="text-meta font-mono text-terminal-muted mt-0.5">
                                {pos.broker_order_id}
                              </div>
                            )}
                          </Td>
                          <Td className="font-mono">
                            {pos.qty}
                            {pos.qty !== pos.initial_qty && (
                              <span className="text-meta text-terminal-muted"> / {pos.initial_qty}</span>
                            )}
                          </Td>
                          <Td className="font-mono">
                            <div>{formatInr(pos.avg_price)}</div>
                            <div className="text-data text-terminal-muted">LTP {formatInr(pos.current_price)}</div>
                          </Td>
                          <Td className="space-y-1">
                            <PriceLadderBar
                              stopLoss={pos.trailing_sl}
                              entry={pos.avg_price}
                              ltp={pos.current_price}
                              target1={pos.target_1}
                              target2={pos.target_2}
                            />
                            <div className="text-meta font-mono text-warn">
                              Trail SL {formatInr(pos.trailing_sl)} {pos.t1_hit ? "· T1 ✓" : ""}
                            </div>
                            <PositionAdvanceCell position={pos} />
                          </Td>
                          <Td className="font-mono">
                            <SignedPnl value={pos.unrealized_pnl} />
                            {pos.realized_pnl !== 0 && (
                              <div className="text-meta">
                                Realized <SignedPnl value={pos.realized_pnl} />
                              </div>
                            )}
                          </Td>
                          <Td className="">
                            <span className="inline-flex items-center gap-1 text-data font-semibold">
                              <Activity className="w-3 h-3 text-profit" />
                              <span>{pos.status}</span>
                            </span>
                            {pos.exit_reason && (
                              <div className="text-meta text-terminal-muted">{pos.exit_reason}</div>
                            )}
                          </Td>
                          <Td className="text-right whitespace-nowrap space-x-1">
                            {pos.status === "OPEN" && (
                              <>
                                <Button variant="outline" className="text-data" aria-label={`Open chart for ${pos.symbol}`} onClick={() =>
                                    setChartTarget({
                                      symbol: pos.symbol,
                                      entryPrice: pos.avg_price,
                                      stopLoss: pos.trailing_sl,
                                      target1: pos.target_1,
                                      target2: pos.target_2,
                                    })
                                  }>
                                  Chart
                                </Button>
                                <Button variant="outline" className="text-data" aria-expanded={isEditing} aria-label={`${isEditing ? "Close" : "Open"} stop-loss editor for ${pos.symbol}`} onClick={() => {
                                    if (isEditing) {
                                      setEditingRiskId(null);
                                    } else {
                                      setEditingRiskId(pos.id);
                                      setRiskFormText({
                                        stop_loss: String(pos.trailing_sl),
                                        target_1: String(pos.target_1),
                                        target_2: String(pos.target_2),
                                      });
                                    }
                                  }}>
                                  <Pencil className="w-3 h-3" />
                                  <span>Edit SL</span>
                                </Button>
                                <Button
                                  variant="primary"
                                  busy={recheckingId === pos.id}
                                  busyLabel="Checking..."
                                  disabled={recheckingId !== null}
                                  onClick={() => void handleRecheckHolding(pos)}
                                >
                                  <Bot className="w-3 h-3" />
                                  <span>AI Re-Check</span>
                                </Button>
                                <Button
                                  variant={pos.mode === "LIVE" ? "live" : "danger"}
                                  busy={busyId === pos.id}
                                  busyLabel="Exiting…"
                                  disabled={busyId !== null}
                                  onClick={() => setExitConfirm(pos)}
                                >
                                  Exit
                                </Button>
                              </>
                            )}
                          </Td>
                        </Tr>
                        {isEditing && pos.status === "OPEN" && (
                          <Tr className="bg-terminal-surface/40">
                            <Td colSpan={8} className="">
                              {(() => {
                                const { payload, errors, warnings } = validateRiskForm(pos);
                                const oldRiskInr = Math.max(0, pos.avg_price - pos.trailing_sl) * pos.qty;
                                const newRiskInr = payload
                                  ? Math.max(0, pos.avg_price - payload.stop_loss) * pos.qty
                                  : null;
                                const slNum = Number(riskFormText.stop_loss);
                                const slDistPct =
                                  Number.isFinite(slNum) && pos.current_price > 0
                                    ? ((pos.current_price - slNum) / pos.current_price) * 100
                                    : null;
                                return (
                                  <div className="space-y-2 text-xs font-mono">
                                    <div className="flex flex-wrap items-end gap-3">
                                      <span className="font-sans font-semibold text-terminal-text">
                                        Edit {pos.symbol} Risk Levels (LTP {formatInr(pos.current_price)} · Avg{" "}
                                        {formatInr(pos.avg_price)}):
                                      </span>
                                      {(
                                        [
                                          ["stop_loss", "SL ₹"],
                                          ["target_1", "T1 ₹"],
                                          ["target_2", "T2 ₹"],
                                        ] as const
                                      ).map(([key, label]) => (
                                        <label key={key} className="flex items-center gap-1">
                                          <span className="text-terminal-muted">{label}</span>
                                          <input
                                            type="number"
                                            step="0.05"
                                            min={0}
                                            aria-label={`${label} for ${pos.symbol}`}
                                            value={riskFormText[key]}
                                            onChange={(e) =>
                                              setRiskFormText((f) => ({ ...f, [key]: e.target.value }))
                                            }
                                            className="w-24 rounded border border-terminal-border bg-terminal-bg px-2 py-1 text-terminal-text min-h-[40px] tabular-nums"
                                          />
                                        </label>
                                      ))}
                                      <Button
                                        variant="primary"
                                        busy={busyId === pos.id}
                                        busyLabel="Saving…"
                                        disabled={busyId !== null || payload === null}
                                        onClick={() => void handleSaveRisk(pos)}
                                      >
                                        Save Levels
                                      </Button>
                                      <Button
                                        variant="outline"
                                        disabled={busyId !== null}
                                        onClick={() => setEditingRiskId(null)}
                                      >
                                        Cancel
                                      </Button>
                                    </div>
                                    <div className="flex flex-wrap gap-x-4 gap-y-1 text-data text-terminal-secondary">
                                      <span>
                                        Current risk @ SL:{" "}
                                        <strong className="text-loss">{formatInr(oldRiskInr, 0)}</strong>
                                      </span>
                                      <span>
                                        New risk @ SL:{" "}
                                        {newRiskInr !== null ? (
                                          <strong className={newRiskInr > oldRiskInr ? "text-loss" : "text-profit"}>
                                            {formatInr(newRiskInr, 0)} ({formatInr(newRiskInr - oldRiskInr, 0, { signed: true })})
                                          </strong>
                                        ) : (
                                          <span className="text-warn font-semibold">Unavailable until levels are valid</span>
                                        )}
                                      </span>
                                      <span>
                                        SL distance from LTP:{" "}
                                        {slDistPct !== null ? `${slDistPct.toFixed(2)}%` : "—"}
                                      </span>
                                      {payload && payload.stop_loss < pos.trailing_sl && (
                                        <span className="font-semibold text-warn">
                                          This widens the stop — saving asks for confirmation.
                                        </span>
                                      )}
                                    </div>
                                    {errors.map((err) => (
                                      <p key={err} role="alert" className="text-data font-semibold text-loss font-sans">
                                        {err}
                                      </p>
                                    ))}
                                    {warnings.map((w) => (
                                      <p key={w} className="text-data font-semibold text-warn font-sans">
                                        {w}
                                      </p>
                                    ))}
                                  </div>
                                );
                              })()}
                            </Td>
                          </Tr>
                        )}
                        {recheck && pos.status === "OPEN" && (
                          <Tr className="bg-violet/5">
                            <Td colSpan={8} className="text-xs space-y-1.5">
                              <div className="flex flex-wrap items-center justify-between gap-2">
                                <div className="flex items-center gap-2">
                                  <ShieldAlert className="w-4 h-4 text-violet" />
                                  <span
                                    className={`rounded px-2 py-0.5 font-mono text-data font-bold ${
                                      recheck.recommendation === "EXIT_NOW"
                                        ? "bg-loss/20 text-loss"
                                        : recheck.recommendation === "TRAIL_SL_TIGHTER" ||
                                            recheck.recommendation === "BOOK_PARTIAL"
                                          ? "bg-warn/20 text-warn"
                                          : "bg-profit/20 text-profit"
                                    }`}
                                  >
                                    AI Holding Action: {recheck.recommendation}
                                  </span>
                                  <span className="font-mono text-data text-terminal-muted">
                                    P&amp;L {recheck.pnl_pct >= 0 ? "+" : ""}
                                    {recheck.pnl_pct}% • Agreement {recheck.agreement_pct.toFixed(0)}%
                                  </span>
                                </div>
                                <div className="flex items-center gap-2">
                                  {recheck.suggested_trailing_sl > pos.trailing_sl && (
                                    <Button
                                      variant="outline"
                                      busy={busyId === pos.id}
                                      busyLabel="Applying…"
                                      disabled={busyId !== null}
                                      onClick={() =>
                                        setTighterSlConfirm({ pos, newSl: recheck.suggested_trailing_sl })
                                      }
                                    >
                                      Apply Tighter SL {formatInr(recheck.suggested_trailing_sl)}
                                    </Button>
                                  )}
                                  {recheck.recommendation === "EXIT_NOW" && (
                                    <Button
                                      variant={pos.mode === "LIVE" ? "live" : "danger"}
                                      busy={busyId === pos.id}
                                      busyLabel="Exiting…"
                                      disabled={busyId !== null}
                                      onClick={() => setExitConfirm(pos)}
                                    >
                                      Exit Now
                                    </Button>
                                  )}
                                </div>
                              </div>
                              <p className="text-terminal-text">{recheck.headline}</p>
                            </Td>
                          </Tr>
                        )}
                      </React.Fragment>
                    );
                  })}
                </tbody>
              </Table>
            </div>
          )}
        </section>
            <AdvanceSettingsForm
              settings={settings}
              settingsLoaded={settingsLoaded}
              saving={savingSettings}
              onSave={handleSaveSettings}
            />
          </>
        )}

        {advanceTab === "journal" && <JournalSection />}

        {advanceTab === "proof" && (
          <>
            <PaperProofSection />
            <WalkForwardPanel horizon={horizon} capitalInr={capitalInr} />
          </>
        )}

        {/* LIVE mode switch: confirm + fresh MFA step-up (C5) */}
        <ConfirmAction
          open={liveModeConfirm}
          tone="live"
          title="Enable LIVE CNC mode?"
          confirmLabel="Enable LIVE mode"
          cancelLabel="Stay in Paper mode"
          busy={liveMfaBusy}
          requireCheckboxLabel="I understand approvals in LIVE mode place real-money CNC delivery orders with my broker."
          onCancel={() => {
            setLiveModeConfirm(false);
            setLiveTotp("");
            setLiveMfaError(null);
          }}
          onConfirm={() => void confirmLiveMode()}
          body={
            <div className="space-y-3">
              <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                LIVE — after this switch, “Approve (LIVE)” buys real shares for delivery. A
                persistent red banner stays on this page while LIVE is on.
              </div>
              <p>
                Capital base for sizing: {formatInr(capitalInr, 0)} · Sector cap{" "}
                {settings.max_sector_pct}% · Deployed cap {settings.max_deployed_pct}%.
                {killSwitch.active && " The kill switch is currently ACTIVE — live approvals will be blocked until it deactivated."}
              </p>
              {mfaActive ? (
                <p className="font-semibold text-profit">MFA step-up is already active — no code needed.</p>
              ) : (
                <div className="space-y-1.5">
                  <label htmlFor="equity-live-totp" className="block font-medium text-terminal-text">
                    6-digit TOTP (fresh MFA step-up)
                  </label>
                  <input
                    id="equity-live-totp"
                    type="text"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    pattern="[0-9]*"
                    maxLength={6}
                    value={liveTotp}
                    disabled={liveMfaBusy}
                    onChange={(e) => setLiveTotp(e.target.value.replace(/[^\d]/g, "").slice(0, 6))}
                    placeholder="123456"
                    className="terminal-input w-full font-mono min-h-[44px]"
                  />
                </div>
              )}
              {liveMfaError && (
                <p role="alert" className="font-semibold text-loss">{liveMfaError}</p>
              )}
            </div>
          }
        />

        {/* Approve summary confirm (C5) */}
        <ConfirmAction
          open={approveConfirm !== null}
          tone={mode === "LIVE" ? "live" : "default"}
          title={mode === "LIVE" ? "Place LIVE CNC buy?" : "Place paper CNC buy?"}
          confirmLabel={mode === "LIVE" ? "Place LIVE CNC buy" : "Place paper buy"}
          cancelLabel="Cancel — place no order"
          busy={approveConfirm !== null && busyId === approveConfirm.id}
          requireCheckboxLabel={
            mode === "LIVE"
              ? "I understand this places a real-money CNC delivery buy for the quantity and levels above."
              : undefined
          }
          onCancel={() => setApproveConfirm(null)}
          onConfirm={() => {
            if (approveConfirm) void handleApprove(approveConfirm, false);
          }}
          body={
            approveConfirm ? (
              (() => {
                const { qty } = parseQty(approveConfirm);
                const q = qty ?? approveConfirm.suggested_qty;
                const price = approveConfirm.live_ltp ?? approveConfirm.entry_price;
                const perShareRisk = Math.max(0, approveConfirm.entry_price - approveConfirm.stop_loss);
                const maxLoss = perShareRisk * q;
                const charges =
                  approveConfirm.suggested_qty > 0
                    ? ((approveConfirm.est_charges_buy?.total_charges ?? 0) * q) / approveConfirm.suggested_qty
                    : 0;
                const exposure = computeCapExposure(approveConfirm, q, price);
                return (
                  <div className="space-y-3">
                    {mode === "LIVE" && (
                      <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                        LIVE — real-money delivery buy. Sector-cap override is not available in
                        LIVE mode; if a cap blocks this order you must reduce quantity.
                      </div>
                    )}
                    <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                      <dt className="text-terminal-muted">Symbol</dt>
                      <dd className="font-semibold text-terminal-text text-right">{approveConfirm.symbol} ({approveConfirm.sector})</dd>
                      <dt className="text-terminal-muted">Quantity × price</dt>
                      <dd className="font-semibold text-terminal-text text-right">
                        {q} × {formatInr(price)} = {formatInr(q * price, 0)}
                      </dd>
                      <dt className="text-terminal-muted">Entry / LTP</dt>
                      <dd className="text-right">
                        {formatInr(approveConfirm.entry_price)} / {approveConfirm.live_ltp ? formatInr(approveConfirm.live_ltp) : "Unavailable"}
                      </dd>
                      <dt className="text-terminal-muted">Stop-loss</dt>
                      <dd className="text-right text-loss">{formatInr(approveConfirm.stop_loss)}</dd>
                      <dt className="text-terminal-muted">Targets T1 / T2</dt>
                      <dd className="text-right text-profit">
                        {formatInr(approveConfirm.target_1)} / {formatInr(approveConfirm.target_2)}
                      </dd>
                      <dt className="text-terminal-muted">Max loss @ SL</dt>
                      <dd className="font-semibold text-loss text-right">
                        {formatInr(maxLoss, 0)} ({capitalInr > 0 ? ((maxLoss / capitalInr) * 100).toFixed(2) : "—"}% of capital)
                      </dd>
                      <dt className="text-terminal-muted">R:R T1 / T2</dt>
                      <dd className="text-right">
                        {perShareRisk > 0 ? ((approveConfirm.target_1 - approveConfirm.entry_price) / perShareRisk).toFixed(2) : "—"} /{" "}
                        {perShareRisk > 0 ? ((approveConfirm.target_2 - approveConfirm.entry_price) / perShareRisk).toFixed(2) : "—"}
                      </dd>
                      <dt className="text-terminal-muted">Est. charges</dt>
                      <dd className="text-right">{charges > 0 ? formatInr(charges, 0) : "Unavailable"}</dd>
                      <dt className="text-terminal-muted">Sector after trade</dt>
                      <dd className="text-right">
                        {exposure.projectedSectorPct}% (cap {exposure.capPct}%)
                      </dd>
                      <dt className="text-terminal-muted">Deployed after trade</dt>
                      <dd className="text-right">
                        {exposure.projectedDeployedPct}% (cap {exposure.deployedCapPct}%)
                      </dd>
                      <dt className="text-terminal-muted">Mode</dt>
                      <dd className={`text-right font-bold ${mode === "LIVE" ? "text-live" : "text-paper"}`}>{mode}</dd>
                    </dl>
                    <p>Max loss is (entry − SL) × qty at the stop price; gaps can exceed it. Charges are estimated from the signal&apos;s fee model.</p>
                  </div>
                );
              })()
            ) : null
          }
        />

        {/* Sector/deployed cap override (C6) */}
        <ConfirmAction
          open={capOverride !== null}
          tone="danger"
          title="Risk cap exceeded — override?"
          confirmLabel={mode === "LIVE" ? "Close — reduce quantity" : "Override cap & buy (paper)"}
          cancelLabel="Cancel — place no order"
          busy={capOverride !== null && busyId === capOverride.sig.id}
          requireCheckboxLabel={
            mode === "LIVE"
              ? undefined
              : "I understand this overrides the concentration cap for paper trade and increases sector beyond configured limit."
          }
          onCancel={() => setCapOverride(null)}
          onConfirm={() => {
            if (!capOverride) return;
            if (mode === "LIVE") {
              setCapOverride(null);
              setNotice({
                message: "LIVE orders cannot override risk caps. Reduce the quantity (or raise Max Sector % in settings and save) and approve again. No order was placed.",
                tone: "warning",
              });
              return;
            }
            void handleApprove(capOverride.sig, true);
          }}
          body={
            capOverride ? (
              <div className="space-y-3">
                <p>
                  The risk engine blocked this buy. Nothing was placed. Review the concentration
                  impact before deciding:
                </p>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol / Sector</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {capOverride.sig.symbol} · {capOverride.sig.sector}
                  </dd>
                  <dt className="text-terminal-muted">Current sector exposure</dt>
                  <dd className="text-right">{capOverride.exposure.currentSectorPct}%</dd>
                  <dt className="text-terminal-muted">Sector cap</dt>
                  <dd className="text-right">{capOverride.exposure.capPct}%</dd>
                  <dt className="text-terminal-muted">Post-trade sector exposure</dt>
                  <dd className="font-semibold text-loss text-right">{capOverride.exposure.projectedSectorPct}%</dd>
                  <dt className="text-terminal-muted">Current deployed</dt>
                  <dd className="text-right">{capOverride.exposure.currentDeployedPct}%</dd>
                  <dt className="text-terminal-muted">Post-trade deployed</dt>
                  <dd className="text-right">
                    {capOverride.exposure.projectedDeployedPct}% (cap {capOverride.exposure.deployedCapPct}%)
                  </dd>
                  <dt className="text-terminal-muted">Mode</dt>
                  <dd className="text-right font-bold">{mode}</dd>
                </dl>
                {mode === "LIVE" ? (
                  <p className="font-semibold text-loss">
                    Cap overrides are disabled for LIVE orders by the backend. Reduce quantity or
                    raise the cap in settings (with Save) — this dialog cannot bypass it.
                  </p>
                ) : (
                  <p>Overriding applies only to this paper trade and is audit-logged by the backend.</p>
                )}
              </div>
            ) : null
          }
        />

        {/* Reject confirm */}
        <ConfirmAction
          open={rejectConfirm !== null}
          tone="danger"
          title="Reject this signal?"
          confirmLabel="Reject signal"
          cancelLabel="Keep signal"
          busy={rejectConfirm !== null && busyId === rejectConfirm.id}
          onCancel={() => setRejectConfirm(null)}
          onConfirm={() => {
            if (rejectConfirm) void handleReject(rejectConfirm.id);
          }}
          body={
            rejectConfirm ? (
              <div className="space-y-2">
                <p>Rejecting removes this setup from the actionable list. No order is placed.</p>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">{rejectConfirm.symbol}</dd>
                  <dt className="text-terminal-muted">AI score</dt>
                  <dd className="text-right">{rejectConfirm.ai_score.toFixed(1)} · {rejectConfirm.ai_thesis?.ai_verdict || rejectConfirm.conviction}</dd>
                  <dt className="text-terminal-muted">Entry / SL</dt>
                  <dd className="text-right">{formatInr(rejectConfirm.entry_price)} / {formatInr(rejectConfirm.stop_loss)}</dd>
                </dl>
              </div>
            ) : null
          }
        />

        {/* Exit confirm (H17) */}
        <ConfirmAction
          open={exitConfirm !== null}
          tone={exitConfirm?.mode === "LIVE" ? "live" : "danger"}
          title={exitConfirm?.mode === "LIVE" ? "Exit LIVE CNC holding?" : "Exit paper holding?"}
          confirmLabel={exitConfirm?.mode === "LIVE" ? "Place LIVE sell order" : "Exit paper holding"}
          cancelLabel="Keep holding"
          busy={exitConfirm !== null && busyId === exitConfirm.id}
          requireCheckboxLabel={
            exitConfirm?.mode === "LIVE"
              ? "I understand this places a live CNC sell order for the full quantity above."
              : undefined
          }
          onCancel={() => setExitConfirm(null)}
          onConfirm={() => {
            if (exitConfirm) void handleExit(exitConfirm);
          }}
          body={
            exitConfirm ? (
              <div className="space-y-3">
                {exitConfirm.mode === "LIVE" && (
                  <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                    LIVE — this sells real shares held in your demat account.
                  </div>
                )}
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">{exitConfirm.symbol}</dd>
                  <dt className="text-terminal-muted">Quantity</dt>
                  <dd className="font-semibold text-terminal-text text-right">{exitConfirm.qty}</dd>
                  <dt className="text-terminal-muted">Avg price</dt>
                  <dd className="text-right">{formatInr(exitConfirm.avg_price)}</dd>
                  <dt className="text-terminal-muted">LTP</dt>
                  <dd className="text-right">{formatInr(exitConfirm.current_price)}</dd>
                  <dt className="text-terminal-muted">Unrealized P&amp;L</dt>
                  <dd className="text-right"><SignedPnl value={exitConfirm.unrealized_pnl} /></dd>
                  <dt className="text-terminal-muted">Trailing SL</dt>
                  <dd className="text-right">{formatInr(exitConfirm.trailing_sl)}</dd>
                  <dt className="text-terminal-muted">Mode</dt>
                  <dd className="text-right font-bold">{exitConfirm.mode} {exitConfirm.product_type}</dd>
                </dl>
                <p>The exit executes at the market price when accepted; final P&amp;L can differ from the estimate.</p>
              </div>
            ) : null
          }
        />

        {/* Adverse SL widening confirm (H14) */}
        <ConfirmAction
          open={riskConfirm !== null}
          tone="danger"
          title="Widen stop-loss and increase risk?"
          confirmLabel="Save wider stop-loss"
          cancelLabel="Keep current levels"
          busy={riskConfirm !== null && busyId === riskConfirm.pos.id}
          requireCheckboxLabel="I understand this increases the maximum loss on holding."
          onCancel={() => setRiskConfirm(null)}
          onConfirm={() => {
            if (riskConfirm) void saveRiskPayload(riskConfirm.pos, riskConfirm.payload);
          }}
          body={
            riskConfirm ? (
              <div className="space-y-3">
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">{riskConfirm.pos.symbol}</dd>
                  <dt className="text-terminal-muted">Stop-loss</dt>
                  <dd className="text-right">{formatInr(riskConfirm.pos.trailing_sl)} → {formatInr(riskConfirm.payload.stop_loss)}</dd>
                  <dt className="text-terminal-muted">Targets T1 / T2</dt>
                  <dd className="text-right">{formatInr(riskConfirm.payload.target_1)} / {formatInr(riskConfirm.payload.target_2)}</dd>
                  <dt className="text-terminal-muted">Risk @ SL</dt>
                  <dd className="text-right">
                    {formatInr(riskConfirm.oldRiskInr, 0)} →{" "}
                    <span className="font-semibold text-loss">{formatInr(riskConfirm.newRiskInr, 0)}</span>{" "}
                    ({formatInr(riskConfirm.newRiskInr - riskConfirm.oldRiskInr, 0, { signed: true })})
                  </dd>
                  <dt className="text-terminal-muted">LTP</dt>
                  <dd className="text-right">{formatInr(riskConfirm.pos.current_price)}</dd>
                </dl>
                <p>Widening the stop gives the trade more room but increases the loss if the stop is hit.</p>
              </div>
            ) : null
          }
        />

        {/* Tighter SL confirm (H17) */}
        <ConfirmAction
          open={tighterSlConfirm !== null}
          tone="default"
          title="Apply tighter trailing stop-loss?"
          confirmLabel="Apply tighter SL"
          cancelLabel="Keep current SL"
          busy={tighterSlConfirm !== null && busyId === tighterSlConfirm.pos.id}
          onCancel={() => setTighterSlConfirm(null)}
          onConfirm={() => {
            if (tighterSlConfirm) {
              void saveRiskPayload(tighterSlConfirm.pos, {
                stop_loss: tighterSlConfirm.newSl,
                target_1: tighterSlConfirm.pos.target_1,
                target_2: tighterSlConfirm.pos.target_2,
              });
            }
          }}
          body={
            tighterSlConfirm ? (
              <div className="space-y-3">
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">{tighterSlConfirm.pos.symbol}</dd>
                  <dt className="text-terminal-muted">Trailing SL</dt>
                  <dd className="text-right">{formatInr(tighterSlConfirm.pos.trailing_sl)} → {formatInr(tighterSlConfirm.newSl)}</dd>
                  <dt className="text-terminal-muted">LTP</dt>
                  <dd className="text-right">{formatInr(tighterSlConfirm.pos.current_price)}</dd>
                  <dt className="text-terminal-muted">Risk @ SL</dt>
                  <dd className="text-right">
                    {formatInr(Math.max(0, tighterSlConfirm.pos.avg_price - tighterSlConfirm.pos.trailing_sl) * tighterSlConfirm.pos.qty, 0)} →{" "}
                    {formatInr(Math.max(0, tighterSlConfirm.pos.avg_price - tighterSlConfirm.newSl) * tighterSlConfirm.pos.qty, 0)}
                  </dd>
                </dl>
                <p>A tighter stop protects profit but exits sooner on normal pullbacks.</p>
              </div>
            ) : null
          }
        />

        {/* Auto-Pilot enable confirm (L4) */}
        <ConfirmAction
          open={autoPilotConfirm}
          tone="default"
          title="Enable Paper Auto-Pilot?"
          confirmLabel="Enable Auto-Pilot"
          cancelLabel="Keep Auto-Pilot off"
          busy={savingSettings}
          requireCheckboxLabel="I understand Auto-Pilot will place simulated paper buys automatically under these rules."
          onCancel={() => setAutoPilotConfirm(false)}
          onConfirm={() => {
            setAutoPilotConfirm(false);
            setSettingsDraft((d) => (d ? { ...d, autoPilot: true } : d));
            void handleSaveSettings({ auto_trade_paper: true });
          }}
          body={
            <div className="space-y-2">
              <p>Paper Auto-Pilot rules (paper mode only — LIVE always stays manual):</p>
              <ul className="list-disc pl-5 space-y-1">
                <li>Automatically executes up to 2 STRONG_BUY setups per scan.</li>
                <li>Requires at least 80% committee agreement and zero vetoes.</li>
                <li>Uses the same ATR stop-loss, 50% T1 booking and trailing-SL protection as manual paper buys.</li>
                <li>Every auto-execution is reported in the scan result and appears in holdings below.</li>
              </ul>
              <p>Enabling saves this setting immediately. You can switch it off any time and press Save settings.</p>
            </div>
          }
        />
      </div>
    </AppShell>
  );
}
