"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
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

export default function OrdersPage() {
  const [paperOrders, setPaperOrders] = useState<OrderRow[]>([]);
  const [liveOrders, setLiveOrders] = useState<OrderRow[]>([]);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    apiRequest<OrderRow[]>("/paper/orders").then(setPaperOrders).catch(() => {});
    apiRequest<OrderRow[]>("/trading/orders").then(setLiveOrders).catch(() => {});
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-semibold text-white">Order Book</h1>
            <ProvenanceBadge label="PAPER" />
          </div>
          <p className="text-xs text-terminal-muted">
            Segregated Paper and Live order lifecycles with broker reconciliation tracking
          </p>
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono text-sky-300">
            PAPER ORDER BOOK ({paperOrders.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Side</th>
                <th className="px-3 py-2">Filled/Qty</th>
                <th className="px-3 py-2">Status</th>
                <th className="px-3 py-2">Created</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {paperOrders.map((o) => (
                <tr key={o.id}>
                  <td className="px-3 py-2 text-white">{o.trading_symbol}</td>
                  <td className="px-3 py-2">{o.side}</td>
                  <td className="px-3 py-2">
                    {o.filled_quantity}/{o.quantity}
                  </td>
                  <td className="px-3 py-2 text-emerald-300">{o.status}</td>
                  <td className="px-3 py-2 text-terminal-muted">{o.created_at}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono text-rose-300">
            LIVE BROKER ORDERS ({liveOrders.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Broker Order ID</th>
                <th className="px-3 py-2">Side</th>
                <th className="px-3 py-2">Filled/Qty</th>
                <th className="px-3 py-2">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {liveOrders.length === 0 ? (
                <tr>
                  <td colSpan={5} className="px-3 py-4 text-center text-terminal-muted">
                    No live orders placed.
                  </td>
                </tr>
              ) : (
                liveOrders.map((o) => (
                  <tr key={o.id}>
                    <td className="px-3 py-2 text-white">{o.trading_symbol}</td>
                    <td className="px-3 py-2">{o.broker_order_id || "-"}</td>
                    <td className="px-3 py-2">{o.side}</td>
                    <td className="px-3 py-2">
                      {o.filled_quantity}/{o.quantity}
                    </td>
                    <td className="px-3 py-2">{o.status}</td>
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
