"use client";

import React, { useCallback, useMemo, useState } from "react";
import Link from "next/link";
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
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatusPill,
  pnlTone,
  type NoticeTone,
} from "@/components/common/TerminalUI";
import { useKillSwitch, useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream } from "@/hooks/useLiveStream";
import { useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { PositionsListSchema, apiRequestParsed } from "@/lib/schemas";
import { formatInr, formatIstTime, orderTypeLabel } from "@/lib/format";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { TickValue } from "@/components/common/ui";
import { useNow, usePolling } from "@/lib/polling";
import {
  describeActionFailure,
  describeLiveExitResult,
  isOutcomeUnknownError,
  type LiveExitResult,
} from "@/lib/outcomes";
import { reconcileByKey } from "@/lib/reconcile";
import { isValidTotpCode } from "@/lib/totp";

interface PositionRow {
  id: string;
  basket_id?: string | null;
  underlying_name?: string;
  strategy_code?: string;
  holding_mode?: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  lot_size?: number;
  average_entry_price: string;
  current_price: string;
  initial_stop_loss_price?: string | null;
  stop_loss_price?: string | null;
  /** Broker-side SL order type when the backend reports it (STOPLOSS_MARKET/LIMIT). */
  broker_sl_order_type?: string | null;
  target_price?: string | null;
  trailing_sl_pct?: string | null;
  realized_pnl_inr: string;
  unrealized_pnl_inr: string;
  status: string;
  exit_reason?: string | null;
  opened_at?: string;
  closed_at?: string | null;
  // Present only when the backend enriches the payload; absent = Unavailable.
  expiry_date?: string | null;
  delta?: number | string | null;
  theta?: number | string | null;
  gamma?: number | string | null;
  vega?: number | string | null;
  margin_inr?: string | null;
  iv_pct?: number | string | null;
}

interface SquareOffPreviewPosition {
  id: string;
  trading_symbol: string;
  underlying_name?: string | null;
  quantity: number;
  side: string;
  unrealized_pnl_inr: string;
  holding_mode?: string | null;
  /** "LIVE" | "PAPER" — paper rows also carry position_holding_mode. */
  execution_mode?: string | null;
  position_holding_mode?: string | null;
}

interface SquareOffPreview {
  positions: SquareOffPreviewPosition[];
  count: number;
  total_unrealized_pnl_inr: string;
  snapshot_hash: string;
  generated_at: string;
}

interface SquareOffResultRow {
  position_id: string;
  trading_symbol: string;
  status: "EXITED" | "FAILED" | "SKIPPED" | string;
  detail?: string | null;
  execution_mode?: string | null;
}

interface SquareOffResponse {
  results: SquareOffResultRow[];
  exited_count: number;
  failed_count: number;
}

function num(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

/** Signed P&L with a directional arrow so meaning is never colour-only (M10). */
function SignedPnl({ value }: { value: string | number | null | undefined }) {
  const n = num(value);
  if (n === null) return <span className="text-terminal-muted">Unavailable</span>;
  const arrow = n > 0 ? "▲" : n < 0 ? "▼" : "●";
  return (
    <TickValue value={n} className={`font-semibold tabular-nums ${pnlTone(n)}`}>
      <span aria-hidden="true">{arrow} </span>
      {formatInr(n, 2, { signed: true })}
    </TickValue>
  );
}

function distancePct(price: number | null, ref: number | null): string {
  if (price === null || ref === null || ref === 0) return "—";
  const pct = ((price - ref) / ref) * 100;
  return `${pct >= 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function riskAtSl(p: PositionRow): number | null {
  const entry = num(p.average_entry_price);
  const sl = num(p.stop_loss_price);
  if (entry === null || sl === null || !p.quantity) return null;
  return Math.abs(entry - sl) * p.quantity;
}

function gainAtTarget(p: PositionRow): number | null {
  const entry = num(p.average_entry_price);
  const tgt = num(p.target_price);
  if (entry === null || tgt === null || !p.quantity) return null;
  return Math.abs(tgt - entry) * p.quantity;
}

/** Isolated 1s leaf: expiry countdown without re-rendering the table (H39). */
function ExpiryCountdown({ expiryDate }: { expiryDate?: string | null }) {
  const now = useNow(60000);
  if (!expiryDate) return <span className="text-terminal-muted">Unavailable</span>;
  const expMs = new Date(`${expiryDate}T15:30:00+05:30`).getTime();
  if (!Number.isFinite(expMs)) return <span className="text-terminal-muted">Unavailable</span>;
  if (now === null) return <span>{expiryDate}</span>;
  const diffMs = expMs - now;
  if (diffMs <= 0) return <span className="font-semibold text-loss">Expired {expiryDate}</span>;
  const days = Math.floor(diffMs / 86400000);
  const hrs = Math.floor((diffMs % 86400000) / 3600000);
  const mins = Math.floor((diffMs % 3600000) / 60000);
  const label = days > 0 ? `${days}d ${hrs}h` : hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
  // DTE chip: text-labelled urgency (never colour-only) at ≤1 day to expiry.
  const urgent = diffMs <= 86400000;
  return (
    <span className="inline-flex flex-wrap items-center gap-1.5 tabular-nums">
      <span>{expiryDate}</span>
      {urgent ? (
        <StatusPill tone="warn">{days >= 1 ? "1d to expiry" : "Expires today"}</StatusPill>
      ) : (
        <span className="text-terminal-muted">({label})</span>
      )}
    </span>
  );
}

function greekLabel(v: number | string | null | undefined): string {
  const n = num(v);
  if (n === null) return "Unavailable";
  const abs = Math.abs(n);
  if (abs >= 100) return n.toFixed(1);
  if (abs >= 1) return n.toFixed(2);
  return n.toFixed(3);
}

function ivLabel(v: number | string | null | undefined): string {
  const n = num(v);
  return n === null ? "Unavailable" : `${n.toFixed(1)}%`;
}

/** Compact per-position Greeks: each Greek labelled; null renders Unavailable. */
function GreeksCell({ p }: { p: PositionRow }) {
  const allMissing =
    num(p.delta) === null && num(p.theta) === null && num(p.gamma) === null && num(p.vega) === null;
  if (allMissing) return <span className="text-terminal-muted">Unavailable</span>;
  return (
    <span className="grid grid-cols-2 gap-x-2 gap-y-0.5 text-data leading-tight">
      <span>
        <span className="text-terminal-muted">Δ</span> {greekLabel(p.delta)}
      </span>
      <span>
        <span className="text-terminal-muted">Θ</span> {greekLabel(p.theta)}
      </span>
      <span>
        <span className="text-terminal-muted">Γ</span> {greekLabel(p.gamma)}
      </span>
      <span>
        <span className="text-terminal-muted">ν</span> {greekLabel(p.vega)}
      </span>
    </span>
  );
}

function statusTone(status: string): "profit" | "loss" | "warn" | "info" | "neutral" {
  if (status === "OPEN") return "info";
  if (status === "CLOSED") return "neutral";
  if (status.includes("EXIT") || status.includes("STOP")) return "warn";
  return "neutral";
}

function RiskStrip({ p }: { p: PositionRow }) {
  const maxLoss = riskAtSl(p);
  const maxGain = gainAtTarget(p);
  const margin = num(p.margin_inr);
  if (maxLoss === null && maxGain === null && margin === null) {
    return (
      <p className="text-data text-terminal-muted">
        Payoff/risk: <span className="font-semibold text-warn">Unavailable</span> — this
        position payload carries no stop-loss, target or margin to derive it from.
      </p>
    );
  }
  return <PayoffRiskStrip maxLossInr={maxLoss} maxGainInr={maxGain} marginInr={margin} />;
}

/**
 * Memoized position card (mobile) and table row (D2). With
 * reconcileByKey preserving unchanged row identity and primitive/stable
 * props, a poll or WS refresh re-renders only positions whose payload
 * changed. ExpiryCountdown keeps its own 60s leaf clock inside.
 */
const PositionCard = React.memo(function PositionCard({
  p,
  isLive,
  exiting,
  anyExiting,
  onExit,
}: {
  p: PositionRow;
  isLive: boolean;
  exiting: boolean;
  anyExiting: boolean;
  onExit: (p: PositionRow) => void;
}) {
  const entry = num(p.average_entry_price);
  const ltp = num(p.current_price);
  const sl = num(p.stop_loss_price);
  const tgt = num(p.target_price);
  return (
    <article
      className={`rounded-lg border p-3 space-y-2 ${
        isLive
          ? "border-live-border bg-live-bg/40 border-l-4"
          : "border-paper-border bg-paper-bg/40 border-l-4"
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="font-mono font-semibold text-terminal-text break-words">
            {p.trading_symbol}
          </div>
          <div className="text-data text-terminal-muted font-mono">
            {p.side} × {p.quantity}
            {p.holding_mode ? ` · ${p.holding_mode}` : ""}
          </div>
        </div>
        <div className="flex flex-col items-end gap-1">
          <StatusPill tone={isLive ? "live" : "paper"}>{isLive ? "LIVE" : "PAPER"}</StatusPill>
          <StatusPill tone={statusTone(p.status)}>{p.status}</StatusPill>
        </div>
      </div>
      <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-data font-mono tabular-nums">
        <dt className="text-terminal-muted">Entry</dt>
        <dd className="text-right">{entry !== null ? formatInr(entry) : "Unavailable"}</dd>
        <dt className="text-terminal-muted">LTP</dt>
        <dd className="text-right">{ltp !== null ? formatInr(ltp) : "Unavailable"}</dd>
        <dt className="text-terminal-muted">Unrealized</dt>
        <dd className="text-right">
          <SignedPnl value={p.unrealized_pnl_inr} />
        </dd>
        <dt className="text-terminal-muted">SL</dt>
        <dd className="text-right">
          {sl !== null ? `${formatInr(sl)} (${distancePct(sl, ltp)})` : "Unavailable"}
          {sl !== null && p.broker_sl_order_type && (
            <span className="block pt-0.5">
              <StatusPill tone="info">{orderTypeLabel(p.broker_sl_order_type)}</StatusPill>
            </span>
          )}
        </dd>
        <dt className="text-terminal-muted">Target</dt>
        <dd className="text-right">
          {tgt !== null ? `${formatInr(tgt)} (${distancePct(tgt, ltp)})` : "Unavailable"}
        </dd>
        <dt className="text-terminal-muted">Expiry</dt>
        <dd className="text-right">
          <ExpiryCountdown expiryDate={p.expiry_date} />
        </dd>
        <dt className="text-terminal-muted">Greeks Δ/Θ/Γ/ν</dt>
        <dd className="text-right">
          <GreeksCell p={p} />
        </dd>
        <dt className="text-terminal-muted">Margin</dt>
        <dd className="text-right">
          {num(p.margin_inr) !== null ? formatInr(p.margin_inr, 0) : "Unavailable"}
        </dd>
        <dt className="text-terminal-muted">IV</dt>
        <dd className="text-right">{ivLabel(p.iv_pct)}</dd>
      </dl>
      <RiskStrip p={p} />
      {isLive && (p.status === "OPEN" || p.status === "EXIT_REJECTED") && (
        <Button
          variant="live"
          busy={exiting}
          busyLabel="Exiting…"
          disabled={anyExiting}
          onClick={() => onExit(p)}
          className="w-full"
        >
          {p.status === "EXIT_REJECTED" ? "Retry exit" : "Exit Live"}
        </Button>
      )}
    </article>
  );
});

const PositionTableRow = React.memo(function PositionTableRow({
  p,
  isLive,
  riskOpen,
  exiting,
  anyExiting,
  colCount,
  onToggleRisk,
  onExit,
}: {
  p: PositionRow;
  isLive: boolean;
  riskOpen: boolean;
  exiting: boolean;
  anyExiting: boolean;
  colCount: number;
  onToggleRisk: (id: string) => void;
  onExit: (p: PositionRow) => void;
}) {
  const entry = num(p.average_entry_price);
  const ltp = num(p.current_price);
  const sl = num(p.stop_loss_price);
  const tgt = num(p.target_price);
  const risk = riskAtSl(p);
  return (
    <React.Fragment>
      <Tr
        className={`hover:bg-terminal-surface/60 transition-colors ${
          isLive ? "border-l-4 border-l-live-border bg-live-bg/30" : ""
        }`}
      >
        <Th
          scope="row"
          className="sticky left-0 z-10 bg-terminal-panel font-semibold text-terminal-text"
        >
          <span className="flex flex-wrap items-center gap-1.5">
            <span>{p.trading_symbol}</span>
            <StatusPill tone={isLive ? "live" : "paper"}>{isLive ? "LIVE" : "PAPER"}</StatusPill>
          </span>
          {(p.strategy_code || p.holding_mode) && (
            <span className="block text-meta font-normal text-terminal-muted">
              {[p.strategy_code, p.holding_mode].filter(Boolean).join(" · ")}
            </span>
          )}
        </Th>
        <Td className="text-terminal-secondary">
          {p.side} × {p.quantity}
        </Td>
        <Td className="text-terminal-secondary">
          {entry !== null ? formatInr(entry) : "Unavailable"}
        </Td>
        <Td className="font-semibold text-terminal-text">
          {ltp !== null ? formatInr(ltp) : "Unavailable"}
        </Td>
        <Td className="">
          <SignedPnl value={p.unrealized_pnl_inr} />
        </Td>
        <Td className="">
          <SignedPnl value={p.realized_pnl_inr} />
        </Td>
        <Td className="text-terminal-secondary">
          {sl !== null ? (
            <>
              {formatInr(sl)} <span className="text-terminal-muted">({distancePct(sl, ltp)})</span>
              {p.broker_sl_order_type && (
                <span className="block pt-0.5">
                  <StatusPill tone="info">{orderTypeLabel(p.broker_sl_order_type)}</StatusPill>
                </span>
              )}
            </>
          ) : (
            "Unavailable"
          )}
        </Td>
        <Td className="text-terminal-secondary">
          {tgt !== null ? (
            <>
              {formatInr(tgt)}{" "}
              <span className="text-terminal-muted">({distancePct(tgt, ltp)})</span>
            </>
          ) : (
            "Unavailable"
          )}
        </Td>
        <Td className="">
          {risk !== null ? (
            <span className="font-semibold text-loss">{formatInr(risk, 0)}</span>
          ) : (
            <span className="text-terminal-muted">Unavailable</span>
          )}
          <Button variant="outline" size="sm" className="ml-2 font-sans" aria-expanded={riskOpen} onClick={() => onToggleRisk(p.id)}>
            {riskOpen ? "Hide risk" : "Risk"}
          </Button>
        </Td>
        <Td className="text-terminal-secondary">
          <GreeksCell p={p} />
        </Td>
        <Td className="text-terminal-secondary">
          {num(p.margin_inr) !== null ? formatInr(p.margin_inr, 0) : "Unavailable"}
        </Td>
        <Td className="text-terminal-secondary">{ivLabel(p.iv_pct)}</Td>
        <Td className="text-terminal-secondary">
          <ExpiryCountdown expiryDate={p.expiry_date} />
        </Td>
        <Td className="">
          <StatusPill tone={statusTone(p.status)}>{p.status}</StatusPill>
          {p.exit_reason && (
            <span className="block text-meta text-terminal-muted">{p.exit_reason}</span>
          )}
        </Td>
        {isLive && (
          <Td className="">
            {(p.status === "OPEN" || p.status === "EXIT_REJECTED") && (
              <Button
                variant="live"
                busy={exiting}
                busyLabel="Exiting…"
                disabled={anyExiting}
                onClick={() => onExit(p)}
              >
                {p.status === "EXIT_REJECTED" ? "Retry exit" : "Exit Live"}
              </Button>
            )}
          </Td>
        )}
      </Tr>
      {riskOpen && (
        <Tr className="bg-terminal-surface/40">
          <Td colSpan={colCount} className="">
            <div className="space-y-1.5">
              <RiskStrip p={p} />
              <p className="text-data font-mono tabular-nums text-terminal-secondary">
                Delta {greekLabel(p.delta)} · Theta {greekLabel(p.theta)} · Gamma{" "}
                {greekLabel(p.gamma)} · Vega {greekLabel(p.vega)} · IV {ivLabel(p.iv_pct)} ·
                Margin {num(p.margin_inr) !== null ? formatInr(p.margin_inr, 0) : "Unavailable"} ·
                Expiry {p.expiry_date ?? "Unavailable"}
              </p>
              <p className="text-data font-sans text-terminal-muted">
                Risk @ SL is |entry − SL| × qty from this row&apos;s payload; it is an estimate at
                the stop price, not a guaranteed maximum loss (gaps and slippage can exceed it).
                {p.opened_at ? ` Opened ${p.opened_at}.` : ""}
              </p>
            </div>
          </Td>
        </Tr>
      )}
    </React.Fragment>
  );
});

export default function PositionsPage() {
  const { activeProvenance } = useTerminal();
  const killSwitch = useKillSwitch();
  const [paperPositions, setPaperPositions] = useState<PositionRow[]>([]);
  const [livePositions, setLivePositions] = useState<PositionRow[]>([]);
  const [authenticated, setAuthenticated] = useState(true);
  const [loading, setLoading] = useState(true);
  const [paperError, setPaperError] = useState<string | null>(null);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [liveUpdatedMs, setLiveUpdatedMs] = useState<number | null>(null);
  const [paperUpdatedMs, setPaperUpdatedMs] = useState<number | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [exitOrderId, setExitOrderId] = useState<string | null>(null);
  const [exitConfirm, setExitConfirm] = useState<PositionRow | null>(null);
  const [exitingId, setExitingId] = useState<string | null>(null);
  const [riskExpandedId, setRiskExpandedId] = useState<string | null>(null);
  // Square-off-all (C6): preview-bound, MFA-gated bulk live exit.
  const [sqPreview, setSqPreview] = useState<SquareOffPreview | null>(null);
  const [sqOpen, setSqOpen] = useState(false);
  const [sqPreviewLoading, setSqPreviewLoading] = useState(false);
  const [sqBusy, setSqBusy] = useState(false);
  const [sqTotp, setSqTotp] = useState("");
  const [sqError, setSqError] = useState<string | null>(null);
  const [sqRefreshedNote, setSqRefreshedNote] = useState<string | null>(null);
  const [sqResults, setSqResults] = useState<SquareOffResponse | null>(null);

  const refresh = useCallback(async () => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) {
      setLoading(false);
      return;
    }
    const [paper, live] = await Promise.allSettled([
      apiRequestParsed<PositionRow[]>("/paper/positions", PositionsListSchema),
      apiRequestParsed<PositionRow[]>("/trading/positions", PositionsListSchema),
    ]);
    if (paper.status === "fulfilled") {
      setPaperPositions((prev) => reconcileByKey(prev, paper.value, (row) => row.id));
      setPaperError(null);
      setPaperUpdatedMs(Date.now());
    } else {
      setPaperError(
        paper.reason instanceof Error ? paper.reason.message : "Failed to load paper positions"
      );
    }
    if (live.status === "fulfilled") {
      setLivePositions((prev) => reconcileByKey(prev, live.value, (row) => row.id));
      setLiveError(null);
      setLiveUpdatedMs(Date.now());
    } else {
      setLiveError(
        live.reason instanceof Error ? live.reason.message : "Failed to load live positions"
      );
    }
    setLoading(false);
  }, []);

  const handlePositionsStream = useCallback(() => {
    void refresh();
  }, [refresh]);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(() => (posChannel ? [posChannel] : []), [posChannel]);
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: handlePositionsStream,
  });

  usePolling(refresh, 12000);

  const handleToggleRisk = useCallback((id: string) => {
    setRiskExpandedId((cur) => (cur === id ? null : id));
  }, []);
  const handleExitRequest = useCallback((position: PositionRow) => {
    setExitConfirm(position);
  }, []);

  async function exitLivePosition(position: PositionRow) {
    if (exitingId) return;
    setExitingId(position.id);
    setNotice(null);
    setExitOrderId(null);
    try {
      const res = await apiRequest<LiveExitResult>(`/trading/positions/${position.id}/exit`, {
        method: "POST",
      });
      setExitConfirm(null);
      // A 200 can be a rejected or uncertain exit — branch on the
      // backend's broker_accepted/uncertain fields (C1).
      const outcome = describeLiveExitResult(res, position.trading_symbol);
      setNoticeTone(outcome.tone);
      setExitOrderId(res.broker_order_id ?? null);
      setNotice(outcome.message);
      await refresh();
    } catch (e) {
      const outcome = describeActionFailure(e, {
        actionLabel: "Exit order",
        symbol: position.trading_symbol,
        verifyHint:
          "check the Order Book and this position's status (refreshed below) before retrying the exit.",
        fallback: "Failed to exit live position",
      });
      setNoticeTone(outcome.tone);
      setNotice(
        outcome.needsReconcile
          ? outcome.message
          : `${outcome.message} The position may still be open.`
      );
      setExitConfirm(null);
      await refresh();
    } finally {
      setExitingId(null);
    }
  }

  // EXIT_REJECTED live positions are still exitable (H1) — they count
  // toward square-off-all and keep its button visible.
  const openLiveCount = livePositions.filter(
    (p) => p.status === "OPEN" || p.status === "EXIT_REJECTED"
  ).length;
  const openPaperCount = paperPositions.filter((p) => p.status === "OPEN").length;
  const openCount = openLiveCount + openPaperCount;
  const sqLiveCount = sqPreview
    ? sqPreview.positions.filter((p) => (p.execution_mode ?? "LIVE") === "LIVE").length
    : 0;
  const sqPaperCount = sqPreview ? sqPreview.positions.length - sqLiveCount : 0;

  async function fetchSquareOffPreview(): Promise<SquareOffPreview | null> {
    try {
      return await apiRequest<SquareOffPreview>("/trading/square-off-all/preview");
    } catch (e) {
      setNoticeTone("error");
      setNotice(
        `Could not load the square-off preview, so nothing was exited: ${
          e instanceof Error ? e.message : "Preview request failed"
        }`
      );
      return null;
    }
  }

  async function openSquareOffAll() {
    if (sqPreviewLoading || sqBusy) return;
    setSqPreviewLoading(true);
    setSqError(null);
    setSqRefreshedNote(null);
    setSqTotp("");
    const preview = await fetchSquareOffPreview();
    setSqPreviewLoading(false);
    if (!preview) return;
    if (!preview.snapshot_hash || preview.count === 0 || preview.positions.length === 0) {
      setNoticeTone("info");
      setNotice("Square-off preview returned no open positions — nothing to exit.");
      return;
    }
    setSqPreview(preview);
    setSqOpen(true);
  }

  async function confirmSquareOffAll() {
    // Never fire without a preview snapshot hash binding the exact position set.
    if (sqBusy || !sqPreview?.snapshot_hash) return;
    if (!isValidTotpCode(sqTotp)) {
      setSqError("Square-off-all requires a fresh 6-digit TOTP. Enter the code to continue.");
      return;
    }
    setSqBusy(true);
    setSqError(null);
    try {
      const res = await apiRequest<SquareOffResponse>("/trading/square-off-all", {
        method: "POST",
        body: JSON.stringify({
          snapshot_hash: sqPreview.snapshot_hash,
          mfa_code: sqTotp.trim(),
          confirm: true,
        }),
      });
      setSqOpen(false);
      setSqTotp("");
      setSqPreview(null);
      setSqResults(res);
      setNotice(null);
      await refresh();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        // Positions changed since the preview: close, re-preview, reopen on fresh
        // facts so the acknowledgement checkbox resets against the new set.
        setSqOpen(false);
        setSqTotp("");
        const preview = await fetchSquareOffPreview();
        if (preview && preview.snapshot_hash && preview.count > 0) {
          setSqPreview(preview);
          setSqRefreshedNote(
            "Positions changed since the previous preview — no exits were placed. Review the refreshed list below and confirm again."
          );
          setSqOpen(true);
        } else if (preview) {
          setSqPreview(null);
          setNoticeTone("info");
          setNotice(
            "Positions changed since the preview and no open positions remain — no exits were placed."
          );
          await refresh();
        }
        return;
      }
      if (isOutcomeUnknownError(e)) {
        setSqError(
          `Square-off-all outcome UNKNOWN — the request did not complete (${
            e instanceof Error ? e.message : "Request failed"
          }), so some or all exits may already have been placed. Positions below have been refreshed: verify each one in the Order Book before retrying.`
        );
        setSqOpen(false);
        setSqTotp("");
        setSqPreview(null);
        await refresh();
      } else {
        setSqError(
          `Square-off-all was refused before execution — no exits were placed by this attempt: ${
            e instanceof Error ? e.message : "Request failed"
          } The positions below may still be open; verify before retrying.`
        );
      }
    } finally {
      setSqBusy(false);
    }
  }

  const liveFirst = livePositions.length > 0;

  function renderTable(rows: PositionRow[], kind: "live" | "paper") {
    const isLive = kind === "live";
    const colCount = isLive ? 15 : 14;
    return (
      <>
        {/* Card layout below sm (H37) */}
        <div className="space-y-2 p-3 sm:hidden">
          {rows.map((p) => (
            <PositionCard
              key={p.id}
              p={p}
              isLive={isLive}
              exiting={exitingId === p.id}
              anyExiting={exitingId !== null}
              onExit={handleExitRequest}
            />
          ))}
        </div>

        <div className="hidden sm:block">
          <Table
            caption={
              isLive
                ? "Live broker positions with mark-to-market P&L, stop-loss and target distances, risk at stop-loss, Greeks, margin, implied volatility and expiry"
                : "Paper positions with mark-to-market P&L, stop-loss and target distances, risk at stop-loss, Greeks, margin, implied volatility and expiry"
            }
            className="min-w-[1240px]"
          >
            <TableHead>
              <Tr>
                <Th scope="col" className="sticky left-0 z-10 bg-terminal-surface">
                  Symbol
                </Th>
                <Th scope="col" className="">Side / Qty</Th>
                <Th scope="col" className="">Entry</Th>
                <Th scope="col" className="">LTP</Th>
                <Th scope="col" className="">Unrealized P&amp;L</Th>
                <Th scope="col" className="">Realized P&amp;L</Th>
                <Th scope="col" className="">SL (dist.)</Th>
                <Th scope="col" className="">Target (dist.)</Th>
                <Th scope="col" className="">Risk @ SL</Th>
                <Th scope="col" className="">Greeks Δ Θ Γ ν</Th>
                <Th scope="col" className="">Margin</Th>
                <Th scope="col" className="">IV</Th>
                <Th scope="col" className="">Expiry</Th>
                <Th scope="col" className="">Status</Th>
                {isLive && <Th scope="col" className="">Action</Th>}
              </Tr>
            </TableHead>
            <tbody className="divide-y divide-terminal-border">
              {rows.map((p) => (
                <PositionTableRow
                  key={p.id}
                  p={p}
                  isLive={isLive}
                  riskOpen={riskExpandedId === p.id}
                  exiting={exitingId === p.id}
                  anyExiting={exitingId !== null}
                  colCount={colCount}
                  onToggleRisk={handleToggleRisk}
                  onExit={handleExitRequest}
                />
              ))}
            </tbody>
          </Table>
        </div>
      </>
    );
  }

  function renderSection(kind: "live" | "paper") {
    const isLive = kind === "live";
    const rows = isLive ? livePositions : paperPositions;
    const error = isLive ? liveError : paperError;
    const updatedMs = isLive ? liveUpdatedMs : paperUpdatedMs;
    return (
      <section
        key={kind}
        aria-label={isLive ? "Live broker positions" : "Paper positions"}
        className={`terminal-card overflow-hidden ${isLive ? "ring-1 ring-live-border" : ""}`}
      >
        <div
          className={`flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border px-4 py-2.5 ${
            isLive ? "bg-live-bg/60" : "bg-paper-bg/60"
          }`}
        >
          <SectionHeader
            title={
              <span className="flex flex-wrap items-center gap-2">
                <StatusPill tone={isLive ? "live" : "paper"}>{isLive ? "LIVE" : "PAPER"}</StatusPill>
                <span>
                  {isLive ? "Live broker positions" : "Paper positions"} ({rows.length})
                </span>
              </span>
            }
          />
          <span className="flex flex-wrap items-center gap-2">
            <span className="text-data font-mono text-terminal-muted">
              Source: {isLive ? "Broker position book" : "Paper ledger"} · as of{" "}
              {formatIstTime(updatedMs)}
            </span>
            {isLive && openCount >= 1 && (
              <Button
                variant="danger"
                busy={sqPreviewLoading}
                busyLabel="Loading preview…"
                disabled={sqBusy || exitingId !== null}
                onClick={() => void openSquareOffAll()}
              >
                Square off all ({openCount})
              </Button>
            )}
          </span>
        </div>

        {loading ? (
          <div className="p-4">
            <SkeletonRows rows={3} />
          </div>
        ) : error && rows.length === 0 ? (
          <div className="p-4">
            <PanelError
              message={`${isLive ? "Live" : "Paper"} positions failed to load: ${error}`}
              onRetry={() => void refresh()}
            />
          </div>
        ) : rows.length === 0 ? (
          <div className="p-4">
            <EmptyState
              title={isLive ? "No live positions" : "No paper positions"}
              description={
                isLive
                  ? "No live broker positions are open. Live execution stays locked until enabled in Settings."
                  : "No paper positions are open. Place a simulated trade from Paper Trading."
              }
              action={
                isLive ? undefined : (
                  <Link
                    href="/paper-trading"
                    className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid px-3 text-xs font-semibold text-white hover:bg-info-solid-hover"
                  >
                    Open Paper Trading
                  </Link>
                )
              }
            />
          </div>
        ) : (
          <>
            {error && (
              <div className="px-4 pt-3">
                <PanelError
                  message={`Refresh failed — showing last loaded ${isLive ? "live" : "paper"} positions as of ${formatIstTime(updatedMs)}. ${error}`}
                  onRetry={() => void refresh()}
                />
              </div>
            )}
            {renderTable(rows, kind)}
          </>
        )}
      </section>
    );
  }

  const exitRisk = exitConfirm ? riskAtSl(exitConfirm) : null;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Open Positions"
          subtitle="Segregated Paper and Live broker positions with MTM P&L, stop-loss risk and confirmed live exits"
          badge={
            <>
              <ProvenanceBadge label={activeProvenance} />
              <StatusPill tone={wsConnected ? "profit" : "neutral"}>
                {wsConnected ? "WS LIVE" : "REST POLLING"}
              </StatusPill>
            </>
          }
          actions={
            <>
              <StaleChip updatedAt={liveUpdatedMs ?? paperUpdatedMs} staleAfterMs={30000} warnAfterMs={15000} />
              <Button variant="outline" onClick={() => void refresh()}>
                Refresh now
              </Button>
              {openCount >= 1 && (
                <Button
                  variant="danger"
                  busy={sqPreviewLoading}
                  busyLabel="Loading preview…"
                  disabled={sqBusy || exitingId !== null}
                  onClick={() => void openSquareOffAll()}
                >
                  Square off all ({openCount})
                </Button>
              )}
            </>
          }
        />

        {!authenticated && (
          <NoticeBanner
            message="Sign in to inspect Paper and Live positions."
            tone="warning"
            showSignIn
          />
        )}

        {killSwitch.active && (
          <NoticeBanner
            tone="error"
            message="Kill switch is ACTIVE — new entries are halted. Risk-reducing exits remain available below, but the risk engine may reject orders while the halt is on."
            action={{ label: "Open Risk Center", href: "/risk" }}
          />
        )}

        {notice && (
          <NoticeBanner
            message={notice}
            tone={noticeTone}
            action={
              exitOrderId
                ? { label: "View exit order", href: `/orders#order-${exitOrderId}` }
                : { label: "Open Order Book", href: "/orders" }
            }
          />
        )}

        {sqResults && (
          <section
            aria-label="Square-off-all results"
            className={`terminal-card overflow-hidden ring-1 ${
              sqResults.failed_count > 0 ? "ring-loss-border" : "ring-profit-border"
            }`}
          >
            <div
              className={`flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border px-4 py-2.5 ${
                sqResults.failed_count > 0 ? "bg-loss-bg/60" : "bg-profit-bg/60"
              }`}
            >
              <SectionHeader
                title={
                  <span className="flex flex-wrap items-center gap-2">
                    <StatusPill tone={sqResults.failed_count > 0 ? "loss" : "profit"}>
                      {sqResults.failed_count > 0 ? "PARTIAL SQUARE-OFF" : "SQUARE-OFF COMPLETE"}
                    </StatusPill>
                    <span>
                      {sqResults.exited_count} exited · {sqResults.failed_count} failed
                      {sqResults.results.filter((r) => r.status === "SKIPPED").length > 0
                        ? ` · ${sqResults.results.filter((r) => r.status === "SKIPPED").length} skipped`
                        : ""}
                    </span>
                  </span>
                }
              />
              <Button variant="outline" onClick={() => setSqResults(null)}>
                Dismiss results
              </Button>
            </div>
            {sqResults.failed_count > 0 && (
              <p role="alert" className="px-4 pt-3 text-xs font-semibold text-loss">
                {sqResults.failed_count} position(s) FAILED to exit and may still be open — check
                the tables below and exit them individually or retry square-off-all.
              </p>
            )}
            <ul className="divide-y divide-terminal-border">
              {sqResults.results.map((r) => (
                <li
                  key={r.position_id}
                  className="flex flex-wrap items-center gap-x-3 gap-y-1 px-4 py-2 text-xs font-mono tabular-nums"
                >
                  <StatusPill
                    tone={r.status === "EXITED" ? "profit" : r.status === "FAILED" ? "loss" : "warn"}
                  >
                    {r.status}
                  </StatusPill>
                  {r.execution_mode && (
                    <StatusPill tone={r.execution_mode === "LIVE" ? "live" : "paper"}>
                      {r.execution_mode}
                    </StatusPill>
                  )}
                  <span className="font-semibold text-terminal-text">{r.trading_symbol}</span>
                  {r.detail && (
                    <span className={r.status === "FAILED" ? "font-semibold text-loss" : "text-terminal-muted"}>
                      {r.detail}
                    </span>
                  )}
                </li>
              ))}
            </ul>
            <p className="px-4 py-2.5 text-data text-terminal-muted">
              For LIVE positions, EXITED means the exit order was submitted; the position closes
              only when the exit fills — verify fills in the Order Book. PAPER positions close in
              the paper ledger. Positions above were refreshed after the square-off.
            </p>
          </section>
        )}

        {liveFirst ? (
          <>
            {renderSection("live")}
            {renderSection("paper")}
          </>
        ) : (
          <>
            {renderSection("paper")}
            {renderSection("live")}
          </>
        )}

        <ConfirmAction
          open={exitConfirm !== null}
          tone="live"
          title="Exit LIVE position?"
          confirmLabel="Place LIVE exit order"
          cancelLabel="Keep position open"
          busy={exitingId !== null}
          requireCheckboxLabel="I understand this places a live broker market exit order for the full quantity above."
          onCancel={() => setExitConfirm(null)}
          onConfirm={() => {
            if (exitConfirm) void exitLivePosition(exitConfirm);
          }}
          body={
            exitConfirm ? (
              <div className="space-y-3">
                <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                  LIVE — this places a real broker exit order. It is not a paper action and
                  cannot be undone once filled.
                </div>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {exitConfirm.trading_symbol}
                  </dd>
                  <dt className="text-terminal-muted">Side / Qty</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {exitConfirm.side} {exitConfirm.quantity}
                  </dd>
                  <dt className="text-terminal-muted">Entry</dt>
                  <dd className="text-right">
                    {num(exitConfirm.average_entry_price) !== null
                      ? formatInr(exitConfirm.average_entry_price)
                      : "Unavailable"}
                  </dd>
                  <dt className="text-terminal-muted">LTP (as of {formatIstTime(liveUpdatedMs)})</dt>
                  <dd className="text-right">
                    {num(exitConfirm.current_price) !== null
                      ? formatInr(exitConfirm.current_price)
                      : "Unavailable"}
                  </dd>
                  <dt className="text-terminal-muted">Est. unrealized P&amp;L</dt>
                  <dd className="text-right">
                    <SignedPnl value={exitConfirm.unrealized_pnl_inr} />
                  </dd>
                  <dt className="text-terminal-muted">Stop-loss</dt>
                  <dd className="text-right">
                    {num(exitConfirm.stop_loss_price) !== null
                      ? formatInr(exitConfirm.stop_loss_price)
                      : "Unavailable"}
                  </dd>
                  <dt className="text-terminal-muted">Risk @ SL</dt>
                  <dd className="text-right">
                    {exitRisk !== null ? formatInr(exitRisk, 0) : "Unavailable"}
                  </dd>
                  <dt className="text-terminal-muted">Status</dt>
                  <dd className="text-right">{exitConfirm.status}</dd>
                  {killSwitch.active && (
                    <>
                      <dt className="text-terminal-muted">Kill switch</dt>
                      <dd className="font-semibold text-loss text-right">ACTIVE</dd>
                    </>
                  )}
                </dl>
                {exitConfirm.status === "EXIT_REJECTED" && (
                  <div className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 font-semibold text-warn">
                    A previous exit for this position was REJECTED by the broker. This submits a
                    fresh exit order.
                  </div>
                )}
                <p>
                  The exit executes at the live market price when the broker accepts it; the
                  final P&amp;L can differ from the estimate above. The position closes only
                  when the exit order fills — verify it in the Order Book.
                </p>
              </div>
            ) : null
          }
        />

        <ConfirmAction
          open={sqOpen && sqPreview !== null}
          tone="live"
          title={`Square off ALL ${sqPreview?.count ?? 0} positions?`}
          confirmLabel={`Square off all ${sqPreview?.count ?? 0} positions`}
          cancelLabel="Keep positions open"
          busy={sqBusy}
          requireCheckboxLabel={`I understand this exits ALL ${sqPreview?.count ?? 0} positions listed above${sqLiveCount > 0 ? `, including ${sqLiveCount} LIVE position(s) with real broker exit orders` : " (paper positions only)"}.`}
          onCancel={() => {
            setSqOpen(false);
            setSqTotp("");
            setSqError(null);
          }}
          onConfirm={() => void confirmSquareOffAll()}
          body={
            sqPreview ? (
              <div className="space-y-3">
                {sqLiveCount > 0 ? (
                  <div className="rounded-md border border-live-border bg-live-bg px-3 py-2 font-semibold text-live">
                    LIVE — this exits {sqLiveCount} live position(s) below with real broker
                    orders{sqPaperCount > 0 ? ` and closes ${sqPaperCount} paper position(s) in the paper ledger` : ""}.
                    Live exits cannot be undone once filled.
                  </div>
                ) : (
                  <div className="rounded-md border border-paper-border bg-paper-bg px-3 py-2 font-semibold text-terminal-text">
                    PAPER only — this closes {sqPaperCount} paper position(s) in the paper ledger.
                    No broker orders are placed.
                  </div>
                )}
                {sqRefreshedNote && (
                  <p role="alert" className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 font-semibold text-warn">
                    {sqRefreshedNote}
                  </p>
                )}
                <div className="max-h-56 overflow-y-auto rounded-md border border-terminal-border">
                  <Table caption="Positions included in this square-off-all preview">
                    <TableHead>
                      <Tr>
                        <Th scope="col" className="">Position</Th>
                        <Th scope="col" className="">Mode</Th>
                        <Th scope="col" className="text-right">Unrealized P&amp;L</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {sqPreview.positions.map((p) => (
                        <Tr key={p.id}>
                          <Th scope="row" className="font-semibold text-terminal-text">
                            {p.trading_symbol}
                            <span className="block font-normal text-terminal-muted">
                              {p.side} × {p.quantity}
                              {p.underlying_name ? ` · ${p.underlying_name}` : ""}
                            </span>
                          </Th>
                          <Td className="text-terminal-secondary">
                            <span className="flex flex-wrap items-center gap-1">
                              <StatusPill tone={(p.execution_mode ?? "LIVE") === "LIVE" ? "live" : "paper"}>
                                {p.execution_mode ?? "LIVE"}
                              </StatusPill>
                              <span>{p.position_holding_mode ?? p.holding_mode ?? "Unavailable"}</span>
                            </span>
                          </Td>
                          <Td className="text-right">
                            <SignedPnl value={p.unrealized_pnl_inr} />
                          </Td>
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                </div>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Positions</dt>
                  <dd className="font-semibold text-terminal-text text-right">{sqPreview.count}</dd>
                  <dt className="text-terminal-muted">Total unrealized P&amp;L (est.)</dt>
                  <dd className="text-right">
                    <SignedPnl value={sqPreview.total_unrealized_pnl_inr} />
                  </dd>
                  <dt className="text-terminal-muted">Preview generated</dt>
                  <dd className="text-right">{formatIstTime(new Date(sqPreview.generated_at).getTime())}</dd>
                  {killSwitch.active && (
                    <>
                      <dt className="text-terminal-muted">Kill switch</dt>
                      <dd className="font-semibold text-loss text-right">ACTIVE</dd>
                    </>
                  )}
                </dl>
                <p>
                  Live exits use marketable-limit discipline: each exit is priced to cross the
                  spread within its limit guard, so the final fill price — and final P&amp;L — can
                  differ from the estimates above. Paper positions close in the paper ledger at
                  the simulated price. If any position fails to exit, the result panel will name
                  it; failed positions stay open. If positions change before you confirm, the
                  server rejects the stale preview and this dialog reloads a fresh one.
                </p>
                <div className="space-y-1.5">
                  <label htmlFor="sq-totp" className="block font-medium text-terminal-text">
                    6-digit TOTP (fresh MFA step-up, required)
                  </label>
                  <input
                    id="sq-totp"
                    type="text"
                    inputMode="numeric"
                    autoComplete="one-time-code"
                    pattern="[0-9]*"
                    maxLength={6}
                    value={sqTotp}
                    disabled={sqBusy}
                    aria-invalid={sqError ? true : undefined}
                    onChange={(e) => setSqTotp(e.target.value.replace(/[^\d]/g, "").slice(0, 6))}
                    placeholder="123456"
                    className="terminal-input w-full font-mono min-h-[44px]"
                  />
                  <p className="text-data text-terminal-muted">
                    The code is verified by the server with this request. A wrong or expired code
                    places no exit orders.
                  </p>
                </div>
                {sqError && (
                  <p role="alert" className="font-semibold text-loss">
                    {sqError}
                  </p>
                )}
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
