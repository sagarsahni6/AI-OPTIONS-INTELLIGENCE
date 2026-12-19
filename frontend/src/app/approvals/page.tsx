"use client";

import React, { memo, useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { CheckCircle2, CheckSquare, Copy, XCircle } from "lucide-react";
import {
  CondorRollPanel,
  RollConfirmFacts,
  getRollAdjustment,
  type ProposalAdjustment,
} from "@/components/approvals/CondorRollPanel";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import {
  Button,
  EmptyState,
  NoticeBanner,
  PageHeader,
  PanelError,
  PayoffRiskStrip,
  SkeletonRows,
  StaleChip,
  StatusPill,
  type NoticeTone,
  type PillTone,
} from "@/components/common/TerminalUI";
import { useKillSwitch, useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken, setStoredTokens } from "@/lib/api";
import { ApprovalsListSchema, RiskStatusSchema, apiRequestParsed } from "@/lib/schemas";
import { formatInr, formatIstTime, orderTypeLabel } from "@/lib/format";
import { useNow, usePolling } from "@/lib/polling";
import {
  describeActionFailure,
  describeLiveOrderResult,
  isOutcomeUnknownError,
  type LiveOrderResult,
} from "@/lib/outcomes";
import { IconButton } from "@/components/common/ui";

interface ProposalLeg {
  trading_symbol: string;
  side: string;
  quantity: number;
  price: string;
}

interface ProposalRow {
  id: string;
  execution_mode: string;
  underlying_name: string;
  trading_symbol: string;
  expiry_date: string;
  strike_price: string;
  option_type: string;
  side: string;
  quantity: number;
  order_type: string;
  proposed_entry_price: string;
  stop_loss_price: string;
  target_price: string;
  max_loss_inr: string;
  estimated_margin_inr: string;
  margin_is_estimated: boolean;
  estimated_charges_inr: string;
  reward_to_risk: string;
  legs_payload?: ProposalLeg[];
  is_multi_leg?: boolean;
  expires_at: string;
  binding_hash: string;
  status: string;
  mobile_review?: {
    max_loss_inr: string;
    max_profit_inr: string | null;
    net_expectancy_inr: string | null;
    expectancy_to_max_loss_ratio: number | null;
    breakevens: string[];
    payoff_preview: Array<{ spot: number; pnl_inr: number }>;
    requires_mfa_step_up: boolean;
  };
  /** Structured condor-roll block (C4); absent on ordinary proposals. */
  adjustment?: ProposalAdjustment | null;
  analysis_snapshot: {
    strategy_code?: string;
    holding_mode?: string;
    product_type?: string;
    explanation?: string;
    contradictory_evidence?: string[];
    validation_status?: string;
    adjustment?: ProposalAdjustment | null;
    adjustment_rule?: string;
    source_basket_id?: string;
    trigger_reason?: string;
  };
}

interface RiskStatusSummary {
  kill_switch_active: boolean;
  daily_lockout_triggered: boolean;
  weekly_lockout_triggered: boolean;
}

type DecisionAction = "approve" | "reject" | "live";

interface LtpQuote {
  ltp: number;
  /** Quote timestamp (payload quote_ts_utc when parseable, else receipt time). */
  atMs: number;
}

/** Live execution needs a quote no older than this (H6). */
const LTP_MAX_AGE_MS = 30_000;

function quoteAgeMs(quote: LtpQuote | undefined, nowMs: number): number | null {
  if (!quote) return null;
  return Math.max(0, nowMs - quote.atMs);
}

function quoteIsStale(quote: LtpQuote | undefined, nowMs: number): boolean {
  const age = quoteAgeMs(quote, nowMs);
  return age === null || age > LTP_MAX_AGE_MS;
}

function num(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function statusTone(status: string): PillTone {
  if (status === "PROPOSED") return "info";
  if (status === "APPROVED") return "profit";
  if (status === "REJECTED") return "loss";
  if (status === "EXPIRED") return "neutral";
  return "neutral";
}

function modeKind(executionMode: string): "live" | "paper" | "unknown" {
  const m = (executionMode || "").toUpperCase();
  if (m.includes("LIVE")) return "live";
  if (m.includes("PAPER")) return "paper";
  return "unknown";
}

function formatExpiryIst(expiresAt: string): string {
  const ms = new Date(expiresAt).getTime();
  if (!Number.isFinite(ms)) return "Unavailable";
  return formatIstTime(ms);
}

/**
 * Isolated TTL leaf (L1): its own 1s clock re-renders only this badge.
 * Reports the expiry crossing once via onExpire so the card can disable
 * its decision buttons without a page-level 1s re-render.
 */
function TtlBadge({
  expiresAt,
  onExpire,
}: {
  expiresAt: string;
  onExpire: () => void;
}) {
  const now = useNow(1000);
  const expiresMs = new Date(expiresAt).getTime();
  const ttlSec =
    now !== null && Number.isFinite(expiresMs) ? Math.floor((expiresMs - now) / 1000) : null;
  const expired = ttlSec !== null && ttlSec <= 0;
  const firedRef = useRef(false);

  useEffect(() => {
    if (expired && !firedRef.current) {
      firedRef.current = true;
      onExpire();
    }
    if (!expired) firedRef.current = false;
  }, [expired, onExpire]);

  if (ttlSec === null) {
    return <StatusPill tone="warn">Expires {formatExpiryIst(expiresAt)}</StatusPill>;
  }
  if (expired) {
    return <StatusPill tone="loss">EXPIRED {formatExpiryIst(expiresAt)}</StatusPill>;
  }
  return (
    <StatusPill tone={ttlSec <= 15 ? "loss" : "warn"}>
      Expires {formatExpiryIst(expiresAt)} (in {ttlSec}s)
    </StatusPill>
  );
}

/** MFA countdown leaf: "MFA valid for 4:32" ticking without page re-renders (H8). */
function MfaCountdown({ expiresAtMs }: { expiresAtMs: number | null }) {
  const now = useNow(1000);
  if (expiresAtMs === null) {
    return <span>Enter the 6-digit TOTP before approving or rejecting any proposal.</span>;
  }
  if (now === null) {
    return <span>MFA verified (until {formatIstTime(expiresAtMs)})</span>;
  }
  const remainSec = Math.floor((expiresAtMs - now) / 1000);
  if (remainSec <= 0) {
    return <span className="font-semibold text-loss">MFA expired — verify again to enable decisions.</span>;
  }
  const mm = Math.floor(remainSec / 60);
  const ss = String(remainSec % 60).padStart(2, "0");
  return (
    <span className="font-semibold text-profit">
      MFA valid for {mm}:{ss} (until {formatIstTime(expiresAtMs)})
    </span>
  );
}

function HashCell({ hash }: { hash: string }) {
  const [expanded, setExpanded] = useState(false);
  const [copied, setCopied] = useState(false);
  const copy = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(hash);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setExpanded(true);
    }
  }, [hash]);

  return (
    <div className="text-data font-mono text-terminal-muted space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        <span>
          Binding hash:{" "}
          <span className="text-terminal-secondary">
            {expanded ? "" : `${hash.slice(0, 16)}…`}
          </span>
        </span>
        <IconButton label="Copy full binding hash" variant="outline" onClick={() => void copy()}>
          <Copy className="w-3 h-3" aria-hidden="true" />
          {copied ? "Copied" : "Copy"}
        </IconButton>
        <Button variant="outline" className="font-sans text-data" aria-expanded={expanded} onClick={() => setExpanded((v) => !v)}>
          {expanded ? "Hide full hash" : "Show full hash"}
        </Button>
      </div>
      {expanded && <p className="break-all text-terminal-secondary">{hash}</p>}
    </div>
  );
}

