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
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime } from "@/lib/format";
import { useNow, usePolling } from "@/lib/polling";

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
    <span className={`font-semibold tabular-nums ${pnlTone(n)}`}>
      <span aria-hidden="true">{arrow} </span>
      {formatInr(n, 2, { signed: true })}
    </span>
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
  const diffMs = expMs - now;
  if (diffMs <= 0) return <span className="font-semibold text-loss">Expired {expiryDate}</span>;
  const days = Math.floor(diffMs / 86400000);
  const hrs = Math.floor((diffMs % 86400000) / 3600000);
  const mins = Math.floor((diffMs % 3600000) / 60000);
  const label = days > 0 ? `${days}d ${hrs}h` : hrs > 0 ? `${hrs}h ${mins}m` : `${mins}m`;
  return (
    <span className="tabular-nums">
      {expiryDate} <span className="text-terminal-muted">({label})</span>
    </span>
  );
}

function greekLabel(v: number | string | null | undefined): string {
  const n = num(v);
  return n === null ? "Unavailable" : n.toFixed(3);
}

function statusTone(status: string): "profit" | "loss" | "warn" | "info" | "neutral" {
  if (status === "OPEN") return "info";
  if (status === "CLOSED") return "neutral";
  if (status.includes("EXIT") || status.includes("STOP")) return "warn";
  return "neutral";
}

