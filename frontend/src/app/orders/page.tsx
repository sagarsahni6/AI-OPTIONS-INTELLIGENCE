"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, RefreshCw, X } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import {
  Button,
  EmptyState,
  NoticeBanner,
  PageHeader,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatusPill,
  type NoticeTone,
  type PillTone,
} from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime } from "@/lib/format";
import { useNow, usePolling } from "@/lib/polling";

interface OrderRow {
  id: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  filled_quantity: number;
  status: string;
  created_at: string;
  broker_order_id?: string | null;
  order_type?: string;
  average_fill_price?: string | null;
  product_type?: string;
  rejection_reason?: string | null;
}

const CANCELLABLE_LIVE_STATUSES = new Set([
  "PENDING_SUBMIT",
  "SUBMITTED",
  "OPEN",
  "PARTIAL",
  "UNCERTAIN_RECONCILE",
]);

function statusTone(status: string): PillTone {
  if (status === "FILLED" || status === "COMPLETE") return "profit";
  if (status === "REJECTED" || status === "CANCELLED" || status === "EXPIRED") return "loss";
  if (status === "PARTIAL" || status === "UNCERTAIN_RECONCILE") return "warn";
  if (status === "OPEN" || status === "SUBMITTED" || status === "PENDING_SUBMIT") return "info";
  return "neutral";
}

function statusLabel(status: string): string {
  switch (status) {
    case "FILLED":
    case "COMPLETE":
      return `${status} — fully executed`;
    case "PARTIAL":
      return "PARTIAL — partly filled, remainder working";
    case "OPEN":
    case "SUBMITTED":
      return `${status} — working at broker`;
    case "PENDING_SUBMIT":
      return "PENDING_SUBMIT — not yet at broker";
    case "UNCERTAIN_RECONCILE":
      return "UNCERTAIN — reconcile to verify";
    case "REJECTED":
      return "REJECTED — no fill";
    case "CANCELLED":
      return "CANCELLED — broker confirmed";
    default:
      return status;
  }
}

function formatCreatedIst(iso: string): string {
  const ms = new Date(iso).getTime();
  if (!Number.isFinite(ms)) return iso;
  return `${new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(ms))} IST`;
}

function orderAnchorId(o: OrderRow): string {
  return `order-${o.broker_order_id || o.id}`;
}

