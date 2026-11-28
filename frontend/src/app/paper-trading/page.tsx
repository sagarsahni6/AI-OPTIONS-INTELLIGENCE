"use client";

import React, { useEffect, useState } from "react";
import { Activity, RotateCcw } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface PaperAccount {
  initial_capital_inr: string;
  cash_balance_inr: string;
  reserved_margin_inr: string;
  available_funds_inr: string;
  realized_pnl_inr: string;
  total_charges_inr: string;
}

interface PaperOrderRow {
  id: string;
  trading_symbol: string;
  side: string;
  order_type: string;
  quantity: number;
  filled_quantity: number;
  average_fill_price: string | null;
  status: string;
  created_at: string;
}

interface PaperPositionRow {
  id: string;
  trading_symbol: string;
  side: string;
  quantity: number;
  average_entry_price: string;
  current_price: string;
  stop_loss_price: string | null;
  target_price: string | null;
  unrealized_pnl_inr: string;
  status: string;
}

export default function PaperTradingPage() {
  const [account, setAccount] = useState<PaperAccount | null>(null);
  const [orders, setOrders] = useState<PaperOrderRow[]>([]);
  const [positions, setPositions] = useState<PaperPositionRow[]>([]);
  const [symbol, setSymbol] = useState("");
  const [stopLoss, setStopLoss] = useState("");
  const [target, setTarget] = useState("");
  const [ready, setReady] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);

  async function refresh() {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to simulate trades in the isolated Paper Trading engine.");
      return;
    }
    try {
      const [acc, ords, poss, chain] = await Promise.all([
        apiRequest<PaperAccount>("/paper/account"),
        apiRequest<PaperOrderRow[]>("/paper/orders"),
        apiRequest<PaperPositionRow[]>("/paper/positions"),
        apiRequest<{
          strikes: Array<{
            is_atm: boolean;
            CE?: { trading_symbol: string; ltp: string; ask_price: string | null };
          }>;
        }>("/market/options/chain?underlying=NIFTY"),
      ]);
      setAccount(acc);
      setOrders(ords);
      setPositions(poss);
      const atm = chain.strikes.find((s) => s.is_atm);
      if (atm?.CE?.trading_symbol) {
        setSymbol(atm.CE.trading_symbol);
        const entry = Number(atm.CE.ask_price || atm.CE.ltp);
        if (entry > 10) {
          const sl = Math.round((entry - 2.0) * 20) / 20;
          const tgt = Math.round((entry + 5.0) * 20) / 20;
          setStopLoss(sl.toFixed(2));
          setTarget(tgt.toFixed(2));
        }
      }
      setReady(true);
    } catch (e) {
      setNotice(e instanceof Error ? e.message : "Failed to load paper trading state");
    }
  }

  useEffect(() => {
    refresh();
  }, []);

  async function submitOrder(e: React.FormEvent) {
    e.preventDefault();
    setNotice(null);
    try {
      const res = await apiRequest<{ status: string; trading_symbol: string }>("/paper/orders", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: symbol,
          side: "BUY",
          order_type: "MARKET",
          lots: 1,
          stop_loss_price: stopLoss,
          target_price: target,
        }),
      });
      setNotice(`Paper order ${res.status} for ${res.trading_symbol}.`);
      await refresh();
    } catch (err) {
      setNotice(err instanceof Error ? err.message : "Paper order blocked");
    }
  }

  async function exitPos(id: string) {
    await apiRequest(`/paper/positions/${id}/exit`, { method: "POST" });
    await refresh();
  }

  async function resetAcc() {
    await apiRequest("/paper/reset", { method: "POST" });
    setNotice("Paper account reset to ₹50,000.00.");
    await refresh();
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Paper Trading Engine</h1>
              <ProvenanceBadge label="PAPER" />
            </div>
            <p className="text-xs text-terminal-muted">
              Isolated ₹50,000 simulated ledger with slippage, statutory Indian charges, and live risk enforcement
            </p>
          </div>
          <button
            type="button"
            onClick={resetAcc}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded border border-terminal-border bg-terminal-panel hover:bg-terminal-surface text-xs text-slate-200"
          >
            <RotateCcw className="w-3.5 h-3.5" />
            <span>Reset Account</span>
          </button>
        </div>

        {notice && (
          <div className="rounded border border-sky-500/40 bg-sky-500/10 text-sky-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        {account && (
          <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 text-xs font-mono tabular-nums">
            <div className="rounded border border-terminal-border bg-terminal-panel p-3">
              <div className="text-terminal-muted">CASH BALANCE</div>
              <div className="text-white font-semibold">₹{account.cash_balance_inr}</div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-3">
              <div className="text-terminal-muted">AVAILABLE</div>
              <div className="text-emerald-300 font-semibold">₹{account.available_funds_inr}</div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-3">
              <div className="text-terminal-muted">RESERVED MARGIN</div>
              <div className="text-amber-300 font-semibold">₹{account.reserved_margin_inr}</div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-3">
              <div className="text-terminal-muted">REALIZED P&amp;L</div>
              <div className="text-sky-300 font-semibold">₹{account.realized_pnl_inr}</div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-3">
              <div className="text-terminal-muted">TOTAL CHARGES</div>
              <div className="text-slate-300 font-semibold">₹{account.total_charges_inr}</div>
            </div>
          </div>
        )}

        <form
          onSubmit={submitOrder}
          className="rounded-lg border border-terminal-border bg-terminal-panel p-4 grid grid-cols-1 sm:grid-cols-4 gap-3 items-end text-xs font-mono"
        >
          <label className="space-y-1">
            <span className="text-terminal-muted block">Option Contract</span>
            <input
              type="text"
              value={symbol}
              onChange={(e) => setSymbol(e.target.value)}
              className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-white"
            />
          </label>
          <label className="space-y-1">
            <span className="text-terminal-muted block">Stop-Loss (₹)</span>
            <input
              type="text"
              value={stopLoss}
              onChange={(e) => setStopLoss(e.target.value)}
              className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-white"
            />
          </label>
          <label className="space-y-1">
            <span className="text-terminal-muted block">Target (₹)</span>
            <input
              type="text"
              value={target}
              onChange={(e) => setTarget(e.target.value)}
              className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-white"
            />
          </label>
          <button
            type="submit"
            disabled={!ready || !symbol}
            className="inline-flex items-center justify-center gap-1.5 px-3 py-2 rounded bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-white font-sans font-medium"
          >
            <Activity className="w-3.5 h-3.5" />
            <span>Place 1-Lot Paper Buy</span>
          </button>
        </form>

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
            <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono uppercase text-terminal-muted">
              Paper Positions
            </div>
            <table className="w-full text-left text-xs font-mono tabular-nums">
              <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
                <tr>
                  <th className="px-3 py-2">Symbol</th>
                  <th className="px-3 py-2">Qty</th>
                  <th className="px-3 py-2">Entry</th>
                  <th className="px-3 py-2">Status</th>
                  <th className="px-3 py-2">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border/60">
                {positions.map((p) => (
                  <tr key={p.id}>
                    <td className="px-3 py-2 text-white">{p.trading_symbol}</td>
                    <td className="px-3 py-2">{p.quantity}</td>
                    <td className="px-3 py-2">₹{p.average_entry_price}</td>
                    <td className="px-3 py-2 text-sky-300">{p.status}</td>
                    <td className="px-3 py-2">
                      {p.status === "OPEN" && (
                        <button
                          type="button"
                          onClick={() => exitPos(p.id)}
                          className="px-2 py-0.5 rounded bg-rose-600 hover:bg-rose-500 text-white text-[11px]"
                        >
                          Exit
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
            <div className="px-4 py-2 border-b border-terminal-border text-xs font-mono uppercase text-terminal-muted">
              Paper Orders
            </div>
            <table className="w-full text-left text-xs font-mono tabular-nums">
              <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
                <tr>
                  <th className="px-3 py-2">Symbol</th>
                  <th className="px-3 py-2">Side</th>
                  <th className="px-3 py-2">Fill</th>
                  <th className="px-3 py-2">Price</th>
                  <th className="px-3 py-2">Status</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border/60">
                {orders.map((o) => (
                  <tr key={o.id}>
                    <td className="px-3 py-2 text-white">{o.trading_symbol}</td>
                    <td className="px-3 py-2">{o.side}</td>
                    <td className="px-3 py-2">
                      {o.filled_quantity}/{o.quantity}
                    </td>
                    <td className="px-3 py-2">{o.average_fill_price ? `₹${o.average_fill_price}` : "-"}</td>
                    <td className="px-3 py-2 text-emerald-300">{o.status}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </AppShell>
  );
}
