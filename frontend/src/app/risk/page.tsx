"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { AlertOctagon, ShieldCheck } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import {
  TierFeasibilityPanel,
  type FeasibilityResponse,
} from "@/components/risk/TierFeasibilityPanel";
import {
  Button,
  NoticeBanner,
  PageHeader,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
  type NoticeTone,
} from "@/components/common/TerminalUI";
import { ApiError, apiRequest, getStoredAccessToken, setStoredTokens } from "@/lib/api";
import { isOutcomeUnknownError } from "@/lib/outcomes";
import { isValidTotpCode } from "@/lib/totp";
import { RiskLimitsSchema, RiskStatusSchema, apiRequestParsed } from "@/lib/schemas";
import { formatCroreInr, formatInr, formatIstDateTime, formatIstTime } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import type { FiiDiiSnapshotItem,
  IntelSyncHealthResponse, MarketEventsResponse, RiskCockpitResponse, ScalingLadderItem } from "@/types/v2";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";

interface RiskStatus {
  capital_inr: string;
  kill_switch_active: boolean;
  open_positions: number;
  max_simultaneous_positions: number;
  daily_loss_limit_inr: string;
  weekly_loss_limit_inr: string;
  consecutive_losses: number;
  daily_lockout_triggered: boolean;
  weekly_lockout_triggered: boolean;
  allow_naked_short: boolean;
  allow_averaging_losers: boolean;
  live_safety_review_required?: boolean;
  live_safety_incident_reason?: string | null;
  live_safety_incident_at?: string | null;
  live_safety_reviewed_at?: string | null;
  drawdown_ladder?: {
    daily_pnl_pct?: string;
    weekly_pnl_pct?: string;
    size_multiplier?: string;
    peak_drawdown_pct?: string;
    reasons?: string[];
  };
}

interface RiskLimits {
  capital_inr: string;
  profile_tier?: string;
  pending_risk_limits?: Record<string, unknown> | null;
  pending_limits_effective_date?: string | null;
  loosening_deferred?: boolean;
  tier_change?: { from: string; to: string } | null;
  risk_per_trade_pct: string;
  scalping_risk_pct?: string;
  intraday_risk_pct?: string;
  swing_risk_pct?: string;
  max_risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
  weekly_loss_limit_pct: string;
  max_simultaneous_positions: number;
  consecutive_loss_pause_count: number;
  max_open_exposure_pct: string;
  max_bid_ask_spread_pct: string;
  allow_naked_short: boolean;
  allow_averaging_losers: boolean;
  kill_switch_active: boolean;
}

interface RiskEventRow {
  id: string;
  event_type: string;
  severity: string;
  message: string;
  occurred_at: string;
}

type DraftLimits = {
  capital_inr: string;
  risk_per_trade_pct: string;
  scalping_risk_pct: string;
  intraday_risk_pct: string;
  swing_risk_pct: string;
  max_risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
  weekly_loss_limit_pct: string;
  max_simultaneous_positions: string;
  consecutive_loss_pause_count: string;
  max_open_exposure_pct: string;
  max_bid_ask_spread_pct: string;
};

const DRAFT_FIELDS: Array<{
  key: keyof DraftLimits;
  label: string;
  minExclusive?: number;
  min?: number;
  max: number;
  step: string;
  integer?: boolean;
  hint: string;
}> = [
  { key: "capital_inr", label: "Capital (INR)", minExclusive: 0, max: 100000000, step: "1000", hint: "Must be greater than ₹0" },
  { key: "risk_per_trade_pct", label: "Risk / Trade (%)", minExclusive: 0, max: 5, step: "0.05", hint: "0–5%" },
  { key: "max_risk_per_trade_pct", label: "Max Risk / Trade (%)", minExclusive: 0, max: 5, step: "0.05", hint: "0–5%" },
  { key: "scalping_risk_pct", label: "Scalping Risk (%)", minExclusive: 0, max: 5, step: "0.05", hint: "0–5%" },
  { key: "intraday_risk_pct", label: "Intraday Risk (%)", minExclusive: 0, max: 5, step: "0.05", hint: "0–5%" },
  { key: "swing_risk_pct", label: "Swing Risk (%)", minExclusive: 0, max: 5, step: "0.05", hint: "0–5%" },
  { key: "daily_loss_limit_pct", label: "Daily Loss Cap (%)", minExclusive: 0, max: 10, step: "0.1", hint: "0–10%" },
  { key: "weekly_loss_limit_pct", label: "Weekly Loss Cap (%)", minExclusive: 0, max: 20, step: "0.1", hint: "0–20%" },
  { key: "max_simultaneous_positions", label: "Max Open Positions", min: 1, max: 10, step: "1", integer: true, hint: "1–10" },
  { key: "consecutive_loss_pause_count", label: "Consecutive-Loss Pause", min: 1, max: 5, step: "1", integer: true, hint: "1–5 losses" },
  { key: "max_open_exposure_pct", label: "Max Open Exposure (%)", minExclusive: 0, max: 100, step: "1", hint: "0–100%" },
  { key: "max_bid_ask_spread_pct", label: "Max Bid-Ask Spread (%)", minExclusive: 0, max: 10, step: "0.05", hint: "0–10%" },
];

// Tier presets mirror the server-side presets in app/risk/profit_gates.py.
// Selecting a tier loads these values into the draft; the server re-applies
// its own preset on save, so these are a preview, not the source of truth.
const TIER_PRESETS: Record<string, Partial<DraftLimits>> = {
  STANDARD: {
    risk_per_trade_pct: "0.50",
    max_risk_per_trade_pct: "1.00",
    scalping_risk_pct: "0.50",
    intraday_risk_pct: "0.50",
    swing_risk_pct: "0.50",
    daily_loss_limit_pct: "2.00",
    weekly_loss_limit_pct: "4.00",
    max_simultaneous_positions: "2",
  },
  SMALL_ACCOUNT: {
    risk_per_trade_pct: "2.00",
    max_risk_per_trade_pct: "2.00",
    scalping_risk_pct: "2.00",
    intraday_risk_pct: "2.00",
    swing_risk_pct: "2.00",
    daily_loss_limit_pct: "4.00",
    weekly_loss_limit_pct: "8.00",
    max_simultaneous_positions: "2",
  },
};

function limitsToDraft(l: RiskLimits): DraftLimits {
  return {
    capital_inr: l.capital_inr,
    risk_per_trade_pct: l.risk_per_trade_pct,
    scalping_risk_pct: l.scalping_risk_pct ?? l.risk_per_trade_pct,
    intraday_risk_pct: l.intraday_risk_pct ?? l.risk_per_trade_pct,
    swing_risk_pct: l.swing_risk_pct ?? l.risk_per_trade_pct,
    max_risk_per_trade_pct: l.max_risk_per_trade_pct,
    daily_loss_limit_pct: l.daily_loss_limit_pct,
    weekly_loss_limit_pct: l.weekly_loss_limit_pct,
    max_simultaneous_positions: String(l.max_simultaneous_positions),
    consecutive_loss_pause_count: String(l.consecutive_loss_pause_count),
    max_open_exposure_pct: l.max_open_exposure_pct,
    max_bid_ask_spread_pct: l.max_bid_ask_spread_pct,
  };
}

function validateDraft(draft: DraftLimits): Partial<Record<keyof DraftLimits, string>> {
  const errors: Partial<Record<keyof DraftLimits, string>> = {};
  for (const f of DRAFT_FIELDS) {
    const raw = draft[f.key].trim();
    if (raw === "") {
      errors[f.key] = `${f.label} is required (${f.hint}).`;
      continue;
    }
    const n = Number(raw);
    if (!Number.isFinite(n)) {
      errors[f.key] = `${f.label} must be a number (${f.hint}).`;
      continue;
    }
    if (f.integer && !Number.isInteger(n)) {
      errors[f.key] = `${f.label} must be a whole number (${f.hint}).`;
      continue;
    }
    if (f.minExclusive !== undefined && n <= f.minExclusive) {
      errors[f.key] = `${f.label} must be greater than ${f.minExclusive} (${f.hint}).`;
      continue;
    }
    if (f.min !== undefined && n < f.min) {
      errors[f.key] = `${f.label} must be at least ${f.min} (${f.hint}).`;
      continue;
    }
    if (n > f.max) {
      errors[f.key] = `${f.label} must be at most ${f.max} (${f.hint}).`;
    }
  }
  // Cross-field: per-trade risk cannot exceed the max per-trade cap.
  const rpt = Number(draft.risk_per_trade_pct);
  const maxRpt = Number(draft.max_risk_per_trade_pct);
  if (Number.isFinite(rpt) && Number.isFinite(maxRpt) && rpt > maxRpt && !errors.risk_per_trade_pct) {
    errors.risk_per_trade_pct = "Risk / Trade cannot exceed Max Trade.";
  }
  // Style risks are capped to the max server-side on save — flag them
  // here instead of letting the saved value silently differ (L9).
  for (const key of ["scalping_risk_pct", "intraday_risk_pct", "swing_risk_pct"] as const) {
    const v = Number(draft[key]);
    if (Number.isFinite(v) && Number.isFinite(maxRpt) && v > maxRpt && !errors[key]) {
      errors[key] = "Style risk cannot exceed Max Risk / Trade (the server would cap it on save).";
    }
  }
  const daily = Number(draft.daily_loss_limit_pct);
  const weekly = Number(draft.weekly_loss_limit_pct);
  if (Number.isFinite(daily) && Number.isFinite(weekly) && weekly < daily && !errors.weekly_loss_limit_pct) {
    errors.weekly_loss_limit_pct = "Weekly loss cap should be at least the daily cap.";
  }
  return errors;
}