export default function OrdersPage() {
  const { activeProvenance } = useTerminal();
  const [paperOrders, setPaperOrders] = useState<OrderRow[]>([]);
  const [liveOrders, setLiveOrders] = useState<OrderRow[]>([]);
  const [authenticated, setAuthenticated] = useState(true);
  const [loading, setLoading] = useState(true);
  const [paperError, setPaperError] = useState<string | null>(null);
  const [liveError, setLiveError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [noticeTone, setNoticeTone] = useState<NoticeTone>("info");
  const [busy, setBusy] = useState(false);
  const [cancelConfirm, setCancelConfirm] = useState<OrderRow | null>(null);
  const [cancellingId, setCancellingId] = useState<string | null>(null);
  const [cancelWarning, setCancelWarning] = useState<string | null>(null);
  const [cancelWarningOrderId, setCancelWarningOrderId] = useState<string | null>(null);
  const [lastUpdatedMs, setLastUpdatedMs] = useState<number | null>(null);
  const [highlighted, setHighlighted] = useState<Record<string, number>>({});
  const [focusAnchor, setFocusAnchor] = useState<string | null>(null);
  const prevOrdersRef = useRef<Map<string, { filled: number; status: string }>>(new Map());
  const firstLoadRef = useRef(true);
  const now = useNow(5000);

  const refresh = useCallback(async () => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) {
      setLoading(false);
      return;
    }
    const [paper, live] = await Promise.allSettled([
      apiRequest<OrderRow[]>("/paper/orders"),
      apiRequest<OrderRow[]>("/trading/orders"),
    ]);

    const nextHighlights: Record<string, number> = {};
    const track = (rows: OrderRow[]) => {
      for (const o of rows) {
        const prev = prevOrdersRef.current.get(o.id);
        if (
          !firstLoadRef.current &&
          prev &&
          (o.filled_quantity > prev.filled ||
            (o.status === "FILLED" && prev.status !== "FILLED"))
        ) {
          nextHighlights[o.id] = Date.now();
        }
        prevOrdersRef.current.set(o.id, { filled: o.filled_quantity, status: o.status });
      }
    };

    if (paper.status === "fulfilled") {
      track(paper.value);
      setPaperOrders(paper.value);
      setPaperError(null);
    } else {
      setPaperError(
        paper.reason instanceof Error ? paper.reason.message : "Failed to load paper orders"
      );
    }
    if (live.status === "fulfilled") {
      track(live.value);
      setLiveOrders(live.value);
      setLiveError(null);
    } else {
      setLiveError(
        live.reason instanceof Error ? live.reason.message : "Failed to load live orders"
      );
    }
    if (Object.keys(nextHighlights).length > 0) {
      setHighlighted((prev) => ({ ...prev, ...nextHighlights }));
    }
    firstLoadRef.current = false;
    if (paper.status === "fulfilled" || live.status === "fulfilled") {
      setLastUpdatedMs(Date.now());
    }
    setLoading(false);
  }, []);

  usePolling(refresh, 10000);

  // Deep-link focus: /orders#order-<broker_order_id> highlights and scrolls to the row.
  useEffect(() => {
    const applyHash = () => {
      const hash = window.location.hash.replace(/^#/, "");
      setFocusAnchor(hash || null);
      if (hash) {
        window.setTimeout(() => {
          document.getElementById(hash)?.scrollIntoView({ block: "center" });
        }, 150);
      }
    };
    applyHash();
    window.addEventListener("hashchange", applyHash);
    return () => window.removeEventListener("hashchange", applyHash);
  }, []);

  useEffect(() => {
    if (!focusAnchor) return;
    const t = window.setTimeout(() => {
      document.getElementById(focusAnchor)?.scrollIntoView({ block: "center" });
    }, 100);
    return () => window.clearTimeout(t);
  }, [focusAnchor, liveOrders, paperOrders]);

  async function reconcileLive() {
    if (busy) return;
    setBusy(true);
    setNotice(null);
    try {
      const res = await apiRequest<{ checked: number; updated: number; fills_recorded: number }>(
        "/trading/reconcile",
        { method: "POST" }
      );
      setNoticeTone("success");
      setNotice(
        `Reconciliation complete: checked ${res.checked} live order(s), ${res.updated} status update(s), ${res.fills_recorded} fill(s) recorded.`
      );
      await refresh();
    } catch (e) {
      setNoticeTone("error");
      setNotice(
        `Reconciliation failed — order states below may be stale: ${
          e instanceof Error ? e.message : "Reconciliation failed"
        }`
      );
    } finally {
      setBusy(false);
    }
  }

  async function cancelLiveOrder(order: OrderRow) {
    if (cancellingId) return;
    setCancellingId(order.id);
    setNotice(null);
    try {
      const res = await apiRequest<{ status: string; broker_accepted: boolean }>(
        `/trading/orders/${order.id}/cancel`,
        { method: "POST" }
      );
      setCancelConfirm(null);
      if (res.broker_accepted) {
        setCancelWarning(null);
        setCancelWarningOrderId(null);
        setNoticeTone("success");
        setNotice(
          `Cancel accepted by broker for ${order.trading_symbol} (status ${res.status}). The order is cancelled only once its row below shows CANCELLED.`
        );
      } else {
        // Persistent warning: a non-accepted cancel is NOT a cancelled order.
        setCancelWarningOrderId(orderAnchorId(order));
        setCancelWarning(
          `Cancel NOT accepted — order may still fill. ${order.trading_symbol} (${order.side} ${order.filled_quantity}/${order.quantity}, broker order ${order.broker_order_id || "—"}) returned status ${res.status} with broker_accepted=false. Reconcile and re-check before assuming it is cancelled.`
        );
      }
      await refresh();
    } catch (e) {
      setNoticeTone("error");
      setNotice(
        `Cancel request failed for ${order.trading_symbol} — no cancel was confirmed: ${
          e instanceof Error ? e.message : "Cancel request failed"
        } The order may still be working — reconcile to verify.`
      );
    } finally {
      setCancellingId(null);
    }
  }

  function isHighlighted(o: OrderRow): boolean {
    const at = highlighted[o.id];
    return at !== undefined && now - at < 60000;
  }

  function renderOrderCard(o: OrderRow, kind: "live" | "paper") {
    const isLive = kind === "live";
    const anchor = orderAnchorId(o);
    return (
      <article
        key={o.id}
        id={anchor}
        className={`rounded-lg border p-3 space-y-2 ${
          isLive ? "border-live-border bg-live-bg/40 border-l-4" : "border-paper-border bg-paper-bg/40 border-l-4"
        } ${focusAnchor === anchor ? "ring-2 ring-sky-600" : ""} ${
          isHighlighted(o) ? "ring-2 ring-profit-border bg-profit-bg/50" : ""
        }`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="min-w-0">
            <div className="font-mono font-semibold text-terminal-text break-words">{o.trading_symbol}</div>
            <div className="text-[11px] font-mono text-terminal-muted">
              {o.side} {o.filled_quantity}/{o.quantity}
              {o.order_type ? ` · ${o.order_type}` : ""}
            </div>
          </div>
          <div className="flex flex-col items-end gap-1">
            <StatusPill tone={isLive ? "live" : "paper"}>{isLive ? "LIVE" : "PAPER"}</StatusPill>
            <StatusPill tone={statusTone(o.status)}>{o.status}</StatusPill>
            {isHighlighted(o) && <StatusPill tone="profit">NEW FILL</StatusPill>}
          </div>
        </div>
        <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11px] font-mono tabular-nums">
          <dt className="text-terminal-muted">Avg fill</dt>
          <dd className="text-right">
            {o.average_fill_price ? formatInr(o.average_fill_price) : "—"}
          </dd>
          <dt className="text-terminal-muted">Created</dt>
          <dd className="text-right">{formatCreatedIst(o.created_at)}</dd>
          {isLive && (
            <>
              <dt className="text-terminal-muted">Broker order</dt>
              <dd className="text-right break-all">{o.broker_order_id || "—"}</dd>
            </>
          )}
        </dl>
        <p className="text-[11px] text-terminal-secondary">{statusLabel(o.status)}</p>
        {isLive && CANCELLABLE_LIVE_STATUSES.has(o.status) && o.broker_order_id && (
          <Button
            variant="danger"
            busy={cancellingId === o.id}
            busyLabel="Cancelling…"
            disabled={cancellingId !== null}
            onClick={() => setCancelConfirm(o)}
            className="w-full"
          >
            Cancel live order
          </Button>
        )}
      </article>
    );
  }

  function renderSection(kind: "live" | "paper") {
    const isLive = kind === "live";
    const rows = isLive ? liveOrders : paperOrders;
    const error = isLive ? liveError : paperError;
    return (
      <section
        key={kind}
        aria-label={isLive ? "Live broker orders" : "Paper orders"}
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
                  {isLive ? "Live broker orders" : "Paper order book"} ({rows.length})
                </span>
              </span>
            }
          />
          <span className="text-[11px] font-mono text-terminal-muted">
            Source: {isLive ? "Broker order book" : "Paper ledger"} · as of {formatIstTime(lastUpdatedMs)}
          </span>
        </div>

        {loading ? (
          <div className="p-4">
            <SkeletonRows rows={3} />
          </div>
        ) : error && rows.length === 0 ? (
          <div className="p-4">
            <PanelError
              message={`${isLive ? "Live" : "Paper"} orders failed to load: ${error}`}
              onRetry={() => void refresh()}
            />
          </div>
        ) : rows.length === 0 ? (
          <div className="p-4">
            <EmptyState
              title={isLive ? "No live orders placed" : "No paper orders recorded"}
              description={
                isLive
                  ? "No live broker orders exist yet. Approved live executions will appear here with their broker order IDs."
                  : "No simulated orders yet. Place one from Paper Trading to see its lifecycle here."
              }
            />
          </div>
        ) : (
          <>
            {error && (
              <div className="px-4 pt-3">
                <PanelError
                  message={`Refresh failed — showing last loaded ${isLive ? "live" : "paper"} orders as of ${formatIstTime(lastUpdatedMs)}. ${error}`}
                  onRetry={() => void refresh()}
                />
              </div>
            )}
            <div className="space-y-2 p-3 sm:hidden">{rows.map((o) => renderOrderCard(o, kind))}</div>
            <div className="hidden overflow-x-auto sm:block">
              <table className="w-full min-w-[860px] text-left text-xs font-mono tabular-nums">
                <caption className="sr-only">
                  {isLive
                    ? "Live broker orders with fill quantity, average fill price, status and cancel actions"
                    : "Paper orders with fill quantity, average fill price and status"}
                </caption>
                <thead className="terminal-table-head">
                  <tr>
                    <th scope="col" className="sticky left-0 z-10 bg-terminal-surface px-3 py-2.5">
                      Symbol
                    </th>
                    {isLive && (
                      <th scope="col" className="px-3 py-2.5">Broker Order ID</th>
                    )}
                    <th scope="col" className="px-3 py-2.5">Side</th>
                    <th scope="col" className="px-3 py-2.5">Type</th>
                    <th scope="col" className="px-3 py-2.5">Filled/Qty</th>
                    <th scope="col" className="px-3 py-2.5">Avg Fill</th>
                    <th scope="col" className="px-3 py-2.5">Status</th>
                    <th scope="col" className="px-3 py-2.5">Created</th>
                    {isLive && <th scope="col" className="px-3 py-2.5">Action</th>}
                  </tr>
                </thead>
                <tbody className="divide-y divide-terminal-border">
                  {rows.map((o) => {
                    const anchor = orderAnchorId(o);
                    const fresh = isHighlighted(o);
                    return (
                      <tr
                        key={o.id}
                        id={anchor}
                        className={`hover:bg-terminal-surface/60 transition-colors ${
                          isLive ? "border-l-4 border-l-live-border bg-live-bg/30" : ""
                        } ${focusAnchor === anchor ? "outline outline-2 outline-sky-600" : ""} ${
                          fresh ? "bg-profit-bg/60" : ""
                        }`}
                      >
                        <th
                          scope="row"
                          className="sticky left-0 z-10 bg-terminal-panel px-3 py-2 font-semibold text-terminal-text"
                        >
                          <span className="flex flex-wrap items-center gap-1.5">
                            <span>{o.trading_symbol}</span>
                            {fresh && <StatusPill tone="profit">NEW FILL</StatusPill>}
                          </span>
                        </th>
                        {isLive && (
                          <td className="px-3 py-2 text-terminal-secondary">{o.broker_order_id || "—"}</td>
                        )}
                        <td className="px-3 py-2 text-terminal-secondary">{o.side}</td>
                        <td className="px-3 py-2 text-terminal-secondary">{o.order_type || "—"}</td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          {o.filled_quantity}/{o.quantity}
                        </td>
                        <td className="px-3 py-2 text-terminal-secondary">
                          {o.average_fill_price ? formatInr(o.average_fill_price) : "—"}
                        </td>
                        <td className="px-3 py-2">
                          <StatusPill tone={statusTone(o.status)}>{o.status}</StatusPill>
                          <span className="block text-[10px] font-sans text-terminal-muted">
                            {statusLabel(o.status)}
                          </span>
                          {o.rejection_reason && (
                            <span className="block text-[10px] font-sans text-loss">{o.rejection_reason}</span>
                          )}
                        </td>
                        <td className="px-3 py-2 text-terminal-muted">{formatCreatedIst(o.created_at)}</td>
                        {isLive && (
                          <td className="px-3 py-2">
                            {CANCELLABLE_LIVE_STATUSES.has(o.status) && o.broker_order_id && (
                              <Button
                                variant="danger"
                                busy={cancellingId === o.id}
                                busyLabel="Cancelling…"
                                disabled={cancellingId !== null}
                                onClick={() => setCancelConfirm(o)}
                              >
                                Cancel
                              </Button>
                            )}
                          </td>
                        )}
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </>
        )}
      </section>
    );
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Order Book"
          subtitle="Segregated Paper and Live order lifecycles with broker reconciliation tracking"
          badge={<ProvenanceBadge label={activeProvenance} />}
          actions={
            <>
              <StaleChip updatedAt={lastUpdatedMs} staleAfterMs={25000} warnAfterMs={12000} />
              <span className="text-[11px] font-mono text-terminal-muted">auto-refresh 10s</span>
              {authenticated && (
                <Button variant="outline" busy={busy} busyLabel="Reconciling…" onClick={() => void reconcileLive()}>
                  <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                  <span>Reconcile Live Orders</span>
                </Button>
              )}
            </>
          }
        />

        {!authenticated && (
          <NoticeBanner message="Sign in to inspect Paper and Live order books." tone="warning" showSignIn />
        )}
        {notice && <NoticeBanner message={notice} tone={noticeTone} />}

        {cancelWarning && (
          <div
            role="alert"
            className="flex flex-wrap items-start justify-between gap-2 rounded-lg border border-loss-border bg-loss-bg px-3.5 py-2.5 text-xs text-loss"
          >
            <div className="flex items-start gap-2 min-w-0">
              <AlertCircle className="w-4 h-4 shrink-0 mt-0.5" aria-hidden="true" />
              <span className="font-semibold">{cancelWarning}</span>
            </div>
            <div className="flex flex-wrap items-center gap-2 shrink-0">
              {cancelWarningOrderId && (
                <a
                  href={`#${cancelWarningOrderId}`}
                  className="inline-flex min-h-[40px] items-center rounded-md border border-loss-border bg-terminal-panel px-2.5 text-[11px] font-semibold text-loss"
                >
                  View order
                </a>
              )}
              <Button variant="danger" busy={busy} busyLabel="Reconciling…" onClick={() => void reconcileLive()}>
                <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Reconcile now</span>
              </Button>
              <button
                type="button"
                onClick={() => setCancelWarning(null)}
                aria-label="Dismiss cancel warning"
                className="inline-flex min-h-[40px] min-w-[40px] items-center justify-center rounded-md border border-loss-border bg-terminal-panel text-loss"
              >
                <X className="w-4 h-4" aria-hidden="true" />
              </button>
            </div>
          </div>
        )}

        {renderSection("live")}
        {renderSection("paper")}

        <ConfirmAction
          open={cancelConfirm !== null}
          tone="danger"
          title="Cancel LIVE order?"
          confirmLabel="Send cancel to broker"
          cancelLabel="Keep order working"
          busy={cancellingId !== null}
          requireCheckboxLabel="I understand the order may still fill until the broker confirms the cancel."
          onCancel={() => setCancelConfirm(null)}
          onConfirm={() => {
            if (cancelConfirm) void cancelLiveOrder(cancelConfirm);
          }}
          body={
            cancelConfirm ? (
              <div className="space-y-3">
                <p>
                  This sends a cancel request to the broker for the live order below. The order
                  is only cancelled once the broker accepts — it may still fill until then.
                </p>
                <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
                  <dt className="text-terminal-muted">Symbol</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {cancelConfirm.trading_symbol}
                  </dd>
                  <dt className="text-terminal-muted">Side / Filled-Qty</dt>
                  <dd className="font-semibold text-terminal-text text-right">
                    {cancelConfirm.side} {cancelConfirm.filled_quantity}/{cancelConfirm.quantity}
                  </dd>
                  <dt className="text-terminal-muted">Type</dt>
                  <dd className="text-right">{cancelConfirm.order_type || "—"}</dd>
                  <dt className="text-terminal-muted">Avg fill</dt>
                  <dd className="text-right">
                    {cancelConfirm.average_fill_price
                      ? formatInr(cancelConfirm.average_fill_price)
                      : "—"}
                  </dd>
                  <dt className="text-terminal-muted">Status</dt>
                  <dd className="text-right">{statusLabel(cancelConfirm.status)}</dd>
                  <dt className="text-terminal-muted">Broker order ID</dt>
                  <dd className="text-right">{cancelConfirm.broker_order_id || "—"}</dd>
                  <dt className="text-terminal-muted">Created</dt>
                  <dd className="text-right">{formatCreatedIst(cancelConfirm.created_at)}</dd>
                  <dt className="text-terminal-muted">Data as of</dt>
                  <dd className="text-right">{formatIstTime(lastUpdatedMs)}</dd>
                </dl>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