export default function PositionsPage() {
  const { activeProvenance } = useTerminal();
  const killSwitch = useKillSwitch();
  const [paperPositions, setPaperPositions] = useState<PositionRow[]>([]);
  const [livePositions, setLivePositions] = useState<PositionRow[]>([]);
  const [authenticated, setAuthenticated] = useState(true);
  const [loading, setLoading] = useState(true);
  const [paperError, setPaperError] = useState<string | null>(null);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [lastUpdatedMs, setLastUpdatedMs] = useState<number | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [exitOrderId, setExitOrderId] = useState<string | null>(null);
  const [exitConfirm, setExitConfirm] = useState<PositionRow | null>(null);
  const [exitingId, setExitingId] = useState<string | null>(null);
  const [riskExpandedId, setRiskExpandedId] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) {
      setLoading(false);
      return;
    }
    const [paper, live] = await Promise.allSettled([
      apiRequest<PositionRow[]>("/paper/positions"),
      apiRequest<PositionRow[]>("/trading/positions"),
    ]);
    if (paper.status === "fulfilled") {
      setPaperPositions(paper.value);
      setPaperError(null);
    } else {
      setPaperError(
        paper.reason instanceof Error ? paper.reason.message : "Failed to load paper positions"
      );
    }
    if (live.status === "fulfilled") {
      setLivePositions(live.value);
      setLiveError(null);
    } else {
      setLiveError(
        live.reason instanceof Error ? live.reason.message : "Failed to load live positions"
      );
    }
    if (paper.status === "fulfilled" || live.status === "fulfilled") {
      setLastUpdatedMs(Date.now());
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

  async function exitLivePosition(position: PositionRow) {
    if (exitingId) return;
    setExitingId(position.id);
    setNotice(null);
    setExitOrderId(null);
    try {
      const res = await apiRequest<{ status: string; broker_order_id?: string | null }>(
        `/trading/positions/${position.id}/exit`,
        { method: "POST" }
      );
      setExitConfirm(null);
      setNoticeTone("success");
      setExitOrderId(res.broker_order_id ?? null);
      setNotice(
        `Exit order placed for ${position.trading_symbol} · status ${res.status}${
          res.broker_order_id ? ` · broker order ${res.broker_order_id}` : ""
        }. The position closes only when the exit fills.`
      );
      await refresh();
    } catch (e) {
      setNoticeTone("error");
      setNotice(
        `No exit order was placed for ${position.trading_symbol}: ${
          e instanceof Error ? e.message : "Failed to exit live position"
        } The position may still be open.`
      );
    } finally {
      setExitingId(null);
    }
  }

  const liveFirst = livePositions.length > 0;

  function renderRiskStrip(p: PositionRow) {
    const maxLoss = riskAtSl(p);
    const maxGain = gainAtTarget(p);
    const margin = num(p.margin_inr);
    if (maxLoss === null && maxGain === null && margin === null) {
      return (
        <p className="text-[11px] text-terminal-muted">
          Payoff/risk: <span className="font-semibold text-warn">Unavailable</span> — this
          position payload carries no stop-loss, target or margin to derive it from.
        </p>
      );
    }
    return (
      <PayoffRiskStrip maxLossInr={maxLoss} maxGainInr={maxGain} marginInr={margin} />
    );
  }

  function renderTable(rows: PositionRow[], kind: "live" | "paper") {
    const isLive = kind === "live";
    const colCount = isLive ? 12 : 11;
    return (
      <>
        {/* Card layout below sm (H37) */}
        <div className="space-y-2 p-3 sm:hidden">
          {rows.map((p) => {
            const entry = num(p.average_entry_price);
            const ltp = num(p.current_price);
            const sl = num(p.stop_loss_price);
            const tgt = num(p.target_price);
            return (
              <article
                key={p.id}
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
                    <div className="text-[11px] text-terminal-muted font-mono">
                      {p.side} × {p.quantity}
                      {p.holding_mode ? ` · ${p.holding_mode}` : ""}
                    </div>
                  </div>
                  <div className="flex flex-col items-end gap-1">
                    <StatusPill tone={isLive ? "live" : "paper"}>{isLive ? "LIVE" : "PAPER"}</StatusPill>
                    <StatusPill tone={statusTone(p.status)}>{p.status}</StatusPill>
                  </div>
                </div>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] font-mono tabular-nums">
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
                  </dd>
                  <dt className="text-terminal-muted">Target</dt>
                  <dd className="text-right">
                    {tgt !== null ? `${formatInr(tgt)} (${distancePct(tgt, ltp)})` : "Unavailable"}
                  </dd>
                </dl>
                {renderRiskStrip(p)}
                {isLive && p.status === "OPEN" && (
                  <Button
                    variant="live"
                    busy={exitingId === p.id}
                    busyLabel="Exiting…"
                    disabled={exitingId !== null}
                    onClick={() => setExitConfirm(p)}
                    className="w-full"
                  >
                    Exit Live
                  </Button>
                )}
              </article>
            );
          })}
        </div>

        <div className="hidden overflow-x-auto sm:block">
          <table className="w-full min-w-[980px] text-left text-xs font-mono tabular-nums">
            <caption className="sr-only">
              {isLive
                ? "Live broker positions with mark-to-market P&L, stop-loss and target distances, risk at stop-loss, Greeks and expiry"
                : "Paper positions with mark-to-market P&L, stop-loss and target distances and risk at stop-loss"}
            </caption>
            <thead className="terminal-table-head">
              <tr>
                <th scope="col" className="sticky left-0 z-10 bg-terminal-surface px-3 py-2.5">
                  Symbol
                </th>
                <th scope="col" className="px-3 py-2.5">Side / Qty</th>
                <th scope="col" className="px-3 py-2.5">Entry</th>
                <th scope="col" className="px-3 py-2.5">LTP</th>
                <th scope="col" className="px-3 py-2.5">Unrealized P&amp;L</th>
                <th scope="col" className="px-3 py-2.5">Realized P&amp;L</th>
                <th scope="col" className="px-3 py-2.5">SL (dist.)</th>
                <th scope="col" className="px-3 py-2.5">Target (dist.)</th>
                <th scope="col" className="px-3 py-2.5">Risk @ SL</th>
                {isLive && <th scope="col" className="px-3 py-2.5">Δ / Θ</th>}
                <th scope="col" className="px-3 py-2.5">Expiry</th>
                <th scope="col" className="px-3 py-2.5">Status</th>
                {isLive && <th scope="col" className="px-3 py-2.5">Action</th>}
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {rows.map((p) => {
                const entry = num(p.average_entry_price);
                const ltp = num(p.current_price);
                const sl = num(p.stop_loss_price);
                const tgt = num(p.target_price);
                const risk = riskAtSl(p);
                const riskOpen = riskExpandedId === p.id;
                return (
                  <React.Fragment key={p.id}>
                    <tr
                      className={`hover:bg-terminal-surface/60 transition-colors ${
                        isLive ? "border-l-4 border-l-live-border bg-live-bg/30" : ""
                      }`}
                    >
                      <th
                        scope="row"
                        className="sticky left-0 z-10 bg-terminal-panel px-3 py-2 font-semibold text-terminal-text"
                      >
                        <span className="flex flex-wrap items-center gap-1.5">
                          <span>{p.trading_symbol}</span>
                          <StatusPill tone={isLive ? "live" : "paper"}>
                            {isLive ? "LIVE" : "PAPER"}
                          </StatusPill>
                        </span>
                        {(p.strategy_code || p.holding_mode) && (
                          <span className="block text-[10px] font-normal text-terminal-muted">
                            {[p.strategy_code, p.holding_mode].filter(Boolean).join(" · ")}
                          </span>
                        )}
                      </th>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {p.side} × {p.quantity}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {entry !== null ? formatInr(entry) : "Unavailable"}
                      </td>
                      <td className="px-3 py-2 font-semibold text-terminal-text">
                        {ltp !== null ? formatInr(ltp) : "Unavailable"}
                      </td>
                      <td className="px-3 py-2">
                        <SignedPnl value={p.unrealized_pnl_inr} />
                      </td>
                      <td className="px-3 py-2">
                        <SignedPnl value={p.realized_pnl_inr} />
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {sl !== null ? (
                          <>
                            {formatInr(sl)}{" "}
                            <span className="text-terminal-muted">({distancePct(sl, ltp)})</span>
                          </>
                        ) : (
                          "Unavailable"
                        )}
                      </td>
                      <td className="px-3 py-2 text-terminal-secondary">
                        {tgt !== null ? (
                          <>
                            {formatInr(tgt)}{" "}
                            <span className="text-terminal-muted">({distancePct(tgt, ltp)})</span>
                          </>
                        ) : (
                          "Unavailable"
                        )}
                      </td>
                      <td className="px-3 py-2">
                        {risk !== null ? (
                          <span className="font-semibold text-loss">{formatInr(risk, 0)}</span>
                        ) : (
                          <span className="text-terminal-muted">Unavailable</span>
                        )}
                        <button
                          type="button"
                          aria-expanded={riskOpen}
                          onClick={() => setRiskExpandedId(riskOpen ? null : p.id)}
                          className="ml-2 inline-flex min-h-[40px] items-center rounded border border-terminal-border px-2 text-[11px] font-sans font-semibold text-terminal-secondary hover:bg-terminal-surface"
                        >
                          {riskOpen ? "Hide risk" : "Risk"}
                        </button>
                      </td>
                      {isLive && (
                        <td className="px-3 py-2 text-terminal-secondary">
                          Δ {greekLabel(p.delta)} / Θ {greekLabel(p.theta)}
                        </td>
                      )}
                      <td className="px-3 py-2 text-terminal-secondary">
                        <ExpiryCountdown expiryDate={p.expiry_date} />
                      </td>
                      <td className="px-3 py-2">
                        <StatusPill tone={statusTone(p.status)}>{p.status}</StatusPill>
                        {p.exit_reason && (
                          <span className="block text-[10px] text-terminal-muted">{p.exit_reason}</span>
                        )}
                      </td>
                      {isLive && (
                        <td className="px-3 py-2">
                          {p.status === "OPEN" && (
                            <Button
                              variant="live"
                              busy={exitingId === p.id}
                              busyLabel="Exiting…"
                              disabled={exitingId !== null}
                              onClick={() => setExitConfirm(p)}
                            >
                              Exit Live
                            </Button>
                          )}
                        </td>
                      )}
                    </tr>
                    {riskOpen && (
                      <tr className="bg-terminal-surface/40">
                        <td colSpan={colCount} className="px-3 py-2.5">
                          <div className="space-y-1.5">
                            {renderRiskStrip(p)}
                            <p className="text-[11px] font-sans text-terminal-muted">
                              Risk @ SL is |entry − SL| × qty from this row&apos;s payload; it is an
                              estimate at the stop price, not a guaranteed maximum loss (gaps and
                              slippage can exceed it).
                              {p.opened_at ? ` Opened ${p.opened_at}.` : ""}
                            </p>
                          </div>
                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      </>
    );
  }

  function renderSection(kind: "live" | "paper") {
    const isLive = kind === "live";
    const rows = isLive ? livePositions : paperPositions;
    const error = isLive ? liveError : paperError;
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
          <span className="text-[11px] font-mono text-terminal-muted">
            Source: {isLive ? "Broker position book" : "Paper ledger"} · as of{" "}
            {formatIstTime(lastUpdatedMs)}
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
                    className="inline-flex min-h-[40px] items-center rounded-md bg-sky-700 px-3 text-xs font-semibold text-white hover:bg-sky-800"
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
                  message={`Refresh failed — showing last loaded ${isLive ? "live" : "paper"} positions as of ${formatIstTime(lastUpdatedMs)}. ${error}`}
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
              <StaleChip updatedAt={lastUpdatedMs} staleAfterMs={30000} warnAfterMs={15000} />
              <Button variant="outline" onClick={() => void refresh()}>
                Refresh now
              </Button>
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
                  <dt className="text-terminal-muted">LTP (as of {formatIstTime(lastUpdatedMs)})</dt>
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
                <p>
                  The exit executes at the live market price when the broker accepts it; the
                  final P&amp;L can differ from the estimate above. The position closes only
                  when the exit order fills — verify it in the Order Book.
                </p>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