function ValidationPill({ raw }: { raw?: string }) {
  const v = raw?.trim();
  if (!v) {
    return <StatusPill tone="warn">VALIDATION: UNKNOWN</StatusPill>;
  }
  const upper = v.toUpperCase();
  const tone: PillTone = upper.includes("VERIFIED") || upper.includes("PASS")
    ? "profit"
    : upper.includes("FAIL") || upper.includes("REJECT") || upper.includes("BLOCK")
      ? "loss"
      : "info";
  return <StatusPill tone={tone}>Validation: {v}</StatusPill>;
}

function LtpDriftLine({ proposal, quote }: { proposal: ProposalRow; quote?: LtpQuote }) {
  const now = useNow(1000);
  const entry = num(proposal.proposed_entry_price);
  if (!quote || entry === null || entry === 0) {
    return (
      <span>
        LTP: <span className="font-semibold text-warn">Unavailable</span>
        <span className="text-terminal-muted"> — entry drift cannot be verified</span>
      </span>
    );
  }
  const driftPct = ((quote.ltp - entry) / entry) * 100;
  const drifted = Math.abs(driftPct) > 3;
  const ageMs = now === null ? 0 : (quoteAgeMs(quote, now) ?? 0);
  const stale = ageMs > LTP_MAX_AGE_MS;
  const ageLabel = ageMs < 1000 ? "just now" : `${Math.floor(ageMs / 1000)}s old`;
  return (
    <span>
      LTP: <span className="font-semibold text-terminal-text">{formatInr(quote.ltp)}</span>{" "}
      <span className={drifted || stale ? "font-semibold text-warn" : "text-terminal-muted"}>
        (drift {driftPct >= 0 ? "+" : ""}
        {driftPct.toFixed(2)}% vs entry{drifted ? " — re-check levels" : ""} · quote {ageLabel}
        {stale ? " — STALE, live execution blocked until a fresh quote loads" : ""})
      </span>
    </span>
  );
}

interface ProposalCardProps {
  proposal: ProposalRow;
  focused: boolean;
  isSample: boolean;
  ltpQuote?: LtpQuote;
  mfaActive: boolean;
  killSwitchActive: boolean;
  /** Kill-switch/risk state could not be verified — live stays blocked (M2). */
  riskStateUnknown: boolean;
  pendingAction: DecisionAction | null;
  anyDecisionBusy: boolean;
  onApproveOnly: (p: ProposalRow) => void;
  onExecuteLive: (p: ProposalRow) => void;
  onReject: (p: ProposalRow) => void;
}

