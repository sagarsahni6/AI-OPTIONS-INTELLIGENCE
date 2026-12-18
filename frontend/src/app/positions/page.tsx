"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader, pnlTone } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream } from "@/hooks/useLiveStream";
import { useUserPositionsChannel } from "@/hooks/useUserPositionsChannel";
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
  const { activeProvenance } = useTerminal();
  const [paperPositions, setPaperPositions] = useState<PositionRow[]>([]);
  const [livePositions, setLivePositions] = useState<PositionRow[]>([]);
  const [authenticated, setAuthenticated] = useState(true);
  const [notice, setNotice] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) return;
    apiRequest<PositionRow[]>("/paper/positions").then(setPaperPositions).catch(() => {});
    apiRequest<PositionRow[]>("/trading/positions").then(setLivePositions).catch(() => {});
  }, []);

  const handlePositionsStream = useCallback(() => {
    void refresh();
  }, [refresh]);

  const posChannel = useUserPositionsChannel();
  const streamChannels = useMemo(() => (posChannel ? [posChannel] : []), [posChannel]);
  const { connected: wsConnected } = useLiveStream(streamChannels, {
    onMessage: handlePositionsStream,
  });

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => {
      void refresh();
    }, 12000);
    return () => window.clearInterval(timer);
  }, [refresh]);

  async function exitLivePosition(positionId: string) {
    setNotice(null);
    try {
      const res = await apiRequest<{ status: string; broker_order_id?: string | null }>(
        `/trading/positions/${positionId}/exit`,
        { method: "POST" }
      );
      setNotice(
        `Live exit submitted (status=${res.status}${res.broker_order_id ? `, order=${res.broker_order_id}` : ""}).`
      );
      await refresh();
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to exit live position");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Open Positions"
          subtitle="Segregated view of Paper and Live broker positions with MTM P&L and emergency exit controls"
          badge={
            <>
              <ProvenanceBadge label={activeProvenance} />
              <span
                className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  wsConnected
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                    : "border-slate-200 bg-slate-100 text-slate-700"
                }`}
              >
                {wsConnected ? "WS LIVE" : "REST"}
              </span>
            </>
          }
        />

        {!authenticated && (
          <NoticeBanner
            message="Sign in on /login to inspect Paper and Live positions."
            tone="warning"
          />
        )}
        {notice && <NoticeBanner message={notice} tone="info" />}

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border bg-sky-50/70 text-xs font-mono font-semibold text-sky-800">
            PAPER POSITIONS ({paperPositions.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Side</th>
                <th className="px-3 py-2.5">Qty</th>
                <th className="px-3 py-2.5">Entry</th>
                <th className="px-3 py-2.5">LTP</th>
                <th className="px-3 py-2.5">Unrealized</th>
                <th className="px-3 py-2.5">Realized</th>
                <th className="px-3 py-2.5">Status</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {paperPositions.length === 0 ? (
                <tr>
                  <td colSpan={8} className="px-3 py-6 text-center text-terminal-muted font-sans">
                    No paper positions recorded.
                  </td>
                </tr>
              ) : (
                paperPositions.map((p) => (
                  <tr key={p.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {p.trading_symbol}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{p.side}</td>
                    <td className="px-3 py-2 text-terminal-secondary">{p.quantity}</td>
                    <td className="px-3 py-2 text-terminal-secondary">₹{p.average_entry_price}</td>
                    <td className="px-3 py-2 text-sky-700 font-semibold">₹{p.current_price}</td>
                    <td className={`px-3 py-2 font-semibold ${pnlTone(p.unrealized_pnl_inr)}`}>
                      ₹{p.unrealized_pnl_inr}
                    </td>
                    <td className={`px-3 py-2 font-semibold ${pnlTone(p.realized_pnl_inr)}`}>
                      ₹{p.realized_pnl_inr}
                    </td>
                    <td className="px-3 py-2 text-sky-700 font-semibold">{p.status}</td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border bg-rose-50/70 text-xs font-mono font-semibold text-rose-800">
            LIVE BROKER POSITIONS ({livePositions.length})
          </div>
          <table className="w-full text-left text-xs font-mono tabular-nums">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Symbol</th>
                <th className="px-3 py-2.5">Side</th>
                <th className="px-3 py-2.5">Qty</th>
                <th className="px-3 py-2.5">Entry</th>
                <th className="px-3 py-2.5">LTP</th>
                <th className="px-3 py-2.5">Status</th>
                <th className="px-3 py-2.5">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {livePositions.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-3 py-6 text-center text-terminal-muted font-sans">
                    No live positions (live execution locked by default).
                  </td>
                </tr>
              ) : (
                livePositions.map((p) => (
                  <tr key={p.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {p.trading_symbol}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">{p.side}</td>
                    <td className="px-3 py-2 text-terminal-secondary">{p.quantity}</td>
                    <td className="px-3 py-2 text-terminal-secondary">₹{p.average_entry_price}</td>
                    <td className="px-3 py-2 text-terminal-secondary">₹{p.current_price}</td>
                    <td className="px-3 py-2 font-semibold text-terminal-text">{p.status}</td>
                    <td className="px-3 py-2">
                      {p.status === "OPEN" && (
                        <button
                          type="button"
                          onClick={() => exitLivePosition(p.id)}
                          className="px-2 py-0.5 rounded bg-rose-700 hover:bg-rose-800 text-white text-[11px] font-sans font-medium"
                        >
                          Exit Live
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