const RAISE_FIELDS: Array<keyof DraftLimits> = [
  "capital_inr",
  "risk_per_trade_pct",
  "max_risk_per_trade_pct",
  "scalping_risk_pct",
  "intraday_risk_pct",
  "swing_risk_pct",
  "daily_loss_limit_pct",
  "weekly_loss_limit_pct",
  "max_simultaneous_positions",
  "consecutive_loss_pause_count",
  "max_open_exposure_pct",
  "max_bid_ask_spread_pct",
];

/**
 * Mirror of the backend raise test (PUT /risk/limits requires fresh MFA
 * on any raise). On a tier switch the server applies its own preset, so
 * the preset values are what get judged — compare those, not the draft.
 */
function draftIsRaise(draft: DraftLimits, limits: RiskLimits, tierChanged: boolean, draftTier: string): boolean {
  const effective: DraftLimits = tierChanged
    ? { ...draft, ...TIER_PRESETS[draftTier] }
    : draft;
  const saved = limitsToDraft(limits);
  return RAISE_FIELDS.some((key) => {
    const next = Number(effective[key]);
    const prev = Number(saved[key]);
    return Number.isFinite(next) && Number.isFinite(prev) && next > prev;
  });
}

function num(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Limit-consumption bar: amber at 60%, rose at 85% (M13). */
function ConsumptionBar({
  label,
  usedLabel,
  pct,
  unavailableNote,
}: {
  label: string;
  usedLabel: string;
  pct: number | null;
  unavailableNote?: string;
}) {
  if (pct === null) {
    return (
      <div className="space-y-1">
        <div className="flex items-center justify-between gap-2 text-data">
          <span className="font-medium text-terminal-text">{label}</span>
          <span className="font-mono text-warn">Unavailable</span>
        </div>
        <p className="text-data text-terminal-muted">{unavailableNote ?? "The API does not report this value."}</p>
      </div>
    );
  }
  const clamped = Math.max(0, Math.min(100, pct));
  const tone = pct >= 85 ? "bg-loss" : pct >= 60 ? "bg-warn" : "bg-profit";
  const textTone = pct >= 85 ? "text-loss" : pct >= 60 ? "text-warn" : "text-terminal-text";
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-2 text-data">
        <span className="font-medium text-terminal-text">{label}</span>
        <span className={`font-mono tabular-nums font-semibold ${textTone}`}>
          {usedLabel} · {pct.toFixed(1)}%
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(clamped)}
        aria-valuetext={`${pct.toFixed(1)}% of limit used`}
        className="relative h-2.5 rounded-full bg-terminal-border/60 overflow-visible"
      >
        <div className={`h-full rounded-full ${tone}`} style={{ width: `${clamped}%` }} />
        <span aria-hidden="true" className="absolute -top-0.5 h-3.5 w-px bg-terminal-muted/70" style={{ left: "60%" }} />
        <span aria-hidden="true" className="absolute -top-0.5 h-3.5 w-px bg-terminal-muted/70" style={{ left: "85%" }} />
      </div>
      <div className="flex justify-between text-meta font-mono text-terminal-muted">
        <span>0%</span>
        <span>60% caution</span>
        <span>85% critical</span>
        <span>100%</span>
      </div>
    </div>
  );
}

function humanStressLabel(sc: { scenario: string; spot_shock_pct: number; vol_shock_pts: number }): string {
  const spot = `${sc.spot_shock_pct > 0 ? "+" : ""}${sc.spot_shock_pct}%`;
  const vol = `${sc.vol_shock_pts > 0 ? "+" : ""}${sc.vol_shock_pts} pts`;
  return `Spot ${spot} · Vol ${vol}`;
}