const ProposalCard = memo(function ProposalCard({
  proposal: p,
  focused,
  isSample,
  ltpQuote,
  mfaActive,
  killSwitchActive,
  riskStateUnknown,
  pendingAction,
  anyDecisionBusy,
  onApproveOnly,
  onExecuteLive,
  onReject,
}: ProposalCardProps) {
  const [expired, setExpired] = useState(false);
  const onExpire = useCallback(() => setExpired(true), []);
  const contra = p.analysis_snapshot?.contradictory_evidence ?? [];
  const roll = getRollAdjustment(p);
  const kind = modeKind(p.execution_mode);
  const mfaRequired = p.mobile_review ? p.mobile_review.requires_mfa_step_up : true;
  const isPendingHere = pendingAction !== null;

  const quoteStale = quoteIsStale(ltpQuote, Date.now());

  const disabledReason = expired
    ? "EXPIRED — refreshing. Decisions are disabled for this proposal."
    : killSwitchActive
      ? "Kill switch is active — live execution blocked. Approve-only and reject remain available."
      : riskStateUnknown
        ? "Risk/kill-switch state is unverified — live execution is blocked until it loads. Approve-only and reject remain available."
        : isSample
          ? "SAMPLE proposal — live execution is disabled for demo proposals."
          : quoteStale
            ? "LTP quote is stale or unavailable — live execution is blocked until a fresh quote loads (refreshes every 8s)."
            : mfaRequired && !mfaActive
              ? "Verify MFA above to enable decisions for this proposal."
              : anyDecisionBusy && !isPendingHere
                ? "Another decision is in flight — wait for it to finish."
                : null;

  const baseDisabled = expired || anyDecisionBusy || (mfaRequired && !mfaActive);
  const liveDisabled =
    baseDisabled || killSwitchActive || riskStateUnknown || isSample || quoteStale;

  const breakevens = (p.mobile_review?.breakevens ?? [])
    .map((b) => num(b))
    .filter((b): b is number => b !== null);
  const shocks = (p.mobile_review?.payoff_preview ?? []).slice(0, 5).map((pt) => ({
    label: `Spot ${pt.spot}`,
    pnlInr: pt.pnl_inr,
  }));

  return (
    <article
      className={`terminal-card overflow-hidden ${focused ? "ring-2 ring-info" : ""}`}
      aria-label={`Proposal ${p.trading_symbol}`}
    >
      {/* Mode ribbon (H10): never muted text — a full-width strip per card. */}
      <div
        className={`px-4 py-2 text-xs font-bold tracking-wide ${
          kind === "live"
            ? "bg-live-bg text-live border-b border-live-border"
            : kind === "paper"
              ? "bg-paper-bg text-paper border-b border-paper-border"
              : "bg-warn-bg text-warn border-b border-warn-border"
        }`}
      >
        {kind === "live"
          ? "LIVE — executing places a real-money broker order"
          : kind === "paper"
            ? "PAPER — simulated proposal, no real order"
            : `MODE: ${p.execution_mode || "UNKNOWN"} — verify before acting`}
        {isSample && <span className="ml-2 rounded border border-current px-1.5 py-0.5 text-meta">SAMPLE</span>}
      </div>

      <div className="p-4 space-y-3">
        <div className="flex items-start justify-between gap-2">
          <div>
            <h3
              id={`proposal-heading-${p.id}`}
              tabIndex={-1}
              className="text-sm font-mono font-semibold text-terminal-text flex flex-wrap items-center gap-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-info-solid"
            >
              <StatusPill tone={p.side === "BUY" ? "profit" : "loss"}>{p.side}</StatusPill>
              <span>
                {p.quantity} × {p.trading_symbol}
              </span>
              {roll.isRoll && <StatusPill tone="warn">CONDOR ROLL</StatusPill>}
              {isSample && <StatusPill tone="warn">SAMPLE — demo proposal</StatusPill>}
            </h3>
            <div className="text-data font-mono text-terminal-muted mt-1 flex flex-wrap items-center gap-1.5">
              <span>
                {p.underlying_name} · Exp {p.expiry_date} · Strike {p.strike_price} {p.option_type} ·{" "}
                {p.order_type}
              </span>
              {p.analysis_snapshot?.holding_mode && (
                <StatusPill tone="info">
                  {p.analysis_snapshot.holding_mode}
                  {p.analysis_snapshot.product_type ? ` · ${p.analysis_snapshot.product_type}` : ""}
                </StatusPill>
              )}
              {p.status === "PROPOSED" && <TtlBadge expiresAt={p.expires_at} onExpire={onExpire} />}
            </div>
          </div>
          <StatusPill tone={statusTone(p.status)}>{p.status}</StatusPill>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 rounded-md bg-terminal-bg border border-terminal-border p-2.5 text-xs font-mono tabular-nums text-terminal-secondary">
          <div>
            <span className="text-terminal-muted">Entry: </span>
            <span className="font-semibold text-terminal-text">{formatInr(p.proposed_entry_price)}</span>
          </div>
          <div>
            <span className="text-terminal-muted">SL: </span>
            <span className="font-semibold text-loss">{formatInr(p.stop_loss_price)}</span>
          </div>
          <div>
            <span className="text-terminal-muted">Target: </span>
            <span className="font-semibold text-profit">{formatInr(p.target_price)}</span>
          </div>
          <div>R:R: {p.reward_to_risk}</div>
          <div>
            Max Loss: <span className="font-semibold text-loss">{formatInr(p.max_loss_inr)}</span>
          </div>
          <div>
            Margin: {formatInr(p.estimated_margin_inr)}{" "}
            {p.margin_is_estimated && <span className="text-warn font-semibold">(EST)</span>}
          </div>
          <div>Charges: {formatInr(p.estimated_charges_inr)}</div>
          <div>
            <ValidationPill raw={p.analysis_snapshot?.validation_status} />
          </div>
          <div className="col-span-2 sm:col-span-4">
            <LtpDriftLine proposal={p} quote={ltpQuote} />
          </div>
        </div>

        <CondorRollPanel proposal={p} />

        {p.mobile_review && (
          <div className="space-y-2">
            <PayoffRiskStrip
              maxLossInr={num(p.mobile_review.max_loss_inr)}
              maxGainInr={num(p.mobile_review.max_profit_inr)}
              breakevens={breakevens.length > 0 ? breakevens : undefined}
              marginInr={num(p.estimated_margin_inr)}
              shocks={shocks.length > 0 ? shocks : undefined}
            />
            <div className="text-data font-mono text-terminal-secondary">
              {p.mobile_review.net_expectancy_inr === null ? (
                <>Net expectancy <span className="font-semibold">Unavailable</span> (no measured EV for this proposal)</>
              ) : (
                <>
                  Net expectancy{" "}
                  <span className={Number(p.mobile_review.net_expectancy_inr) >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
                    {formatInr(p.mobile_review.net_expectancy_inr, 2, { signed: true })}
                  </span>{" "}
                  (Exp/MaxLoss {p.mobile_review.expectancy_to_max_loss_ratio}x)
                </>
              )}
              {p.mobile_review.max_profit_inr === null && " · Max profit uncapped"}
            </div>
          </div>
        )}

        {p.legs_payload && p.legs_payload.length > 0 && (
          <div className="space-y-1 text-data font-mono">
            <div className="text-terminal-muted uppercase font-semibold">
              Order Legs ({p.legs_payload.length})
            </div>
            <div className="grid gap-1">
              {p.legs_payload.map((leg, i) => (
                <div
                  key={`${leg.trading_symbol}-${i}`}
                  className="flex justify-between rounded border border-terminal-border bg-terminal-bg px-2 py-1"
                >
                  <span>
                    <strong className={leg.side === "BUY" ? "text-profit" : "text-loss"}>{leg.side}</strong>{" "}
                    {leg.quantity} × {leg.trading_symbol}
                  </span>
                  <span>{formatInr(leg.price)}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {p.analysis_snapshot?.explanation && (
          <div className="text-xs text-terminal-secondary bg-terminal-bg border border-terminal-border rounded-md p-2.5">
            <span className="font-semibold text-terminal-text">AI Explanation: </span>
            {p.analysis_snapshot.explanation}
          </div>
        )}

        {contra.length > 0 && (
          <div className="text-data text-warn bg-warn-bg border border-warn-border rounded-md p-2">
            <span className="font-semibold">Contradictory Evidence: </span>
            {contra.join(" | ")}
          </div>
        )}

        <HashCell hash={p.binding_hash} />

        {p.status === "PROPOSED" && (
          <div className="space-y-1.5 pt-1">
            <div className="flex flex-wrap gap-2">
              <Button
                variant="primary"
                busy={pendingAction === "approve"}
                busyLabel="Working…"
                disabled={baseDisabled}
                onClick={() => onApproveOnly(p)}
                className="flex-1"
              >
                <CheckCircle2 className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Approve only (no order)</span>
              </Button>
              <Button
                variant="live"
                busy={pendingAction === "live"}
                busyLabel="Working…"
                disabled={liveDisabled}
                onClick={() => onExecuteLive(p)}
              >
                Approve &amp; Execute Live
              </Button>
              <Button
                variant="outline"
                busy={pendingAction === "reject"}
                busyLabel="Working…"
                disabled={baseDisabled}
                onClick={() => onReject(p)}
              >
                <XCircle className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Reject</span>
              </Button>
            </div>
            {disabledReason && (
              <div className="text-data font-mono font-semibold text-warn" role="status">
                {disabledReason}
              </div>
            )}
            <p className="text-data text-terminal-muted">
              “Approve only” records approval without trading. “Approve &amp; Execute Live” asks
              for one more confirmation, then places the real order.
            </p>
          </div>
        )}
      </div>
    </article>
  );
});

/**
 * TTL leaf for the live-confirm dialog (A3): owns the 1s clock so the
 * dialog's fact list does not re-render every second. Fires onExpire once
 * when the TTL crosses zero (unless a submit is in flight).
 */
function ConfirmTtlText({
  expiresAt,
  busy,
  onExpire,
}: {
  expiresAt: string;
  busy: boolean;
  onExpire: () => void;
}) {
  const now = useNow(1000);
  const ttlSec = now === null ? null : Math.floor((new Date(expiresAt).getTime() - now) / 1000);
  const firedRef = useRef(false);

  useEffect(() => {
    if (ttlSec !== null && ttlSec <= 0 && !busy && !firedRef.current) {
      firedRef.current = true;
      onExpire();
    }
  }, [ttlSec, busy, onExpire]);

  return (
    <>
      {formatExpiryIst(expiresAt)}
      {ttlSec !== null ? ` (in ${Math.max(0, ttlSec)}s)` : ""}
    </>
  );
}

/** Live-confirm body; static facts — the expiry clock lives in ConfirmTtlText. */
function LiveConfirmBody({
  proposal,
  ltpQuote,
  mfaActive,
  killSwitchActive,
  riskStateUnknown,
  busy,
  onExpire,
}: {
  proposal: ProposalRow;
  ltpQuote?: LtpQuote;
  mfaActive: boolean;
  killSwitchActive: boolean;
  riskStateUnknown: boolean;
  busy: boolean;
  onExpire: () => void;
}) {
  return (
    <div className="space-y-3">
      <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
        LIVE — this approves the proposal AND places a real-money broker order. Closing this
        dialog afterwards cannot undo a filled order.
      </div>
      <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
        <dt className="text-terminal-muted">Symbol</dt>
        <dd className="font-semibold text-terminal-text text-right">{proposal.trading_symbol}</dd>
        <dt className="text-terminal-muted">Side / Qty</dt>
        <dd className="font-semibold text-terminal-text text-right">
          {proposal.side} {proposal.quantity} × {orderTypeLabel(proposal.order_type)}
        </dd>
        <dt className="text-terminal-muted">Entry</dt>
        <dd className="text-right">{formatInr(proposal.proposed_entry_price)}</dd>
        <dt className="text-terminal-muted">LTP / drift</dt>
        <dd className="text-right">
          <LtpDriftLine proposal={proposal} quote={ltpQuote} />
        </dd>
        <dt className="text-terminal-muted">Stop loss</dt>
        <dd className="text-right text-loss">{formatInr(proposal.stop_loss_price)}</dd>
        <dt className="text-terminal-muted">Target</dt>
        <dd className="text-right text-profit">{formatInr(proposal.target_price)}</dd>
        <dt className="text-terminal-muted">Reward : Risk</dt>
        <dd className="text-right">{proposal.reward_to_risk}</dd>
        <dt className="text-terminal-muted">Max loss</dt>
        <dd className="font-semibold text-loss text-right">{formatInr(proposal.max_loss_inr)}</dd>
        <dt className="text-terminal-muted">Margin</dt>
        <dd className="text-right">
          {formatInr(proposal.estimated_margin_inr)}
          {proposal.margin_is_estimated ? " (EST)" : ""}
        </dd>
        <dt className="text-terminal-muted">Est. charges</dt>
        <dd className="text-right">{formatInr(proposal.estimated_charges_inr)}</dd>
        <dt className="text-terminal-muted">Validation</dt>
        <dd className="text-right">
          <ValidationPill raw={proposal.analysis_snapshot?.validation_status} />
        </dd>
        <dt className="text-terminal-muted">Mode</dt>
        <dd className="font-bold text-live text-right">LIVE</dd>
        <dt className="text-terminal-muted">MFA</dt>
        <dd className={`text-right font-semibold ${mfaActive ? "text-profit" : "text-loss"}`}>
          {mfaActive ? "Active" : "Not active — server will reject"}
        </dd>
        <dt className="text-terminal-muted">Kill switch</dt>
        <dd className={`text-right font-semibold ${killSwitchActive || riskStateUnknown ? "text-loss" : "text-terminal-text"}`}>
          {killSwitchActive ? "ACTIVE" : riskStateUnknown ? "UNVERIFIED — execution blocked" : "Inactive"}
        </dd>
        <dt className="text-terminal-muted">Expires</dt>
        <dd className="text-right">
          <ConfirmTtlText expiresAt={proposal.expires_at} busy={busy} onExpire={onExpire} />
        </dd>
      </dl>
      <RollConfirmFacts proposal={proposal} />
      {proposal.legs_payload && proposal.legs_payload.length > 0 && (
        <div className="space-y-1 font-mono text-data">
          <div className="text-terminal-muted uppercase font-semibold">
            Legs ({proposal.legs_payload.length})
          </div>
          {proposal.legs_payload.map((leg, i) => (
            <div
              key={`${leg.trading_symbol}-${i}`}
              className="flex justify-between rounded border border-terminal-border bg-terminal-bg px-2 py-1"
            >
              <span>
                <strong className={leg.side === "BUY" ? "text-profit" : "text-loss"}>{leg.side}</strong>{" "}
                {leg.quantity} × {leg.trading_symbol}
              </span>
              <span>{formatInr(leg.price)}</span>
            </div>
          ))}
        </div>
      )}
      <p>
        “Approve only (no order)” records approval without trading. This button goes further and
        submits the live order immediately, with a stable idempotency key so a retry cannot
        double-submit.
      </p>
    </div>
  );
}

const SAMPLE_STORAGE_KEY = "aioi_sample_proposals";

function loadSampleIds(): Set<string> {
  if (typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(SAMPLE_STORAGE_KEY);
    if (!raw) return new Set();
    const parsed = JSON.parse(raw) as Record<string, number>;
    const now = Date.now();
    return new Set(
      Object.entries(parsed)
        .filter(([, expiresAtMs]) => typeof expiresAtMs === "number" && expiresAtMs > now)
        .map(([id]) => id)
    );
  } catch {
    return new Set();
  }
}

function persistSampleId(id: string, ttlSeconds: number): void {
  if (typeof window === "undefined") return;
  try {
    const raw = window.localStorage.getItem(SAMPLE_STORAGE_KEY);
    const parsed = (raw ? JSON.parse(raw) : {}) as Record<string, number>;
    const now = Date.now();
    for (const [k, v] of Object.entries(parsed)) {
      if (typeof v !== "number" || v <= now) delete parsed[k];
    }
    parsed[id] = now + ttlSeconds * 1000;
    window.localStorage.setItem(SAMPLE_STORAGE_KEY, JSON.stringify(parsed));
  } catch {
    // Storage unavailable: the in-memory label still applies this session.
  }
}

export default function ApprovalsPage() {
  const { activeProvenance } = useTerminal();
  const killSwitch = useKillSwitch();
  const [proposals, setProposals] = useState<ProposalRow[]>([]);
  const [riskStatus, setRiskStatus] = useState<RiskStatusSummary | null>(null);
  const [riskStatusError, setRiskStatusError] = useState<string | null>(null);
  const [ltpBySymbol, setLtpBySymbol] = useState<Record<string, LtpQuote>>({});
  const [totpCode, setTotpCode] = useState("");
  const [mfaBusy, setMfaBusy] = useState(false);
  const [mfaExpiresAtMs, setMfaExpiresAtMs] = useState<number | null>(null);
  const [mfaActive, setMfaActive] = useState(false);
  const [focusProposalId, setFocusProposalId] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [pendingDecision, setPendingDecision] = useState<{
    id: string;
    action: DecisionAction;
  } | null>(null);
  const [decisionConfirm, setDecisionConfirm] = useState<{
    proposal: ProposalRow;
    action: "approve" | "reject";
  } | null>(null);
  const [liveConfirmProposal, setLiveConfirmProposal] = useState<ProposalRow | null>(null);
  const [lastUpdatedMs, setLastUpdatedMs] = useState<number | null>(null);
  const [sampleIds, setSampleIds] = useState<Set<string>>(() => loadSampleIds());
  const [sampleBusy, setSampleBusy] = useState(false);
  const pendingRef = useRef<{ id: string; action: DecisionAction } | null>(null);

  const showNotice = useCallback((text: string, tone: NoticeTone = "info") => {
    setNotice(text);
    setNoticeTone(tone);
  }, []);

  // Flip MFA to inactive exactly at expiry without a page-level 1s clock.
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

  const refresh = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setLoadError("Sign in to review and approve trade proposals.");
      setLoading(false);
      return;
    }
    try {
      const [list, rStatus] = await Promise.all([
        apiRequestParsed<ProposalRow[]>("/approvals", ApprovalsListSchema),
        apiRequestParsed<RiskStatusSummary>("/risk/status", RiskStatusSchema).then(
          (v) => ({ ok: true as const, v }),
          (e: unknown) => ({
            ok: false as const,
            message: e instanceof Error ? e.message : "Risk status unavailable",
          })
        ),
      ]);
      setProposals(list);
      if (rStatus.ok) {
        setRiskStatus(rStatus.v);
        setRiskStatusError(null);
      } else {
        setRiskStatusError(rStatus.message);
      }
      setLoadError(null);
      setLastUpdatedMs(Date.now());

      // LTP drift quotes for actionable proposals (H9). Failures stay
      // "Unavailable" on the card — never a fabricated drift.
      const symbols = Array.from(
        new Set(list.filter((p) => p.status === "PROPOSED").map((p) => p.trading_symbol))
      ).slice(0, 12);
      if (symbols.length > 0) {
        const quotes = await Promise.allSettled(
          symbols.map((sym) =>
            apiRequest<{ ltp?: number | string; quote_ts_utc?: string | null }>(
              `/market/quotes?symbol=${encodeURIComponent(sym)}`
            )
          )
        );
        const next: Record<string, LtpQuote> = {};
        quotes.forEach((q, i) => {
          if (q.status === "fulfilled") {
            const ltp = num(q.value.ltp);
            if (ltp !== null && ltp > 0) {
              // Age from the quote's own timestamp, not receipt time, so a
              // stale broker quote cannot masquerade as fresh (H6).
              const quoteTsMs = q.value.quote_ts_utc
                ? new Date(q.value.quote_ts_utc).getTime()
                : NaN;
              next[symbols[i]] = {
                ltp,
                atMs: Number.isFinite(quoteTsMs) ? quoteTsMs : Date.now(),
              };
            }
          }
        });
        if (Object.keys(next).length > 0) {
          setLtpBySymbol((prev) => ({ ...prev, ...next }));
        }
      }
    } catch (e) {
      setLoadError(e instanceof Error ? e.message : "Failed to load proposals");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (typeof window !== "undefined") {
      const pid = new URLSearchParams(window.location.search).get("proposal_id");
      if (pid) setFocusProposalId(pid);
    }
  }, []);

  usePolling(refresh, 8000);

  async function submitMfaStepUp(e: React.FormEvent) {
    e.preventDefault();
    if (mfaBusy) return;
    setMfaBusy(true);
    setNotice(null);
    try {
      const res = await apiRequest<{
        verified?: boolean;
        access_token?: string;
        mfa_verified_at?: string;
        expires_in_seconds?: number;
      }>("/auth/mfa/step-up", {
        method: "POST",
        body: JSON.stringify({ code: totpCode.trim() }),
      });
      if (res.access_token && typeof window !== "undefined") {
        const refTok = window.localStorage.getItem("aioi_refresh_token") || "";
        setStoredTokens(res.access_token, refTok, false);
      }
      const ttlSec = res.expires_in_seconds && res.expires_in_seconds > 0 ? res.expires_in_seconds : 300;
      const verifiedMs = res.mfa_verified_at ? new Date(res.mfa_verified_at).getTime() : NaN;
      const baseMs = Number.isFinite(verifiedMs) ? verifiedMs : Date.now();
      setMfaExpiresAtMs(baseMs + ttlSec * 1000);
      setTotpCode("");
      showNotice(`MFA step-up verified. Decisions are enabled for the next ${Math.round(ttlSec / 60)} minutes.`, "success");
    } catch (err) {
      showNotice(err instanceof Error ? err.message : "MFA step-up failed — verify the 6-digit TOTP", "error");
    } finally {
      setMfaBusy(false);
    }
  }

  async function createSampleProposal() {
    if (sampleBusy) return;
    setSampleBusy(true);
    setNotice(null);
    try {
      const chain = await apiRequest<{
        strikes: Array<{
          is_atm: boolean;
          CE?: { trading_symbol: string; ltp: string; ask_price: string | null };
        }>;
      }>("/market/options/chain?underlying=NIFTY");
      const atm = chain.strikes.find((s) => s.is_atm);
      const sym = atm?.CE?.trading_symbol;
      const entry = Number(atm?.CE?.ask_price || atm?.CE?.ltp);
      if (!sym) throw new Error("No option contract found");
      if (!Number.isFinite(entry) || entry <= 0) {
        throw new Error(
          "No live ask/LTP for the ATM contract right now — sample not created rather than inventing an entry price."
        );
      }
      const stopOffset = entry > 3 ? 2.0 : Math.max(0.15, entry * 0.4);
      const slPrice = Math.max(0.05, Math.round((entry - stopOffset) * 20) / 20);
      const tgtPrice = Math.round((entry + Math.max(5.0, stopOffset * 2.5)) * 20) / 20;
      const created = await apiRequest<{ id?: string }>("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: sym,
          strategy_code: "LONG_CALL_MOMENTUM",
          side: "BUY",
          order_type: "LIMIT",
          stop_loss_price: slPrice.toFixed(2),
          target_price: tgtPrice.toFixed(2),
          ttl_seconds: 120,
        }),
      });
      if (created?.id) {
        persistSampleId(created.id as string, 120);
        setSampleIds((prev) => new Set(prev).add(created.id as string));
      }
      showNotice(
        "SAMPLE proposal generated for demo review. It stays labelled SAMPLE (even after reload) and live execution is disabled for it.",
        "warning"
      );
      await refresh();
    } catch (e) {
      showNotice(e instanceof Error ? e.message : "Could not generate sample proposal", "error");
      void refresh();
    } finally {
      setSampleBusy(false);
    }
  }

  // After a decision dialog closes, return focus to the proposal card
  // heading so keyboard users keep their place in the list instead of
  // being dropped at the top of the page (D4 walkthrough).
  const focusProposalCard = useCallback((id: string) => {
    requestAnimationFrame(() => {
      document.getElementById(`proposal-heading-${id}`)?.focus();
    });
  }, []);

  const handleDecision = useCallback(
    async (proposal: ProposalRow, action: "approve" | "reject") => {
      if (pendingRef.current) return;
      const pending = { id: proposal.id, action } as const;
      pendingRef.current = pending;
      setPendingDecision(pending);
      setNotice(null);
      try {
        await apiRequest(`/approvals/${proposal.id}/${action}`, {
          method: "POST",
          body: JSON.stringify({ reason: `User ${action}d via Terminal UI after confirmation` }),
        });
        setDecisionConfirm(null);
        focusProposalCard(proposal.id);
        showNotice(
          action === "approve"
            ? `Proposal approved only for ${proposal.trading_symbol} — no order was placed.`
            : `Proposal rejected for ${proposal.trading_symbol}. No order was placed.`,
          "success"
        );
        await refresh();
      } catch (e) {
        const label = action === "approve" ? "Approval" : "Rejection";
        if (isOutcomeUnknownError(e)) {
          showNotice(
            `${label} outcome unknown for ${proposal.trading_symbol} — the request did not complete (${
              e instanceof Error ? e.message : "Action failed"
            }). The decision may already be recorded; the refreshed list below shows the true state. ${label === "Approval" ? "Approve-only places no order either way." : "Rejecting places no order either way."}`,
            "warning"
          );
          setDecisionConfirm(null);
          await refresh();
        } else {
          showNotice(
            `${label} failed for ${proposal.trading_symbol} — the server refused it and no order was placed: ${
              e instanceof Error ? e.message : "Action failed"
            }`,
            "error"
          );
        }
      } finally {
        pendingRef.current = null;
        setPendingDecision(null);
      }
    },
    [refresh, showNotice, focusProposalCard]
  );

  const approveAndExecuteLive = useCallback(
    async (proposal: ProposalRow) => {
      if (pendingRef.current) return;
      // Confirm-time re-checks: the dialog may have sat open while the
      // quote aged out or risk state went stale (H6/M2/M6).
      if (sampleIds.has(proposal.id)) {
        showNotice(
          `Live execution is disabled for SAMPLE proposal ${proposal.trading_symbol}. No order was placed.`,
          "warning"
        );
        setLiveConfirmProposal(null);
        return;
      }
      if (riskStatus === null || riskStatusError !== null) {
        showNotice(
          `Live execution blocked for ${proposal.trading_symbol}: kill-switch/risk state is unverified. No order was placed — wait for risk status to load, then retry.`,
          "warning"
        );
        setLiveConfirmProposal(null);
        return;
      }
      if (quoteIsStale(ltpBySymbol[proposal.trading_symbol], Date.now())) {
        showNotice(
          `Live execution blocked for ${proposal.trading_symbol}: the LTP quote is stale or unavailable, so entry drift cannot be verified. No order was placed — wait for the next refresh, then retry.`,
          "warning"
        );
        setLiveConfirmProposal(null);
        return;
      }
      const pending = { id: proposal.id, action: "live" } as const;
      pendingRef.current = pending;
      setPendingDecision(pending);
      setNotice(null);
      try {
        const approval = await apiRequest<{ approval_id: string; proposal_id: string }>(
          `/approvals/${proposal.id}/approve`,
          {
            method: "POST",
            body: JSON.stringify({ reason: "Approved + Live Execute confirmed via Terminal UI dialog" }),
          }
        );
        try {
          const order = await apiRequest<LiveOrderResult>("/trading/orders", {
            method: "POST",
            body: JSON.stringify({
              proposal_id: approval.proposal_id,
              approval_id: approval.approval_id,
              // Stable per proposal+approval so a retry/double-submit cannot
              // create a second live order for the same approval.
              idempotency_key: `ui-live-${proposal.id}-${approval.approval_id}`,
            }),
          });
          // A 200 can still be REJECTED / UNCERTAIN_RECONCILE / aborted —
          // branch on the backend status, never assume "placed" (C1).
          const outcome = describeLiveOrderResult(order, proposal.trading_symbol);
          showNotice(outcome.message, outcome.tone);
        } catch (liveErr) {
          const outcome = describeActionFailure(liveErr, {
            actionLabel: "Live order",
            symbol: proposal.trading_symbol,
            verifyHint:
              "check the Order Book and run reconciliation there before any retry. The proposal approval itself was recorded.",
            fallback: "Live execution unavailable",
          });
          showNotice(
            outcome.needsReconcile
              ? `Proposal approved. ${outcome.message}`
              : `Proposal approved, but ${outcome.message.charAt(0).toLowerCase()}${outcome.message.slice(1)}`,
            outcome.tone
          );
        }
        setLiveConfirmProposal(null);
        focusProposalCard(proposal.id);
        await refresh();
      } catch (e) {
        if (isOutcomeUnknownError(e)) {
          showNotice(
            `Approval outcome unknown for ${proposal.trading_symbol} — the request did not complete (${
              e instanceof Error ? e.message : "Approval failed"
            }). No live order was submitted by this attempt (execution only starts after approval returns), but the approval itself may be recorded — the refreshed list shows the true state.`,
            "warning"
          );
          setLiveConfirmProposal(null);
          await refresh();
        } else {
          showNotice(
            `Approval failed for ${proposal.trading_symbol} — the server refused it and no order was placed: ${
              e instanceof Error ? e.message : "Approval failed"
            }`,
            "error"
          );
        }
      } finally {
        pendingRef.current = null;
        setPendingDecision(null);
      }
    },
    [refresh, showNotice, focusProposalCard, sampleIds, riskStatus, riskStatusError, ltpBySymbol]
  );

  const onApproveOnly = useCallback((p: ProposalRow) => {
    setDecisionConfirm({ proposal: p, action: "approve" });
  }, []);
  const onReject = useCallback((p: ProposalRow) => {
    setDecisionConfirm({ proposal: p, action: "reject" });
  }, []);
  const onExecuteLive = useCallback((p: ProposalRow) => {
    setLiveConfirmProposal(p);
  }, []);

  const killActive = killSwitch.active || Boolean(riskStatus?.kill_switch_active);
  // Fail closed: until /risk/status has loaded cleanly, kill-switch state
  // is unverified and live execution stays blocked (M2).
  const riskStateUnknown = riskStatus === null || riskStatusError !== null;
  const lockoutActive = Boolean(riskStatus?.daily_lockout_triggered || riskStatus?.weekly_lockout_triggered);

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Trade Approvals"
          subtitle="Every live/semi-automated trade requires explicit hash-bound confirmation before expiry"
          badge={<ProvenanceBadge label={activeProvenance} />}
          actions={
            <>
              <StaleChip updatedAt={lastUpdatedMs} staleAfterMs={20000} warnAfterMs={10000} />
              <span className="text-data font-mono text-terminal-muted">auto-refresh 8s</span>
              <Button variant="outline" onClick={() => void refresh()}>
                Refresh now
              </Button>
            </>
          }
        />

        {killActive && (
          <NoticeBanner
            tone="error"
            message="Kill switch is ACTIVE: new trade proposals and live order submissions are blocked until it deactivated in the Risk Center."
            action={{ label: "Open Risk Center", href: "/risk" }}
          />
        )}
        {!killActive && lockoutActive && (
          <NoticeBanner
            tone="warning"
            message={`Loss lockout is active (${riskStatus?.daily_lockout_triggered ? "daily" : "weekly"} limit reached). Live execution may be rejected by the risk engine.`}
            action={{ label: "Open Risk Center", href: "/risk" }}
          />
        )}
        {riskStatusError && !killActive && (
          <NoticeBanner
            tone="warning"
            message={`Risk status unavailable (${riskStatusError}). Kill-switch state cannot be verified — treat live execution as unsafe until it loads.`}
          />
        )}

        {notice && (
          <NoticeBanner
            message={notice}
            tone={noticeTone}
            action={
              notice.includes("Order Book")
                ? { label: "Open Order Book", href: "/orders" }
                : undefined
            }
          />
        )}

        <form
          onSubmit={submitMfaStepUp}
          className="terminal-card p-3 flex flex-col sm:flex-row sm:items-center justify-between gap-2.5 text-xs"
        >
          <div className="space-y-0.5">
            <div className="font-semibold text-terminal-text">
              MFA Step-Up Verification (required for Approve &amp; Reject)
            </div>
            <div className="text-data text-terminal-muted font-mono" role="status">
              <MfaCountdown expiresAtMs={mfaExpiresAtMs} />
            </div>
          </div>
          <div className="flex items-center gap-2">
            <label htmlFor="approvals-totp" className="sr-only">
              6-digit TOTP step-up code
            </label>
            <input
              id="approvals-totp"
              type="text"
              inputMode="numeric"
              autoComplete="one-time-code"
              pattern="[0-9]*"
              aria-label="6-digit TOTP step-up code"
              value={totpCode}
              onChange={(e) => setTotpCode(e.target.value.replace(/[^\d]/g, "").slice(0, 6))}
              placeholder="6-digit TOTP"
              maxLength={6}
              className="terminal-input font-mono w-32 min-h-[40px]"
            />
            <Button
              type="submit"
              variant="primary"
              busy={mfaBusy}
              busyLabel="Verifying…"
              disabled={totpCode.length !== 6}
            >
              Verify MFA (5m)
            </Button>
          </div>
        </form>

        {/* Demo scaffolding stays behind a disclosure and its cards are labelled SAMPLE (M23). */}
        <details className="terminal-card p-3 text-xs">
          <summary className="cursor-pointer font-semibold text-terminal-text min-h-[40px] flex items-center">
            Demo tools — sample proposal generator
          </summary>
          <div className="pt-2 space-y-2">
            <p className="text-terminal-muted">
              Generates a LONG_CALL_MOMENTUM sample proposal from the live NIFTY ATM chain so the
              approval flow can be reviewed end-to-end. Generated cards are labelled{" "}
              <strong>SAMPLE</strong>. Do not execute a sample proposal with real money.
            </p>
            <Button variant="outline" busy={sampleBusy} busyLabel="Generating…" onClick={() => void createSampleProposal()}>
              Generate SAMPLE proposal
            </Button>
          </div>
        </details>

        {loading && proposals.length === 0 ? (
          <SkeletonRows rows={4} />
        ) : loadError && proposals.length === 0 ? (
          <PanelError message={loadError} onRetry={() => void refresh()} />
        ) : proposals.length === 0 ? (
          <EmptyState
            icon={CheckSquare}
            title="No trade proposals awaiting confirmation"
            description="Run the AI Market Scanner to queue hash-bound trades for approval, or use demo generator above review flow with a SAMPLE proposal."
            action={
              <Link
                href="/ai-scanner"
                className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid px-3 text-xs font-semibold text-white hover:bg-info-solid-hover"
              >
                Open AI Scanner
              </Link>
            }
          />
        ) : (
          <>
            {loadError && (
              <PanelError
                message={`Refresh failed — showing proposals as of ${formatIstTime(lastUpdatedMs)}. ${loadError}`}
                onRetry={() => void refresh()}
              />
            )}
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
              {proposals.map((p) => (
                <ProposalCard
                  key={p.id}
                  proposal={p}
                  focused={focusProposalId === p.id}
                  isSample={sampleIds.has(p.id)}
                  ltpQuote={ltpBySymbol[p.trading_symbol]}
                  mfaActive={mfaActive}
                  killSwitchActive={killActive}
                  riskStateUnknown={riskStateUnknown}
                  pendingAction={pendingDecision?.id === p.id ? pendingDecision.action : null}
                  anyDecisionBusy={pendingDecision !== null}
                  onApproveOnly={onApproveOnly}
                  onExecuteLive={onExecuteLive}
                  onReject={onReject}
                />
              ))}
            </div>
          </>
        )}

        <ConfirmAction
          open={decisionConfirm !== null}
          tone={decisionConfirm?.action === "reject" ? "danger" : "default"}
          title={
            decisionConfirm?.action === "reject"
              ? "Reject this proposal?"
              : "Approve only — place no order?"
          }
          confirmLabel={
            decisionConfirm?.action === "reject" ? "Reject proposal" : "Approve only (no order)"
          }
          cancelLabel="Cancel — decide later"
          busy={pendingDecision !== null}
          onCancel={() => {
            const id = decisionConfirm?.proposal.id;
            setDecisionConfirm(null);
            if (id) focusProposalCard(id);
          }}
          onConfirm={() => {
            if (decisionConfirm) void handleDecision(decisionConfirm.proposal, decisionConfirm.action);
          }}
          body={
            decisionConfirm ? (
              <div className="space-y-3">
                <p>
                  {decisionConfirm.action === "reject"
                    ? "Rejecting ends this proposal. It cannot be approved afterwards, and no order is placed."
                    : "Approving only records your approval. No broker order is placed by this action — execution still needs the separate “Approve & Execute Live” step."}
                  {getRollAdjustment(decisionConfirm.proposal).isRoll &&
                    (decisionConfirm.action === "reject"
                      ? " This is a condor roll proposal — rejecting it leaves the tested side un-rolled."
                      : " This approves the condor roll restated below (tested strike, roll credit, max loss before/after).")}
                </p>
                <RollConfirmFacts proposal={decisionConfirm.proposal} />
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {decisionConfirm.proposal.trading_symbol}
                  </dd>
                  <dt className="text-terminal-muted">Side / Qty</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {decisionConfirm.proposal.side} {decisionConfirm.proposal.quantity} ×{" "}
                    {decisionConfirm.proposal.order_type}
                  </dd>
                  <dt className="text-terminal-muted">Entry / SL / Target</dt>
                  <dd className="text-right">
                    {formatInr(decisionConfirm.proposal.proposed_entry_price)} /{" "}
                    {formatInr(decisionConfirm.proposal.stop_loss_price)} /{" "}
                    {formatInr(decisionConfirm.proposal.target_price)}
                  </dd>
                  <dt className="text-terminal-muted">Max loss</dt>
                  <dd className="font-semibold text-loss text-right">
                    {formatInr(decisionConfirm.proposal.max_loss_inr)}
                  </dd>
                  <dt className="text-terminal-muted">Margin</dt>
                  <dd className="text-right">
                    {formatInr(decisionConfirm.proposal.estimated_margin_inr)}
                    {decisionConfirm.proposal.margin_is_estimated ? " (EST)" : ""}
                  </dd>
                  <dt className="text-terminal-muted">Mode</dt>
                  <dd className="text-right">{decisionConfirm.proposal.execution_mode}</dd>
                  <dt className="text-terminal-muted">Expires</dt>
                  <dd className="text-right">{formatExpiryIst(decisionConfirm.proposal.expires_at)}</dd>
                </dl>
              </div>
            ) : null
          }
        />

        <ConfirmAction
          open={liveConfirmProposal !== null}
          tone="live"
          title="Execute LIVE order?"
          confirmLabel="Approve & place LIVE order"
          cancelLabel="Cancel — place no order"
          busy={pendingDecision?.action === "live"}
          requireCheckboxLabel={
            liveConfirmProposal && getRollAdjustment(liveConfirmProposal).isRoll
              ? "I understand this places a real-money LIVE order immediately to roll the tested condor side, at the tested strike, roll credit and max loss before/after restated above."
              : "I understand this places a real-money LIVE order immediately for the symbol, quantity and levels above."
          }
          onCancel={() => {
            const id = liveConfirmProposal?.id;
            setLiveConfirmProposal(null);
            if (id) focusProposalCard(id);
          }}
          onConfirm={() => {
            if (liveConfirmProposal) void approveAndExecuteLive(liveConfirmProposal);
          }}
          body={
            liveConfirmProposal ? (
              <LiveConfirmBody
                proposal={liveConfirmProposal}
                ltpQuote={ltpBySymbol[liveConfirmProposal.trading_symbol]}
                mfaActive={mfaActive}
                killSwitchActive={killActive}
                riskStateUnknown={riskStateUnknown}
                busy={pendingDecision?.action === "live"}
                onExpire={() => {
                  setLiveConfirmProposal(null);
                  focusProposalCard(liveConfirmProposal.id);
                  showNotice(
                    `Proposal for ${liveConfirmProposal.trading_symbol} expired before confirmation. No order was placed.`,
                    "warning"
                  );
                }}
              />
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
