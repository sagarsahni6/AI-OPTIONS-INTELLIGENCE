"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface PositionRow {
  id: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  average_entry_price: string;
  current_price: string;
  realized_pnl_inr: string;
  unrealized_pnl_inr: string;
  status: string;
}

export default function PositionsPage() {
  const [paperPositions, setPaperPositions] = useState<PositionRow[]>([]);
  const [livePositions, setLivePositions] = useState<PositionRow[]>([]);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    apiRequest<PositionRow[]>("/paper/positions").then(setPaperPositions).catch(() => {});
    apiRequest<PositionRow[]>("/trading/positions").then(setLivePositions).catch(() => {});
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-semibold text-white">Open Positions</h1>
            <ProvenanceBadge label="PAPER" />
          </div>
          <p className="text-xs text-terminal-muted">
            Segregated view of Paper and Live broker positions with MTM P&amp;L
          </p>
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono text-sky-300">
            PAPER POSITIONS ({paperPositions.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Side</th>
                <th className="px-3 py-2">Qty</th>
                <th className="px-3 py-2">Entry</th>
                <th className="px-3 py-2">LTP</th>
                <th className="px-3 py-2">Realized</th>
                <th className="px-3 py-2">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {paperPositions.map((p) => (
                <tr key={p.id}>
                  <td className="px-3 py-2 text-white">{p.trading_symbol}</td>
                  <td className="px-3 py-2">{p.side}</td>
                  <td className="px-3 py-2">{p.quantity}</td>
                  <td className="px-3 py-2">₹{p.average_entry_price}</td>
                  <td className="px-3 py-2">₹{p.current_price}</td>
                  <td className="px-3 py-2">₹{p.realized_pnl_inr}</td>
                  <td className="px-3 py-2 text-sky-300">{p.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono text-rose-300">
            LIVE BROKER POSITIONS ({livePositions.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Symbol</th>
                <th className="px-3 py-2">Side</th>
                <th className="px-3 py-2">Qty</th>
                <th className="px-3 py-2">Entry</th>
                <th className="px-3 py-2">LTP</th>
                <th className="px-3 py-2">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {livePositions.length === 0 ? (
                <tr>
                  <td colSpan={6} className="px-3 py-4 text-center text-terminal-muted">
                    No live positions (live execution locked by default).
                  </td>
                </tr>
              ) : (
                livePositions.map((p) => (
                  <tr key={p.id}>
                    <td className="px-3 py-2 text-white">{p.trading_symbol}</td>
                    <td className="px-3 py-2">{p.side}</td>
                    <td className="px-3 py-2">{p.quantity}</td>
                    <td className="px-3 py-2">₹{p.average_entry_price}</td>
                    <td className="px-3 py-2">₹{p.current_price}</td>
                    <td className="px-3 py-2">{p.status}</td>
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
