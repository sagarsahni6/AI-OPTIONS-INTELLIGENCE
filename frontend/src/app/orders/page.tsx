"use client";

import React, { useEffect, useState } from "react";
import { RefreshCw } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface OrderRow {
  id: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  filled_quantity: number;
  status: string;
  created_at: string;
  broker_order_id?: string | null;
}

const CANCELLABLE_LIVE_STATUSES = new Set([
  "PENDING_SUBMIT",
  "SUBMITTED",
  "OPEN",
  "PARTIAL",
  "UNCERTAIN_RECONCILE",
]);

export default function OrdersPage() {
  const { activeProvenance } = useTerminal();
  const [paperOrders, setPaperOrders] = useState<OrderRow[]>([]);
  const [liveOrders, setLiveOrders] = useState<OrderRow[]>([]);
  const [authenticated, setAuthenticated] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function refresh() {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) return;
    apiRequest<OrderRow[]>("/paper/orders").then(setPaperOrders).catch(() => {});
    apiRequest<OrderRow[]>("/trading/orders").then(setLiveOrders).catch(() => {});
  }

  useEffect(() => {
    refresh();
  }, []);

  async function reconcileLive() {
    setBusy(true);
    setNotice(null);
    try {
      const res = await apiRequest<{ checked: number; updated: number; fills_recorded: number }>(
        "/trading/reconcile",
        { method: "POST" }
      );
      setNotice(
        `Reconciled ${res.checked} live order(s): ${res.updated} status updates, ${res.fills_recorded} fills recorded.`
      );
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Reconciliation failed");
    } finally {
      setBusy(false);
    }
  }

  async function cancelLiveOrder(orderId: string) {
    setBusy(true);
    setNotice(null);
    try {
      const res = await apiRequest<{ status: string; broker_accepted: boolean }>(
        `/trading/orders/${orderId}/cancel`,
        { method: "POST" }
      );
      setNotice(`Order cancel result: ${res.status} (broker_accepted=${res.broker_accepted}).`);
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Cancel request failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Order Book"
          subtitle="Segregated Paper and Live order lifecycles with broker reconciliation tracking"
          badge={<ProvenanceBadge label={activeProvenance} />}
          actions={
            authenticated && (
              <button
                type="button"
                onClick={reconcileLive}
                disabled={busy}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface disabled:opacity-50 text-xs font-semibold text-terminal-secondary shadow-panel transition-colors"
              >
                <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                <span>Reconcile Live Orders</span>
              </button>
            )
          }
        />

        {!authenticated && (
          <NoticeBanner
            message="Sign in on /login to inspect Paper and Live order books."
            tone="warning"
          />
        )}
        {notice && <NoticeBanner message={notice} tone="info" />}

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border bg-sky-50/70 text-xs font-mono font-semibold text-sky-800">
            PAPER ORDER BOOK ({paperOrders.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Side</th>
                <th className="px-3 py-2.5">Filled/Qty</th>
                <th className="px-3 py-2.5">Status</th>
                <th className="px-3 py-2.5">Created</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {paperOrders.length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-3 py-6 text-center text-terminal-muted font-sans">
                    No paper orders recorded.
                  </td>
                </tr>
              ) : (
                paperOrders.map((o) => (
                  <tr key={o.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {o.trading_symbol}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{o.side}</td>
                    <td className="px-3 py-2 text-terminal-secondary">
                      {o.filled_quantity}/{o.quantity}
                    </td>
                    <td className="px-3 py-2 font-semibold text-emerald-700">{o.status}</td>
                    <td className="px-3 py-2 text-terminal-muted">{o.created_at}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border bg-rose-50/70 text-xs font-mono font-semibold text-rose-800">
            LIVE BROKER ORDERS ({liveOrders.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Broker Order ID</th>
                <th className="px-3 py-2.5">Side</th>
                <th className="px-3 py-2.5">Filled/Qty</th>
                <th className="px-3 py-2.5">Status</th>
                <th className="px-3 py-2.5">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {liveOrders.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-6 text-center text-terminal-muted font-sans">
                    No live orders placed.
                  </td>
                </tr>
              ) : (
                liveOrders.map((o) => (
                  <tr key={o.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {o.trading_symbol}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">
                      {o.broker_order_id || "-"}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{o.side}</td>
                    <td className="px-3 py-2 text-terminal-secondary">
                      {o.filled_quantity}/{o.quantity}
                    </td>
                    <td className="px-3 py-2 font-semibold text-terminal-text">{o.status}</td>
                    <td className="px-3 py-2">
                      {CANCELLABLE_LIVE_STATUSES.has(o.status) && o.broker_order_id && (
                        <button
                          type="button"
                          onClick={() => cancelLiveOrder(o.id)}
                          disabled={busy}
                          className="px-2 py-0.5 rounded bg-rose-700 hover:bg-rose-800 disabled:opacity-50 text-white text-[11px] font-sans font-medium"
                        >
                          Cancel
                        </button>
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