export default function RiskPage() {
  const [status, setStatus] = useState<RiskStatus | null>(null);
  const [limits, setLimits] = useState<RiskLimits | null>(null);
  const [draft, setDraft] = useState<DraftLimits | null>(null);
  const [draftTier, setDraftTier] = useState<string>("STANDARD");
  const [draftTouched, setDraftTouched] = useState(false);
  const [events, setEvents] = useState<RiskEventRow[]>([]);
  const [ksReason, setKsReason] = useState("Manual trader safety halt");
  const [confirmEdit, setConfirmEdit] = useState(false);
  const [limitsBusy, setLimitsBusy] = useState(false);
  const [limitsTotp, setLimitsTotp] = useState("");
  const [limitsMfaError, setLimitsMfaError] = useState<string | null>(null);
  const [fiiList, setFiiList] = useState<FiiDiiSnapshotItem[]>([]);
  const [intelHealth, setIntelHealth] = useState<IntelSyncHealthResponse | null>(null);
  const [marketEvents, setMarketEvents] = useState<MarketEventsResponse | null>(null);
  const [fiiCash, setFiiCash] = useState("0.00");
  const [diiCash, setDiiCash] = useState("0.00");
  const [fiiFut, setFiiFut] = useState("0.00");
  const [fiiError, setFiiError] = useState<string | null>(null);
  const [fiiSyncing, setFiiSyncing] = useState(false);
  const [fiiSaving, setFiiSaving] = useState(false);
  const [eventTitle, setEventTitle] = useState("");
  const [eventCategory, setEventCategory] = useState("MACRO");
  const [eventImpact, setEventImpact] = useState<"HIGH" | "MEDIUM" | "LOW">("HIGH");
  const [eventBlockTrades, setEventBlockTrades] = useState(true);
  const [eventDate, setEventDate] = useState(() =>
    new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date())
  );
  const [eventStartTime, setEventStartTime] = useState("");
  const [fiiTradeDate, setFiiTradeDate] = useState(() =>
    new Intl.DateTimeFormat("en-CA", { timeZone: "Asia/Kolkata" }).format(new Date())
  );
  const [eventError, setEventError] = useState<string | null>(null);
  const [eventBusy, setEventBusy] = useState(false);
  const [deleteConfirm, setDeleteConfirm] = useState<{
    id: string;
    title: string;
    category: string;
    impact: string;
    blocksTrades: boolean;
  } | null>(null);
  const [deletingEventId, setDeletingEventId] = useState<string | null>(null);
  const [feasibility, setFeasibility] = useState<FeasibilityResponse | null>(null);
  const [feasibilityError, setFeasibilityError] = useState<string | null>(null);
  const [ladderSummary, setLadderSummary] = useState<ScalingLadderItem[]>([]);
  const [cockpit, setCockpit] = useState<RiskCockpitResponse | null>(null);
  const [cockpitError, setCockpitError] = useState<string | null>(null);
  const [reviewNotes, setReviewNotes] = useState("Root cause audited; reconciliation and risk controls verified");
  const [confirmReview, setConfirmReview] = useState(false);
  const [safetyBusy, setSafetyBusy] = useState(false);
  const [safetyTotp, setSafetyTotp] = useState("");
  const [safetyMfaError, setSafetyMfaError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [subPanelWarning, setSubPanelWarning] = useState<string | null>(null);
  const [lastUpdatedMs, setLastUpdatedMs] = useState<number | null>(null);
  const [statusUpdatedMs, setStatusUpdatedMs] = useState<number | null>(null);
  const [limitsUpdatedMs, setLimitsUpdatedMs] = useState<number | null>(null);
  const [ksConfirm, setKsConfirm] = useState<"activate" | "deactivate" | null>(null);
  const [ksBusy, setKsBusy] = useState(false);
  const [ksTotp, setKsTotp] = useState("");
  const [ksError, setKsError] = useState<string | null>(null);
  const draftDirtyRef = useRef(false);
  const fiiDirtyRef = useRef(false);

  const showNotice = useCallback((text: string, tone: NoticeTone = "info") => {
    setNotice(text);
    setNoticeTone(tone);
  }, []);

  const refreshAll = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setLoadError("Sign in to view and manage deterministic risk controls.");
      setLoading(false);
      return;
    }
    const [s, l, e, fii, ih, evs, lad, ck, feas] = await Promise.allSettled([
      apiRequestParsed<RiskStatus>("/risk/status", RiskStatusSchema),
      apiRequestParsed<RiskLimits>("/risk/limits", RiskLimitsSchema),
      apiRequest<RiskEventRow[]>("/risk/events"),
      apiRequest<FiiDiiSnapshotItem[]>("/intel/fii-dii"),
      apiRequest<IntelSyncHealthResponse>("/intel/sync-health"),
      apiRequest<MarketEventsResponse>("/intel/events"),
      apiRequest<ScalingLadderItem[]>("/strategies/scaling-ladder"),
      apiRequest<RiskCockpitResponse>("/risk/cockpit"),
      apiRequest<FeasibilityResponse>("/risk/feasibility"),
    ]);

    if (s.status === "fulfilled") {
      setStatus(s.value);
      setStatusUpdatedMs(Date.now());
    }
    if (l.status === "fulfilled") {
      setLimits(l.value);
      setLimitsUpdatedMs(Date.now());
      // Never clobber an in-progress edit with a poll (M15/M16).
      if (!draftDirtyRef.current) {
        setDraft(limitsToDraft(l.value));
        setDraftTier(l.value.profile_tier ?? "STANDARD");
      }
    }
    if (e.status === "fulfilled") setEvents(e.value);
    if (fii.status === "fulfilled") {
      setFiiList(fii.value);
      // Never clobber an in-progress manual override with a poll (M5).
      if (fii.value.length > 0 && !fiiDirtyRef.current) {
        setFiiCash(fii.value[0].fii_net_cash_inr);
        setDiiCash(fii.value[0].dii_net_cash_inr);
        setFiiFut(fii.value[0].fii_index_fut_net_inr);
        setFiiTradeDate(fii.value[0].trade_date);
      }
    }
    if (ih.status === "fulfilled") setIntelHealth(ih.value);
    if (evs.status === "fulfilled") setMarketEvents(evs.value);
    if (lad.status === "fulfilled") setLadderSummary(lad.value);
    if (ck.status === "fulfilled") {
      setCockpit(ck.value);
      setCockpitError(null);
    } else {
      setCockpitError(ck.reason instanceof Error ? ck.reason.message : "Risk cockpit unavailable");
    }
    if (feas.status === "fulfilled") {
      setFeasibility(feas.value);
      setFeasibilityError(null);
    } else {
      setFeasibilityError(
        feas.reason instanceof Error ? feas.reason.message : "Feasibility preview unavailable"
      );
    }

    const subFailures = [
      s.status === "rejected" ? "risk status (kill switch)" : null,
      l.status === "rejected" ? "risk limits" : null,
      ih.status === "rejected" ? "FII sync health" : null,
      fii.status === "rejected" ? "FII/DII" : null,
      evs.status === "rejected" ? "event calendar" : null,
      lad.status === "rejected" ? "scaling ladder" : null,
      e.status === "rejected" ? "risk events" : null,
    ].filter(Boolean);
    setSubPanelWarning(
      subFailures.length > 0
        ? `Some panels failed to refresh (${subFailures.join(", ")}) — their last loaded values are shown and may be stale.`
        : null
    );

    if (s.status === "fulfilled" && l.status === "fulfilled") {
      setLoadError(null);
      setLastUpdatedMs(Date.now());
    } else if (s.status === "fulfilled" || l.status === "fulfilled") {
      // Partial core load: keep the page usable, but the stale source is
      // named in the warning above and keeps its own older stamp (M1).
      setLoadError(null);
    } else {
      const firstRejected = [s, l, e].find(
        (r): r is PromiseRejectedResult => r.status === "rejected"
      );
      setLoadError(
        firstRejected?.reason instanceof Error
          ? firstRejected.reason.message
          : "Failed to load risk status"
      );
    }
    setLoading(false);
  }, []);

  usePolling(refreshAll, 10000);

  async function syncFiiDiiFromNse() {
    if (fiiSyncing) return;
    setFiiSyncing(true);
    setNotice(null);
    try {
      const res = await apiRequest<{
        synced: boolean;
        updated?: boolean;
        trade_date?: string;
        net_bias?: string;
        reason?: string;
      }>("/intel/fii-dii/sync-nse?force=true", { method: "POST" });
      await refreshAll();
      if (res.synced) {
        showNotice(
          `Synced live NSE FII/DII data for ${res.trade_date ?? "latest session"} (${res.net_bias ?? "NEUTRAL"}).`,
          "success"
        );
      } else {
        showNotice(res.reason ?? "NSE feed unavailable; manual override remains available.", "warning");
      }
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "Failed to auto-sync FII/DII from NSE", "error");
    } finally {
      setFiiSyncing(false);
    }
  }

  async function saveFiiDii(e: React.FormEvent) {
    e.preventDefault();
    if (fiiSaving) return;
    const fields: Array<[string, string]> = [
      ["FII Cash", fiiCash],
      ["DII Cash", diiCash],
      ["FII Index Futures", fiiFut],
    ];
    for (const [label, v] of fields) {
      if (v.trim() === "" || !Number.isFinite(Number(v))) {
        setFiiError(`${label} must be a number (negative values are allowed for net selling).`);
        return;
      }
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(fiiTradeDate)) {
      setFiiError("Choose the trade date these flows belong to.");
      return;
    }
    setFiiError(null);
    setFiiSaving(true);
    setNotice(null);
    // Preserve the stored index-options net for this date instead of
    // zeroing it on every manual save (M5).
    const storedOptNet =
      fiiList.find((f) => f.trade_date === fiiTradeDate)?.fii_index_opt_net_inr ??
      fiiList[0]?.fii_index_opt_net_inr ??
      "0.00";
    try {
      await apiRequest("/intel/fii-dii", {
        method: "POST",
        body: JSON.stringify({
          trade_date: fiiTradeDate,
          fii_net_cash_inr: fiiCash,
          dii_net_cash_inr: diiCash,
          fii_index_fut_net_inr: fiiFut,
          fii_index_opt_net_inr: storedOptNet,
        }),
      });
      fiiDirtyRef.current = false;
      await refreshAll();
      showNotice("FII/DII flow snapshot recorded.", "success");
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "Failed to save FII/DII data", "error");
    } finally {
      setFiiSaving(false);
    }
  }

  async function createMarketEvent(e: React.FormEvent) {
    e.preventDefault();
    if (eventBusy) return;
    if (!eventTitle.trim()) {
      setEventError("Event title is required — e.g. “RBI MPC decision”. Nothing was saved.");
      return;
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(eventDate)) {
      setEventError("Choose the event date — a future RBI/CPI event must not be dated today.");
      return;
    }
    if (eventStartTime && !/^\d{2}:\d{2}$/.test(eventStartTime)) {
      setEventError("Start time must be HH:MM (IST), or leave it blank for an all-day event.");
      return;
    }
    setEventError(null);
    setEventBusy(true);
    setNotice(null);
    try {
      await apiRequest("/intel/events", {
        method: "POST",
        body: JSON.stringify({
          title: eventTitle.trim(),
          category: eventCategory,
          event_date: eventDate,
          start_time_ist: eventStartTime || null,
          impact_level: eventImpact,
          block_new_trades: eventBlockTrades,
        }),
      });
      setEventTitle("");
      await refreshAll();
      showNotice("Macro/news event logged to risk & AI context.", "success");
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "Failed to log market event", "error");
    } finally {
      setEventBusy(false);
    }
  }

  async function deleteMarketEvent() {
    if (!deleteConfirm || deletingEventId) return;
    setDeletingEventId(deleteConfirm.id);
    try {
      await apiRequest(`/intel/events/${deleteConfirm.id}`, { method: "DELETE" });
      setDeleteConfirm(null);
      await refreshAll();
      showNotice(`Event “${deleteConfirm.title}” removed from the risk calendar.`, "success");
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "Failed to remove event", "error");
    } finally {
      setDeletingEventId(null);
    }
  }

  async function clearSafetyReview(e: React.FormEvent) {
    e.preventDefault();
    if (safetyBusy || !confirmReview || reviewNotes.trim().length < 5) return;
    if (safetyTotp.trim() && !isValidTotpCode(safetyTotp)) {
      setSafetyMfaError("Enter the 6-digit TOTP code from your authenticator app.");
      return;
    }
    setSafetyBusy(true);
    setNotice(null);
    setSafetyMfaError(null);
    try {
      await apiRequest("/risk/safety-review/clear", {
        method: "POST",
        headers: safetyTotp.trim() ? { "X-MFA-Code": safetyTotp.trim() } : undefined,
        body: JSON.stringify({ resolution_notes: reviewNotes.trim(), confirmed: true }),
      });
      setConfirmReview(false);
      setSafetyTotp("");
      await refreshAll();
      showNotice("Manual safety review cleared. Live execution remains OFF until explicit mode switch.", "success");
    } catch (err) {
      if (err instanceof ApiError && err.code.startsWith("MFA_")) {
        setSafetyMfaError(
          "Fresh MFA step-up required — enter a current 6-digit TOTP code above and clear again. The lock is still in place."
        );
      } else if (isOutcomeUnknownError(err)) {
        await refreshAll();
        showNotice(
          `Safety-review clear outcome unknown — the request did not complete (${err instanceof Error ? err.message : "request failed"}). The lock state above has been refreshed; verify before retrying.`,
          "warning"
        );
      } else {
        showNotice(err instanceof Error ? err.message : "Failed to clear safety review lock", "error");
      }
    } finally {
      setSafetyBusy(false);
    }
  }

  const killDeactRequiresMfa =
    cockpit?.mfa_controls?.kill_switch_deactivate_requires_mfa !== false;

  async function toggleKillSwitch(activate: boolean) {
    if (ksBusy) return;
    if (ksReason.trim().length < 3) {
      setKsError("Enter an audit reason of at least 3 characters before confirming.");
      return;
    }
    if (!activate && killDeactRequiresMfa && !/^\d{6}$/.test(ksTotp.trim())) {
      setKsError("Kill-switch deactivation requires a fresh 6-digit TOTP step-up. Enter the code to continue.");
      return;
    }
    setKsBusy(true);
    setKsError(null);
    setNotice(null);
    try {
      if (!activate && ksTotp.trim()) {
        // Backend verify route: POST /auth/mfa/step-up (fresh TOTP <= 5 min).
        const res = await apiRequest<{ access_token?: string }>("/auth/mfa/step-up", {
          method: "POST",
          body: JSON.stringify({ code: ksTotp.trim() }),
        });
        if (res.access_token && typeof window !== "undefined") {
          const refTok = window.localStorage.getItem("aioi_refresh_token") || "";
          setStoredTokens(res.access_token, refTok, false);
        }
        setKsTotp("");
      }
      await apiRequest(`/risk/kill-switch/${activate ? "activate" : "deactivate"}`, {
        method: "POST",
        body: JSON.stringify({ reason: ksReason.trim() }),
      });
      setKsConfirm(null);
      await refreshAll();
      showNotice(
        activate
          ? "GLOBAL KILL SWITCH ACTIVATED. New proposals/orders are halted."
          : "Kill switch deactivated. Live trading guards are re-armed per current mode.",
        activate ? "warning" : "success"
      );
    } catch (err) {
      const message = err instanceof Error ? err.message : "Kill switch action failed";
      if (isOutcomeUnknownError(err)) {
        // The action may have applied despite the failed response —
        // refresh first, then tell the operator to verify (C1).
        await refreshAll();
        setKsError(
          `${message} The kill-switch outcome is UNKNOWN — the state above has been refreshed. Verify it before retrying.`
        );
      } else {
        setKsError(`${message} The server refused the action, so the kill-switch state was not changed by this attempt.`);
      }
    } finally {
      setKsBusy(false);
    }
  }

  const draftErrors = useMemo(() => (draft ? validateDraft(draft) : {}), [draft]);
  const draftDiff = useMemo(() => {
    if (!draft || !limits) return [] as Array<{ label: string; from: string; to: string }>;
    const saved = limitsToDraft(limits);
    return DRAFT_FIELDS.filter((f) => {
      const a = Number(saved[f.key]);
      const b = Number(draft[f.key]);
      return Number.isFinite(a) && Number.isFinite(b) ? a !== b : saved[f.key] !== draft[f.key];
    }).map((f) => ({ label: f.label, from: saved[f.key], to: draft[f.key] }));
  }, [draft, limits]);

  const savedTier = limits?.profile_tier ?? "STANDARD";
  const tierChanged = Boolean(limits && draftTier !== savedTier);

  useEffect(() => {
    draftDirtyRef.current = draftDiff.length > 0 || tierChanged;
  }, [draftDiff, tierChanged]);

  const draftValid = Object.keys(draftErrors).length === 0;
  const isRaise = Boolean(draft && limits && draftIsRaise(draft, limits, tierChanged, draftTier));
  const limitsTotpInvalid = limitsTotp.trim() !== "" && !isValidTotpCode(limitsTotp);
  const canSaveLimits = Boolean(
    draft &&
      limits &&
      (draftDiff.length > 0 || tierChanged) &&
      draftValid &&
      confirmEdit &&
      !limitsBusy &&
      !limitsTotpInvalid,
  );

  async function saveLimits(e: React.FormEvent) {
    e.preventDefault();
    if (!draft || !limits || !canSaveLimits) return;
    setLimitsBusy(true);
    setNotice(null);
    setLimitsMfaError(null);
    try {
      const payload: Record<string, unknown> = { ...limits, confirmed: true, profile_tier: draftTier };
      for (const f of DRAFT_FIELDS) {
        payload[f.key] = f.integer ? Number(draft[f.key]) : draft[f.key].trim();
      }
      const saved = await apiRequestParsed<RiskLimits>("/risk/limits", RiskLimitsSchema, {
        method: "PUT",
        // Fresh MFA step-up for raises, sent inline so the save cannot
        // fail five minutes after login with no remedy on this page (H4).
        headers: limitsTotp.trim() ? { "X-MFA-Code": limitsTotp.trim() } : undefined,
        body: JSON.stringify(payload),
      });
      setLimits(saved);
      setLimitsUpdatedMs(Date.now());
      setDraft(limitsToDraft(saved));
      setDraftTier(saved.profile_tier ?? draftTier);
      setDraftTouched(false);
      setConfirmEdit(false);
      setLimitsTotp("");
      await refreshAll();
      showNotice(
        saved.loosening_deferred
          ? `Risk limits updated and audit-logged. Loosened values apply from the next session (${saved.pending_limits_effective_date ?? "next trading day"}); tier selectivity and tightenings are already active.`
          : "Risk limits updated and audit-logged.",
        "success",
      );
    } catch (err) {
      if (err instanceof ApiError && err.code.startsWith("MFA_")) {
        setLimitsMfaError(
          "Fresh MFA step-up required for this raise — enter a current 6-digit TOTP code above and save again. Your edits are kept; nothing was saved yet."
        );
        showNotice("Risk limits not saved yet: fresh MFA step-up required for a raise.", "warning");
      } else if (isOutcomeUnknownError(err)) {
        await refreshAll();
        showNotice(
          `Risk-limits save outcome unknown — the request did not complete (${err instanceof Error ? err.message : "request failed"}). The saved values above have been refreshed; verify them before retrying.`,
          "warning"
        );
      } else {
        showNotice(err instanceof Error ? err.message : "Update failed — limits unchanged", "error");
      }
    } finally {
      setLimitsBusy(false);
    }
  }

  // ---- Loss Budget derivations (H6): only from fetched API data. ----
  const capital = num(status?.capital_inr);
  const dailyCapInr = num(status?.daily_loss_limit_inr);
  const weeklyCapInr = num(status?.weekly_loss_limit_inr);
  const todayPnl = num(cockpit?.today_pnl_inr);
  const dailyPnlPct = num(status?.drawdown_ladder?.daily_pnl_pct);
  const weeklyPnlPct = num(status?.drawdown_ladder?.weekly_pnl_pct);
  const dayLossInr =
    todayPnl !== null
      ? Math.max(0, -todayPnl)
      : dailyPnlPct !== null && capital !== null
        ? Math.max(0, (-dailyPnlPct / 100) * capital)
        : null;
  const weekLossInr =
    weeklyPnlPct !== null && capital !== null ? Math.max(0, (-weeklyPnlPct / 100) * capital) : null;
  const dayLossPct = dayLossInr !== null && dailyCapInr ? (dayLossInr / dailyCapInr) * 100 : null;
  const weekLossPct = weekLossInr !== null && weeklyCapInr ? (weekLossInr / weeklyCapInr) * 100 : null;
  const pauseThreshold = limits?.consecutive_loss_pause_count ?? null;
  const consecPct =
    status && pauseThreshold ? (status.consecutive_losses / pauseThreshold) * 100 : null;
  const positionsPct =
    status && status.max_simultaneous_positions > 0
      ? (status.open_positions / status.max_simultaneous_positions) * 100
      : null;

  const marginPct = cockpit?.margin_utilization_pct ?? null;
  const greeks = cockpit?.portfolio_greeks;
  const deltaPer1Pct =
    greeks && Number.isFinite(greeks.net_delta) && Number.isFinite(greeks.spot_ref_price)
      ? greeks.net_delta * greeks.spot_ref_price * 0.01
      : null;
  const gammaPer1Pct =
    greeks && Number.isFinite(greeks.net_gamma) && Number.isFinite(greeks.spot_ref_price)
      ? 0.5 * greeks.net_gamma * Math.pow(greeks.spot_ref_price * 0.01, 2)
      : null;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Risk Center & Kill Switch"
          subtitle="Independent 15-point deterministic risk engine — AI models cannot override these limits"
          actions={
            <>
              <StaleChip updatedAt={lastUpdatedMs} staleAfterMs={25000} warnAfterMs={12000} />
              <span className="text-data font-mono text-terminal-muted">auto-refresh 10s</span>
              {status ? (
                <StatusPill tone={status.kill_switch_active ? "live" : "profit"}>
                  {status.kill_switch_active ? (
                    <>
                      <AlertOctagon className="w-3.5 h-3.5" aria-hidden="true" /> KILL SWITCH ACTIVE
                    </>
                  ) : (
                    <>
                      <ShieldCheck className="w-3.5 h-3.5" aria-hidden="true" /> RISK ENGINE NORMAL
                    </>
                  )}
                </StatusPill>
              ) : (
                <StatusPill tone="warn">Kill-switch state: Unavailable</StatusPill>
              )}
            </>
          }
        />

        {notice && <NoticeBanner message={notice} tone={noticeTone} />}
        {loadError && !status && <PanelError message={loadError} onRetry={() => void refreshAll()} />}
        {subPanelWarning && !loadError && (
          <NoticeBanner tone="warning" message={subPanelWarning} action={{ label: "Retry", onClick: () => void refreshAll() }} />
        )}
        {loadError && status && (
          <PanelError
            message={`Refresh failed — showing risk data as of ${formatIstTime(lastUpdatedMs)}. ${loadError}`}
            onRetry={() => void refreshAll()}
          />
        )}

        {/* Loss Budget (H6/M13) */}
        <section aria-label="Loss budget" className="terminal-card p-4 space-y-3">
          <SectionHeader
            title="Loss Budget"
            actions={
              <>
                {status?.daily_lockout_triggered && <StatusPill tone="loss">DAILY LOCKOUT</StatusPill>}
                {status?.weekly_lockout_triggered && <StatusPill tone="loss">WEEKLY LOCKOUT</StatusPill>}
                <span className="text-data font-mono text-terminal-muted">
                  as of {formatIstTime(lastUpdatedMs)}
                </span>
              </>
            }
          />
          {loading && !status ? (
            <SkeletonRows rows={3} />
          ) : (
            <>
              <div className="grid grid-cols-2 lg:grid-cols-4 gap-2.5">
                <StatCard
                  label="Capital"
                  value={capital !== null ? formatInr(capital, 0) : "Unavailable"}
                  tone={capital === null ? "warn" : "neutral"}
                />
                <StatCard
                  label="Today P&L"
                  value={todayPnl !== null ? formatInr(todayPnl, 0, { signed: true }) : "Unavailable"}
                  sub={
                    dailyPnlPct !== null
                      ? `${dailyPnlPct >= 0 ? "+" : ""}${dailyPnlPct.toFixed(2)}% of capital`
                      : "Daily % unavailable"
                  }
                  tone={todayPnl === null ? "warn" : todayPnl < 0 ? "loss" : "profit"}
                />
                <StatCard
                  label="Open positions"
                  value={status ? `${status.open_positions} / ${status.max_simultaneous_positions}` : "Unavailable"}
                  tone={status === null ? "warn" : "neutral"}
                />
                <StatCard
                  label="Consecutive losses"
                  value={
                    status
                      ? `${status.consecutive_losses}${pauseThreshold ? ` / ${pauseThreshold} pause` : ""}`
                      : "Unavailable"
                  }
                  tone={
                    status && pauseThreshold && status.consecutive_losses >= pauseThreshold
                      ? "loss"
                      : "neutral"
                  }
                />
              </div>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                <ConsumptionBar
                  label="Day loss vs daily cap"
                  usedLabel={
                    dayLossInr !== null && dailyCapInr !== null
                      ? `${formatInr(dayLossInr, 0)} of ${formatInr(dailyCapInr, 0)}`
                      : ""
                  }
                  pct={dayLossPct}
                  unavailableNote="Daily P&L is not reported by the status/cockpit payloads yet."
                />
                <ConsumptionBar
                  label="Week loss vs weekly cap"
                  usedLabel={
                    weekLossInr !== null && weeklyCapInr !== null
                      ? `${formatInr(weekLossInr, 0)} of ${formatInr(weeklyCapInr, 0)}`
                      : ""
                  }
                  pct={weekLossPct}
                  unavailableNote="Weekly P&L % is not reported by the status payload yet."
                />
                <ConsumptionBar
                  label="Consecutive losses vs pause threshold"
                  usedLabel={
                    status && pauseThreshold
                      ? `${status.consecutive_losses} of ${pauseThreshold}`
                      : ""
                  }
                  pct={consecPct}
                  unavailableNote="Pause threshold loads with risk limits."
                />
                <ConsumptionBar
                  label="Positions used"
                  usedLabel={
                    status ? `${status.open_positions} of ${status.max_simultaneous_positions}` : ""
                  }
                  pct={positionsPct}
                />
              </div>
            </>
          )}
        </section>

        {loading && !cockpit && !cockpitError ? (
          <section className="terminal-card p-4">
            <SkeletonRows rows={3} />
          </section>
        ) : cockpitError && !cockpit ? (
          <PanelError message={`Risk cockpit unavailable: ${cockpitError}`} onRetry={() => void refreshAll()} />
        ) : cockpit ? (
          <section aria-label="Unified risk cockpit" className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-terminal-text">
                  Unified Risk Cockpit (Single-Screen Control)
                </h2>
                <p className="text-data text-terminal-muted">
                  Live portfolio Greeks, spot/vol stress loss, margin utilization, drawdown ladder &amp; MFA controls.
                </p>
              </div>
              <StatusPill tone={cockpit.portfolio_stress.stress_gate_passed ? "profit" : "loss"}>
                STRESS GATE: {cockpit.portfolio_stress.stress_gate_passed ? "PASS" : "BREACH"} · Worst{" "}
                {formatInr(cockpit.portfolio_stress.worst_stress_loss_inr, 0)} (
                {cockpit.portfolio_stress.worst_stress_loss_pct}%)
              </StatusPill>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-2.5 font-mono tabular-nums">
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-data text-terminal-muted">
                  PORTFOLIO GREEKS (SPOT {formatInr(greeks?.spot_ref_price, 2)})
                </div>
                <div className="text-terminal-text font-semibold">
                  Δ {greeks?.net_delta} · Γ {greeks?.net_gamma}
                </div>
                <div className="text-terminal-secondary">
                  Vega {formatInr(greeks?.net_vega, 0)}/vol pt · Θ {formatInr(greeks?.net_theta, 0)}/day
                </div>
                <div className="text-terminal-secondary">
                  Δ P&amp;L per +1% spot ≈{" "}
                  {deltaPer1Pct !== null ? formatInr(deltaPer1Pct, 0, { signed: true }) : "Unavailable"}
                  {gammaPer1Pct !== null && (
                    <> · Γ add-on ≈ {formatInr(gammaPer1Pct, 0, { signed: true })}</>
                  )}
                </div>
                <div className="text-meta font-sans text-terminal-muted">
                  Linear delta approximation at the reference spot; stress grid below is authoritative.
                </div>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-2">
                <div className="text-data text-terminal-muted">
                  MARGIN UTILIZATION ({marginPct !== null ? `${marginPct}%` : "Unavailable"})
                </div>
                <div className="text-terminal-text font-semibold">
                  Used {formatInr(cockpit.used_margin_inr, 0)} / Avail {formatInr(cockpit.available_margin_inr, 0)}
                </div>
                <div className="text-terminal-secondary">
                  Equity {formatInr(cockpit.broker_equity_inr, 0)} · Day P&amp;L{" "}
                  {formatInr(cockpit.today_pnl_inr, 0, { signed: true })}
                </div>
                <ConsumptionBar
                  label="Margin used"
                  usedLabel={marginPct !== null ? `${marginPct}%` : ""}
                  pct={marginPct}
                />
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-data text-terminal-muted">DRAWDOWN LADDER</div>
                <div className="font-semibold text-warn">
                  Tier {cockpit.drawdown_ladder.current_tier} ({cockpit.drawdown_ladder.size_multiplier}x size)
                </div>
                <div className="text-terminal-secondary">
                  Day DD{" "}
                  {cockpit.drawdown_ladder.day_drawdown_pct !== undefined
                    ? `${cockpit.drawdown_ladder.day_drawdown_pct}%`
                    : "Unavailable"}{" "}
                  · Week DD{" "}
                  {cockpit.drawdown_ladder.week_drawdown_pct !== undefined
                    ? `${cockpit.drawdown_ladder.week_drawdown_pct}%`
                    : "Unavailable"}
                </div>
                <details className="text-data">
                  <summary className="cursor-pointer font-sans font-semibold text-terminal-secondary min-h-[40px] flex items-center">
                    Why this tier? (full reason)
                  </summary>
                  <p className="font-sans text-terminal-secondary pt-1">{cockpit.drawdown_ladder.reason}</p>
                  <p className="font-sans text-terminal-muted pt-1">
                    Size multiplier {cockpit.drawdown_ladder.size_multiplier}x applies to new
                    position sizing until drawdown recovers above this tier&apos;s threshold.
                  </p>
                </details>
              </div>
              <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                <div className="text-data text-terminal-muted">MFA GOVERNANCE SWITCHES (server-reported)</div>
                <div className="text-terminal-text font-semibold">
                  Kill-switch deactivation MFA:{" "}
                  {cockpit.mfa_controls?.kill_switch_deactivate_requires_mfa === undefined ? (
                    <span className="text-warn">Unknown</span>
                  ) : cockpit.mfa_controls.kill_switch_deactivate_requires_mfa ? (
                    "YES — fresh TOTP required"
                  ) : (
                    "NO"
                  )}
                </div>
                <div className="text-terminal-text font-semibold">
                  Approvals MFA:{" "}
                  {cockpit.mfa_controls?.proposal_approval_requires_mfa === undefined ? (
                    <span className="text-warn">Unknown</span>
                  ) : cockpit.mfa_controls.proposal_approval_requires_mfa ? (
                    "YES"
                  ) : (
                    "NO"
                  )}
                </div>
                <div className="text-data text-terminal-secondary">
                  Live stages: {cockpit.scaling_ladders.filter((x) => x.current_stage !== "PAPER_SHADOW").length} /{" "}
                  {cockpit.scaling_ladders.length} · as of {formatIstTime(lastUpdatedMs)}
                </div>
              </div>
            </div>

            <div>
              <div className="text-data font-medium text-terminal-muted mb-1.5">
                Stress scenarios — estimated P&amp;L if spot and volatility move as labelled
              </div>
              <div className="grid grid-cols-2 sm:grid-cols-4 lg:grid-cols-8 gap-1.5 font-mono text-data tabular-nums">
                {cockpit.portfolio_stress.scenarios.map((sc) => (
                  <div
                    key={sc.scenario}
                    className={`rounded border px-2 py-1.5 ${
                      sc.spot_shock_pct <= -3
                        ? "border-warn-border bg-warn-bg/60"
                        : "border-terminal-border bg-terminal-bg"
                    }`}
                  >
                    <div className="text-meta text-terminal-muted">{humanStressLabel(sc)}</div>
                    <div
                      className={`font-semibold ${
                        Number(sc.estimated_pnl_inr) < 0 ? "text-loss" : "text-profit"
                      }`}
                    >
                      {formatInr(sc.estimated_pnl_inr, 0, { signed: true })}
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {cockpit.margin_trajectory.length > 0 && (
              <div className="space-y-1 font-mono text-data">
                <div className="text-terminal-muted">RECENT MARGIN UTILIZATION TRAJECTORY</div>
                <div className="flex flex-wrap gap-1.5">
                  {cockpit.margin_trajectory.map((m) => (
                    <span
                      key={m.trade_date}
                      className="px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-terminal-secondary"
                    >
                      {m.trade_date}: {m.utilization_pct}% ({formatInr(m.open_exposure_inr, 0)})
                    </span>
                  ))}
                </div>
              </div>
            )}
          </section>
        ) : null}

        <section aria-label="Safety incident lock and scaling ladder" className="terminal-card p-4 space-y-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-terminal-text">
                Phase 5 Safety-Incident Lock &amp; Scaling Ladder Status
              </h2>
              <p className="text-data text-terminal-muted">
                Any live safety incident forces live trading OFF until cleared with fresh MFA step-up; trailing 30-trade negative expectancy auto-demotes strategies to shadow.
              </p>
            </div>
            <Link
              href="/strategy-lab"
              className="inline-flex min-h-[40px] items-center px-2.5 rounded border border-info-border bg-info-bg text-info font-mono font-semibold"
            >
              Manage Scaling Ladder ({ladderSummary.filter((x) => x.current_stage !== "PAPER_SHADOW").length} Live /{" "}
              {ladderSummary.filter((x) => x.demotion.is_demoted).length} Demoted)
            </Link>
          </div>
          {status?.live_safety_review_required ? (
            <form onSubmit={clearSafetyReview} className="rounded border border-loss-border bg-loss-bg/60 p-3 space-y-2.5">
              <div className="font-mono font-semibold text-loss">
                LIVE SAFETY REVIEW REQUIRED: {status.live_safety_incident_reason ?? "SAFETY_INCIDENT"} (
                {status.live_safety_incident_at ? formatIstDateTime(status.live_safety_incident_at) : "time unavailable"})
              </div>
              <label className="block space-y-1">
                <span className="font-medium text-terminal-text">Resolution notes (min 5 characters)</span>
                <input
                  type="text"
                  aria-label="Safety review resolution notes"
                  value={reviewNotes}
                  onChange={(e) => setReviewNotes(e.target.value)}
                  className="terminal-input w-full font-mono min-h-[40px]"
                />
              </label>
              <label className="block space-y-1">
                <span className="font-medium text-terminal-text">
                  TOTP code (fresh MFA step-up, required to clear)
                </span>
                <input
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  aria-label="TOTP code for safety review clear"
                  aria-invalid={safetyMfaError ? true : undefined}
                  aria-describedby={safetyMfaError ? "safety-mfa-error" : undefined}
                  value={safetyTotp}
                  onChange={(e) => {
                    setSafetyTotp(e.target.value);
                    if (safetyMfaError) setSafetyMfaError(null);
                  }}
                  className="terminal-input w-full font-mono min-h-[40px]"
                  placeholder="123456"
                />
                <span className="block text-data text-terminal-muted">
                  Leave blank only if you stepped up within the last 5 minutes.
                </span>
              </label>
              {safetyMfaError && (
                <p id="safety-mfa-error" role="alert" className="text-data font-semibold text-loss">
                  {safetyMfaError}
                </p>
              )}
              <label className="flex items-start gap-2 text-terminal-text cursor-pointer">
                <input
                  type="checkbox"
                  checked={confirmReview}
                  onChange={(e) => setConfirmReview(e.target.checked)}
                  className="mt-0.5"
                />
                <span>Confirm manual incident review completed (fresh MFA step-up required by the server)</span>
              </label>
              <Button
                type="submit"
                variant="danger"
                busy={safetyBusy}
                busyLabel="Clearing…"
                disabled={!confirmReview || reviewNotes.trim().length < 5}
              >
                Clear Safety Lock (Keep Live OFF)
              </Button>
              {(!confirmReview || reviewNotes.trim().length < 5) && (
                <p className="text-data text-terminal-muted">
                  Tick the confirmation and enter resolution notes to enable clearing.
                </p>
              )}
            </form>
          ) : (
            <div className="text-data font-mono text-profit bg-profit-bg border border-profit-border rounded px-2.5 py-1.5">
              SAFETY INCIDENT LOCK: CLEAR{" "}
              {status?.live_safety_reviewed_at ? `(Last reviewed: ${formatIstDateTime(status.live_safety_reviewed_at)})` : ""}
            </div>
          )}
        </section>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section
            aria-label="Emergency global kill switch"
            className={`rounded-lg border p-4 space-y-3 shadow-panel ${
              status?.kill_switch_active ? "border-loss-border bg-loss-bg/50" : "border-terminal-border bg-terminal-panel"
            }`}
          >
            <h2 className="text-sm font-semibold text-loss flex items-center gap-2">
              <AlertOctagon className="w-4 h-4" aria-hidden="true" />
              <span>Emergency Global Kill Switch</span>
              {status ? (
                <StatusPill tone={status.kill_switch_active ? "live" : "profit"}>
                  {status.kill_switch_active ? "ACTIVE" : "INACTIVE"}
                </StatusPill>
              ) : (
                <StatusPill tone="warn">STATE UNAVAILABLE</StatusPill>
              )}
            </h2>
            <p className="text-xs text-terminal-muted">
              Immediately halts new proposals/orders and cancels open orders with broker confirmation.
              Deactivation re-arms trading and requires a fresh TOTP step-up
              {killDeactRequiresMfa ? " (server-reported: required)" : " (server-reported: not required)"}.
            </p>
            <label className="block space-y-1 text-xs">
              <span className="font-medium text-terminal-text">Audit reason (min 3 characters)</span>
              <input
                type="text"
                aria-label="Kill switch reason"
                value={ksReason}
                onChange={(e) => setKsReason(e.target.value)}
                className="terminal-input w-full min-h-[40px]"
                placeholder="Reason for activation/deactivation"
              />
            </label>
            <div className="flex flex-wrap gap-2">
              <Button
                variant="danger"
                disabled={ksBusy || status?.kill_switch_active === true}
                onClick={() => {
                  setKsError(null);
                  setKsConfirm("activate");
                }}
              >
                Activate Kill Switch
              </Button>
              <Button
                variant="outline"
                disabled={ksBusy || status?.kill_switch_active === false}
                onClick={() => {
                  setKsError(null);
                  setKsConfirm("deactivate");
                }}
              >
                Deactivate
              </Button>
            </div>
            <p className="text-data text-terminal-muted">
              Current state:{" "}
              <span className="font-mono font-semibold text-terminal-text">
                {status
                  ? status.kill_switch_active
                    ? "ACTIVE — new proposals/orders halted"
                    : "INACTIVE — trading guards armed"
                  : "Unavailable"}
              </span>{" "}
              · Last updated {formatIstTime(statusUpdatedMs)}
            </p>
          </section>

          {draft && limits ? (
            <form onSubmit={saveLimits} className="terminal-card p-4 space-y-3 text-xs" noValidate>
              <SectionHeader
                title="Configurable Capital & Loss Limits"
                actions={
                  draftDiff.length > 0 || tierChanged ? (
                    <Button
                      variant="ghost"
                      disabled={limitsBusy}
                      onClick={() => {
                        setDraft(limitsToDraft(limits));
                        setDraftTier(limits.profile_tier ?? "STANDARD");
                        setConfirmEdit(false);
                        setDraftTouched(false);
                      }}
                    >
                      Reset to saved
                    </Button>
                  ) : undefined
                }
              />
              <div className="space-y-2">
                <div className="text-terminal-muted font-medium">
                  Risk tier <span className="text-meta">(saved: {savedTier === "SMALL_ACCOUNT" ? "Small account" : "Standard"} · limits as of {formatIstTime(limitsUpdatedMs)})</span>
                </div>
                <div className="grid grid-cols-2 gap-2.5" role="radiogroup" aria-label="Risk tier">
                  {(
                    [
                      {
                        value: "STANDARD",
                        title: "Standard",
                        body: "0.5% risk per trade, −2% daily stop. At small capital most 1-lot structures size to 0 lots.",
                      },
                      {
                        value: "SMALL_ACCOUNT",
                        title: "Small account",
                        body: "2% risk per trade, −4% daily stop, plus 100-pt wing cap, credit floors and a higher expectancy hurdle below ₹1L.",
                      },
                    ] as const
                  ).map((tier) => (
                    <Button variant="card" key={tier.value} role="radio" aria-checked={draftTier === tier.value} disabled={limitsBusy} onClick={() => {
                        setDraftTier(tier.value);
                        setDraftTouched(true);
                        setDraft((d) => (d ? { ...d, ...TIER_PRESETS[tier.value] } : d));
                      }}>
                      <span className="block font-semibold text-terminal-text">{tier.title}</span>
                      <span className="block text-data text-terminal-muted">{tier.body}</span>
                    </Button>
                  ))}
                </div>
                <p className="text-data text-terminal-muted">
                  Switching tier loads its preset values below. Loosened limits (for example 0.5% → 2% per trade) take
                  effect from the next trading session; the tier&apos;s selectivity applies immediately. Fine-tune the
                  numbers after saving if you want values between presets.
                </p>
                {limits.pending_limits_effective_date && (
                  <p className="text-data font-semibold text-warn">
                    Queued limit changes take effect on {limits.pending_limits_effective_date}.
                  </p>
                )}
              </div>
              <div className="grid grid-cols-2 gap-2.5 font-mono tabular-nums">
                {DRAFT_FIELDS.map((f) => {
                  const err = draftTouched ? draftErrors[f.key] : undefined;
                  const errId = `risk-limit-${f.key}-error`;
                  return (
                    <label key={f.key} className="space-y-1">
                      <span className="text-terminal-muted font-medium block font-sans">
                        {f.label} <span className="text-meta">({f.hint})</span>
                      </span>
                      <input
                        type="number"
                        inputMode="decimal"
                        min={f.min ?? f.minExclusive}
                        max={f.max}
                        step={f.step}
                        value={draft[f.key]}
                        aria-invalid={err ? true : undefined}
                        aria-describedby={err ? errId : undefined}
                        onChange={(e) => {
                          setDraftTouched(true);
                          setDraft((d) => (d ? { ...d, [f.key]: e.target.value } : d));
                        }}
                        onBlur={() => setDraftTouched(true)}
                        className="terminal-input w-full min-h-[40px]"
                      />
                      {err && (
                        <span id={errId} role="alert" className="block font-sans text-data font-semibold text-loss">
                          {err}
                        </span>
                      )}
                    </label>
                  );
                })}
              </div>

              {(draftDiff.length > 0 || tierChanged) && (
                <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 space-y-1">
                  <div className="font-semibold text-warn">Pending changes (not saved yet)</div>
                  <ul className="font-mono text-data text-terminal-secondary space-y-0.5">
                    {tierChanged && (
                      <li>
                        Risk tier: {savedTier} → <strong className="text-terminal-text">{draftTier}</strong>
                      </li>
                    )}
                    {draftDiff.map((d) => (
                      <li key={d.label}>
                        {d.label}: {d.from} → <strong className="text-terminal-text">{d.to}</strong>
                      </li>
                    ))}
                  </ul>
                </div>
              )}

              {isRaise && (
                <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 space-y-2">
                  <div className="font-semibold text-warn">
                    This change raises risk limits — fresh MFA step-up required
                  </div>
                  <p className="text-data text-terminal-secondary">
                    The server requires a TOTP verification no older than 5 minutes for any raise
                    (including the Small-account tier switch). Enter a current 6-digit code; leave
                    it blank only if you stepped up within the last 5 minutes.
                  </p>
                  <label className="block space-y-1">
                    <span className="text-terminal-muted font-medium block">TOTP code (6 digits)</span>
                    <input
                      type="text"
                      inputMode="numeric"
                      autoComplete="one-time-code"
                      aria-label="TOTP code for risk limit raise"
                      aria-invalid={limitsMfaError || limitsTotpInvalid ? true : undefined}
                      aria-describedby={limitsMfaError ? "limits-mfa-error" : undefined}
                      value={limitsTotp}
                      onChange={(e) => {
                        setLimitsTotp(e.target.value);
                        if (limitsMfaError) setLimitsMfaError(null);
                      }}
                      className="terminal-input w-full min-h-[40px] font-mono"
                      placeholder="123456"
                    />
                  </label>
                  {limitsTotpInvalid && (
                    <p role="alert" className="text-data font-semibold text-loss">
                      Enter exactly 6 digits.
                    </p>
                  )}
                  {limitsMfaError && (
                    <p id="limits-mfa-error" role="alert" className="text-data font-semibold text-loss">
                      {limitsMfaError}
                    </p>
                  )}
                </div>
              )}

              <label className="flex items-start gap-2 text-terminal-secondary cursor-pointer">
                <input
                  type="checkbox"
                  checked={confirmEdit}
                  onChange={(e) => setConfirmEdit(e.target.checked)}
                  className="mt-0.5 rounded border-terminal-border-strong"
                />
                <span>Confirm audit-logged modification of risk limits</span>
              </label>
              <Button type="submit" variant="primary" busy={limitsBusy} busyLabel="Saving…" disabled={!canSaveLimits}>
                Update Risk Limits
              </Button>
              {!canSaveLimits && (
                <p className="text-data text-terminal-muted">
                  {draftDiff.length === 0 && !tierChanged
                    ? "No changes to save."
                    : !draftValid
                      ? "Fix the highlighted fields before saving."
                      : limitsTotpInvalid
                        ? "Enter a valid 6-digit TOTP code (or clear the field if you stepped up within 5 minutes)."
                        : "Tick the confirmation above to enable saving."}
                </p>
              )}
            </form>
          ) : (
            <section className="terminal-card p-4">
              {loading ? <SkeletonRows rows={4} /> : <PanelError message="Risk limits unavailable." onRetry={() => void refreshAll()} />}
            </section>
          )}
        </div>

        <TierFeasibilityPanel
          feasibility={feasibility}
          error={feasibilityError}
          loading={loading}
          onRetry={() => void refreshAll()}
          unsavedTierChange={tierChanged}
        />

        {marketEvents?.event_risk_active && (
          <NoticeBanner
            tone="warning"
            message={`EVENT RISK BLOCK ACTIVE: ${marketEvents.blocking_events
              .map((b) => b.title)
              .join(", ")}. New proposals & live orders are halted until dismissed.`}
          />
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section aria-label="Macro and news event calendar guard" className="terminal-card p-4 space-y-3 text-xs">
            <h2 className="text-sm font-semibold text-terminal-text">
              Macro / News Event Calendar Guard
            </h2>
            <form onSubmit={createMarketEvent} className="grid grid-cols-1 sm:grid-cols-4 gap-2 font-mono" noValidate>
              <div className="sm:col-span-2 space-y-1">
                <input
                  type="text"
                  aria-label="Event title"
                  aria-invalid={eventError ? true : undefined}
                  aria-describedby={eventError ? "event-title-error" : undefined}
                  placeholder="e.g. RBI MPC / CPI Print"
                  value={eventTitle}
                  onChange={(e) => {
                    setEventTitle(e.target.value);
                    if (eventError) setEventError(null);
                  }}
                  className="terminal-input w-full min-h-[40px]"
                />
                {eventError && (
                  <p id="event-title-error" role="alert" className="font-sans text-data font-semibold text-loss">
                    {eventError}
                  </p>
                )}
              </div>
              <select
                aria-label="Event category"
                value={eventCategory}
                onChange={(e) => setEventCategory(e.target.value)}
                className="terminal-input min-h-[40px]"
              >
                <option value="MACRO">MACRO</option>
                <option value="EXPIRY">EXPIRY</option>
                <option value="EARNINGS">EARNINGS</option>
                <option value="CUSTOM">CUSTOM</option>
              </select>
              <select
                aria-label="Event impact"
                value={eventImpact}
                onChange={(e) => setEventImpact(e.target.value as "HIGH" | "MEDIUM" | "LOW")}
                className="terminal-input min-h-[40px]"
              >
                <option value="HIGH">HIGH</option>
                <option value="MEDIUM">MEDIUM</option>
                <option value="LOW">LOW</option>
              </select>
              <label className="space-y-1 font-sans">
                <span className="text-terminal-muted block">Event date</span>
                <input
                  type="date"
                  aria-label="Event date"
                  value={eventDate}
                  onChange={(e) => setEventDate(e.target.value)}
                  className="terminal-input w-full min-h-[40px]"
                />
              </label>
              <label className="space-y-1 font-sans">
                <span className="text-terminal-muted block">Start time IST (optional)</span>
                <input
                  type="time"
                  aria-label="Event start time IST"
                  value={eventStartTime}
                  onChange={(e) => setEventStartTime(e.target.value)}
                  className="terminal-input w-full min-h-[40px]"
                />
              </label>
              <label className="sm:col-span-2 flex items-center gap-2 text-terminal-secondary cursor-pointer font-sans min-h-[40px]">
                <input
                  type="checkbox"
                  checked={eventBlockTrades}
                  onChange={(e) => setEventBlockTrades(e.target.checked)}
                />
                <span>Block new proposals/orders during event</span>
              </label>
              <Button type="submit" variant="primary" busy={eventBusy} busyLabel="Adding…" className="sm:col-span-2">
                Add Macro Event
              </Button>
            </form>
            <div className="space-y-1.5 font-mono">
              {(marketEvents?.events ?? []).length === 0 ? (
                <div className="text-terminal-muted font-sans">No active macro/news events logged.</div>
              ) : (
                (marketEvents?.events ?? []).map((ev) => (
                  <div
                    key={ev.id}
                    className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-2 flex items-center justify-between gap-2"
                  >
                    <div>
                      <div className="font-semibold text-terminal-text">
                        {ev.title}{" "}
                        <span className="text-meta text-warn">
                          [{ev.category} · {ev.impact_level}]
                        </span>
                      </div>
                      <div className="text-meta text-terminal-muted">
                        {ev.event_date} · {ev.block_new_trades ? "BLOCKS TRADES" : "ADVISORY"}
                      </div>
                    </div>
                    <Button
                      variant="outline"
                      busy={deletingEventId === ev.id}
                      busyLabel="Removing…"
                      disabled={deletingEventId !== null}
                      onClick={() =>
                        setDeleteConfirm({
                          id: ev.id,
                          title: ev.title,
                          category: ev.category,
                          impact: ev.impact_level,
                          blocksTrades: ev.block_new_trades,
                        })
                      }
                    >
                      Remove
                    </Button>
                  </div>
                ))
              )}
            </div>
          </section>

          <section aria-label="FII DII institutional flow" className="terminal-card p-4 space-y-3 text-xs">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-2">
                <h2 className="text-sm font-semibold text-terminal-text">
                  FII / DII Institutional Flow (Cr INR)
                </h2>
                {fiiList[0] && (
                  <StatusPill
                    tone={
                      fiiList[0].source === "NSE_AUTO" || (fiiList[0].notes ?? "").startsWith("NSE Auto-Sync")
                        ? "info"
                        : "neutral"
                    }
                  >
                    {fiiList[0].source === "NSE_AUTO" || (fiiList[0].notes ?? "").startsWith("NSE Auto-Sync")
                      ? "NSE AUTO-SYNC"
                      : "MANUAL"}
                  </StatusPill>
                )}
              </div>
              <Button variant="outline" busy={fiiSyncing} busyLabel="Syncing NSE…" onClick={() => void syncFiiDiiFromNse()}>
                Sync Live from NSE
              </Button>
            </div>
            <p className="text-data text-terminal-muted">
              Auto-syncs official NSE Cash FII/DII &amp; Index Futures OI on startup and hourly (EOD published
              ~18:30 IST). Use the inputs below only for a manual override.
            </p>
            {intelHealth && (
              <div
                className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-2 space-y-1"
                aria-label="FII DII sync health"
              >
                <div className="flex flex-wrap items-center gap-2">
                  {(() => {
                    const fiiStatus = (intelHealth.fii_status ?? "").toUpperCase();
                    const healthy =
                      !intelHealth.sync_health.stale_alert &&
                      (fiiStatus === "AVAILABLE" || fiiStatus === "FRESH");
                    return (
                      <StatusPill
                        tone={intelHealth.sync_health.stale_alert ? "loss" : healthy ? "profit" : "warn"}
                      >
                        {intelHealth.sync_health.stale_alert
                          ? "SYNC STALE"
                          : healthy
                            ? "SYNC HEALTHY"
                            : `SYNC ${fiiStatus || "UNKNOWN"}`}
                      </StatusPill>
                    );
                  })()}
                  <span className="text-terminal-secondary">
                    Status {intelHealth.fii_status ?? "Unavailable"}
                    {intelHealth.age_trading_days != null &&
                      ` · ${intelHealth.age_trading_days} trading day(s) old`}
                  </span>
                  {intelHealth.sync_health.consecutive_sync_failures > 0 && (
                    <span className="text-loss">
                      {intelHealth.sync_health.consecutive_sync_failures} consecutive sync failure(s)
                    </span>
                  )}
                </div>
                {intelHealth.sync_health.stale_alert && intelHealth.sync_health.stale_reason && (
                  <p role="alert" className="text-data font-semibold text-loss">
                    {intelHealth.sync_health.stale_reason}
                  </p>
                )}
                {intelHealth.positioning && (
                  <p className="text-terminal-secondary">
                    FII index-futures positioning{" "}
                    <span
                      className={`font-semibold ${
                        intelHealth.positioning.status.toUpperCase() === "AVAILABLE"
                          ? "text-terminal-muted"
                          : "text-warn"
                      }`}
                    >
                      ({intelHealth.positioning.status.replaceAll("_", " ")})
                    </span>
                    :{" "}
                    <span className="font-semibold text-terminal-text">
                      {intelHealth.positioning.bucket.replaceAll("_", " ")}
                    </span>
                    {intelHealth.positioning.net_contracts != null &&
                      ` · net ${intelHealth.positioning.net_contracts.toLocaleString("en-IN")} contracts`}
                    {intelHealth.positioning.day_change_contracts != null &&
                      ` · Δ1d ${intelHealth.positioning.day_change_contracts.toLocaleString("en-IN")}`}
                    {intelHealth.positioning.net_zscore_60 != null &&
                      ` · 60-session z ${intelHealth.positioning.net_zscore_60.toFixed(2)}`}
                  </p>
                )}
                {intelHealth.sync_health.last_sync_success_at && (
                  <p className="text-meta text-terminal-muted">
                    Last successful sync {formatIstDateTime(intelHealth.sync_health.last_sync_success_at)}
                  </p>
                )}
              </div>
            )}
            <form onSubmit={saveFiiDii} className="grid grid-cols-3 gap-2 font-mono" noValidate>
              {(
                [
                  ["FII Cash", fiiCash, setFiiCash],
                  ["DII Cash", diiCash, setDiiCash],
                  ["FII Idx Fut", fiiFut, setFiiFut],
                ] as const
              ).map(([label, value, setter]) => (
                <label key={label} className="space-y-1">
                  <span className="text-terminal-muted block">{label} (₹ cr)</span>
                  <input
                    type="text"
                    inputMode="decimal"
                    aria-label={`${label} net value in crore INR`}
                    value={value}
                    onChange={(e) => {
                      fiiDirtyRef.current = true;
                      setter(e.target.value);
                    }}
                    className="terminal-input w-full min-h-[40px]"
                  />
                </label>
              ))}
              <label className="col-span-3 space-y-1 font-sans">
                <span className="text-terminal-muted block">Trade date these flows belong to</span>
                <input
                  type="date"
                  aria-label="FII DII trade date"
                  value={fiiTradeDate}
                  onChange={(e) => {
                    fiiDirtyRef.current = true;
                    setFiiTradeDate(e.target.value);
                  }}
                  className="terminal-input w-full min-h-[40px]"
                />
                <span className="block text-data text-terminal-muted">
                  Saving records/updates this date&apos;s row and preserves its stored index-options net.
                </span>
              </label>
              {fiiError && (
                <p role="alert" className="col-span-3 font-sans text-data font-semibold text-loss">
                  {fiiError}
                </p>
              )}
              <Button type="submit" variant="primary" busy={fiiSaving} busyLabel="Saving…" className="col-span-3">
                Save Manual Override
              </Button>
            </form>
            <div className="space-y-1.5 font-mono">
              {fiiList.slice(0, 4).map((f) => (
                <div
                  key={f.id}
                  className="rounded-md border border-terminal-border bg-terminal-bg px-2.5 py-1.5 space-y-0.5"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-terminal-secondary">
                      {f.trade_date} · FII {formatCroreInr(f.fii_net_cash_inr)} · DII {formatCroreInr(f.dii_net_cash_inr)}
                    </span>
                    <span
                      className={`font-semibold ${
                        f.net_bias === "BULLISH"
                          ? "text-profit"
                          : f.net_bias === "BEARISH"
                            ? "text-loss"
                            : "text-terminal-muted"
                      }`}
                    >
                      {f.net_bias}
                    </span>
                  </div>
                  {f.fii_idx_fut_net_contracts != null && (
                    <div className="text-meta font-sans text-terminal-muted">
                      FII idx fut net {f.fii_idx_fut_net_contracts.toLocaleString("en-IN")} contracts
                      {f.fii_idx_opt_net_bullish_contracts != null &&
                        ` · opt net bullish ${f.fii_idx_opt_net_bullish_contracts.toLocaleString("en-IN")}`}
                    </div>
                  )}
                  {f.notes && <div className="text-meta font-sans text-terminal-muted">{f.notes}</div>}
                </div>
              ))}
            </div>
          </section>
        </div>

        <section aria-label="Risk events and rejections" className="terminal-card overflow-hidden">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Risk Events &amp; Rejections
          </div>
          {loading && events.length === 0 ? (
            <div className="p-4">
              <SkeletonRows rows={3} />
            </div>
          ) : (
            <div
              className="overflow-x-auto"
              tabIndex={0}
              role="region"
              aria-label="Risk events and rejections table (scrollable)"
            >
              <Table caption="Risk engine events and rejections with severity and message" className="min-w-[720px]">
                
                <TableHead>
                  <Tr>
                    <Th scope="col" className="">Timestamp</Th>
                    <Th scope="col" className="">Severity</Th>
                    <Th scope="col" className="">Event</Th>
                    <Th scope="col" className="">Message</Th>
                  </Tr>
                </TableHead>
                <tbody className="divide-y divide-terminal-border">
                  {events.length === 0 ? (
                    <Tr>
                      <Td colSpan={4} className="text-center text-terminal-muted font-sans">
                        No risk events recorded.
                      </Td>
                    </Tr>
                  ) : (
                    events.map((ev) => (
                      <Tr key={ev.id} className="hover:bg-terminal-surface/60 transition-colors">
                        <Td className="text-terminal-secondary">{formatIstDateTime(ev.occurred_at)}</Td>
                        <Td className="">
                          <StatusPill
                            tone={
                              ev.severity.toUpperCase().includes("CRITICAL") ||
                              ev.severity.toUpperCase().includes("HIGH")
                                ? "loss"
                                : ev.severity.toUpperCase().includes("WARN")
                                  ? "warn"
                                  : "info"
                            }
                          >
                            {ev.severity}
                          </StatusPill>
                        </Td>
                        <Td className="text-info font-semibold">{ev.event_type}</Td>
                        <Td className="text-terminal-text font-sans">{ev.message}</Td>
                      </Tr>
                    ))
                  )}
                </tbody>
              </Table>
            </div>
          )}
        </section>

        <ConfirmAction
          open={ksConfirm === "activate"}
          tone="danger"
          title="Activate global kill switch?"
          confirmLabel="Activate kill switch"
          cancelLabel="Cancel"
          busy={ksBusy}
          onCancel={() => {
            setKsConfirm(null);
            setKsError(null);
          }}
          onConfirm={() => void toggleKillSwitch(true)}
          body={
            <div className="space-y-2">
              <p>
                This immediately halts new proposals and orders and cancels open orders with
                broker confirmation.
              </p>
              <p className="font-mono text-data text-terminal-muted">
                Reason (audit-logged): {ksReason.trim() || "—"} · State as of {formatIstTime(statusUpdatedMs)}
              </p>
              {ksError && (
                <p role="alert" className="font-semibold text-loss">
                  {ksError}
                </p>
              )}
            </div>
          }
        />

        <ConfirmAction
          open={ksConfirm === "deactivate"}
          tone="live"
          title="Deactivate kill switch and re-arm trading?"
          confirmLabel="Deactivate kill switch"
          cancelLabel="Keep kill switch active"
          busy={ksBusy}
          requireCheckboxLabel="I understand deactivation re-arms live trading guards and new orders can be placed again."
          onCancel={() => {
            setKsConfirm(null);
            setKsTotp("");
            setKsError(null);
          }}
          onConfirm={() => void toggleKillSwitch(false)}
          body={
            <div className="space-y-3">
              <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                Deactivating removes the emergency halt. Only do this after the incident that
                triggered it is resolved.
              </div>
              <p className="font-mono text-data text-terminal-muted">
                Reason (audit-logged): {ksReason.trim() || "—"} · Kill-switch state as of{" "}
                {formatIstTime(lastUpdatedMs)} · Server MFA requirement:{" "}
                {cockpit?.mfa_controls?.kill_switch_deactivate_requires_mfa === undefined
                  ? "Unknown (treating as required)"
                  : killDeactRequiresMfa
                    ? "Fresh TOTP required"
                    : "Not required"}
              </p>
              <div className="space-y-1.5">
                <label htmlFor="ks-totp" className="block font-medium text-terminal-text">
                  6-digit TOTP (fresh MFA step-up{killDeactRequiresMfa ? ", required" : ", optional"})
                </label>
                <input
                  id="ks-totp"
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  pattern="[0-9]*"
                  maxLength={6}
                  value={ksTotp}
                  disabled={ksBusy}
                  aria-invalid={ksError ? true : undefined}
                  onChange={(e) => setKsTotp(e.target.value.replace(/[^\d]/g, "").slice(0, 6))}
                  placeholder="123456"
                  className="terminal-input w-full font-mono min-h-[44px]"
                />
                <p className="text-data text-terminal-muted">
                  The code is verified via the backend MFA step-up endpoint before the kill
                  switch is deactivated. A wrong or expired code leaves the kill switch active.
                </p>
              </div>
              {ksError && (
                <p role="alert" className="font-semibold text-loss">
                  {ksError}
                </p>
              )}
            </div>
          }
        />

        <ConfirmAction
          open={deleteConfirm !== null}
          tone="danger"
          title="Remove this risk-calendar event?"
          confirmLabel="Remove event"
          cancelLabel="Keep event"
          busy={deletingEventId !== null}
          onCancel={() => setDeleteConfirm(null)}
          onConfirm={() => void deleteMarketEvent()}
          body={
            deleteConfirm ? (
              <div className="space-y-2">
                <p>
                  Removing this event takes it out of the risk &amp; AI context immediately.
                  {deleteConfirm.blocksTrades
                    ? " This event currently BLOCKS new trades — removing it lifts that block."
                    : " This event is advisory only."}
                </p>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Event</dt>
                  <dd className="font-semibold text-terminal-text text-right">{deleteConfirm.title}</dd>
                  <dt className="text-terminal-muted">Category / Impact</dt>
                  <dd className="text-right">
                    {deleteConfirm.category} · {deleteConfirm.impact}
                  </dd>
                  <dt className="text-terminal-muted">Blocks trades</dt>
                  <dd className="text-right">{deleteConfirm.blocksTrades ? "YES" : "No"}</dd>
                </dl>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
