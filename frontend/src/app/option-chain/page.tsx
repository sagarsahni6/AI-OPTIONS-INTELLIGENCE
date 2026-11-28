"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import type { DataProvenance } from "@/types/trading";

interface OptionLegCell {
  token: string;
  trading_symbol: string;
  ltp: string;
  bid_price: string | null;
  ask_price: string | null;
  volume: number;
  open_interest: number;
  iv: string | null;
  delta: string;
  gamma: string;
  theta: string;
  vega: string;
  liquidity_score: string;
  warnings: string[];
}

interface OptionStrikeRow {
  strike_price: string;
  is_atm: boolean;
  CE: OptionLegCell | null;
  PE: OptionLegCell | null;
}

interface OptionChainData {
  underlying_name: string;
  expiry_date: string;
  available_expiries: string[];
  spot_price: string;
  atm_strike: string;
  pcr_oi: string | null;
  pcr_volume: string | null;
  atm_iv: string | null;
  expected_move_points: string | null;
  expected_move_pct: string | null;
  max_pain_strike: string | null;
  snapshot_ts_utc: string;
  provenance: DataProvenance;
  strikes: OptionStrikeRow[];
}

const UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];

export default function OptionChainPage() {
  const [underlying, setUnderlying] = useState("NIFTY");
  const [expiry, setExpiry] = useState<string>("");
  const [chain, setChain] = useState<OptionChainData | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to load live/simulated option chain and Greeks.");
      return;
    }
    const qs = new URLSearchParams({ underlying });
    if (expiry) qs.set("expiry_date", expiry);
    apiRequest<OptionChainData>(`/market/options/chain?${qs.toString()}`)
      .then((res) => {
        setChain(res);
        setNotice(null);
        if (!expiry && res.expiry_date) setExpiry(res.expiry_date);
      })
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load option chain"));
  }, [underlying, expiry]);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Options Chain &amp; Greeks</h1>
              <ProvenanceBadge label={chain?.provenance || "PAPER"} />
            </div>
            <p className="text-xs text-terminal-muted">
              BSM European Greeks, solved IV, PCR, expected move, and liquidity scoring
            </p>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
            <select
              value={underlying}
              onChange={(e) => {
                setUnderlying(e.target.value);
                setExpiry("");
              }}
              className="rounded border border-terminal-border bg-terminal-panel px-2.5 py-1.5 text-white"
            >
              {UNDERLYINGS.map((u) => (
                <option key={u} value={u}>
                  {u}
                </option>
              ))}
            </select>
            <select
              value={expiry}
              onChange={(e) => setExpiry(e.target.value)}
              className="rounded border border-terminal-border bg-terminal-panel px-2.5 py-1.5 text-white"
            >
              {(chain?.available_expiries || []).map((exp) => (
                <option key={exp} value={exp}>
                  {exp}
                </option>
              ))}
            </select>
          </div>
        </div>

        {notice && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        {chain && (
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2 text-xs font-mono">
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">SPOT / ATM</div>
              <div className="text-white font-semibold mt-0.5 tabular-nums">
                {chain.spot_price} / {chain.atm_strike}
              </div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">PCR (OI / VOL)</div>
              <div className="text-sky-300 font-semibold mt-0.5 tabular-nums">
                {chain.pcr_oi ?? "-"} / {chain.pcr_volume ?? "-"}
              </div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">ATM IV</div>
              <div className="text-white font-semibold mt-0.5 tabular-nums">
                {chain.atm_iv ? `${chain.atm_iv}%` : "N/A"}
              </div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">1-SD EXP MOVE</div>
              <div className="text-amber-300 font-semibold mt-0.5 tabular-nums">
                ±{chain.expected_move_points ?? "-"} ({chain.expected_move_pct ?? "-"}%)
              </div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">MAX PAIN</div>
              <div className="text-white font-semibold mt-0.5 tabular-nums">
                {chain.max_pain_strike ?? "-"}
              </div>
            </div>
            <div className="rounded border border-terminal-border bg-terminal-panel p-2.5">
              <div className="text-terminal-muted">SNAPSHOT UTC</div>
              <div className="text-slate-300 mt-0.5 truncate">{chain.snapshot_ts_utc.slice(11, 19)}</div>
            </div>
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <table className="w-full text-[11px] font-mono tabular-nums text-right">
            <thead className="bg-terminal-bg/80 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-2 py-2">CE OI</th>
                <th className="px-2 py-2">CE IV%</th>
                <th className="px-2 py-2">CE Δ</th>
                <th className="px-2 py-2">CE θ</th>
                <th className="px-2 py-2">CE Bid/Ask</th>
                <th className="px-2 py-2 text-emerald-300">CE LTP</th>
                <th className="px-3 py-2 text-center bg-terminal-surface text-white">STRIKE</th>
                <th className="px-2 py-2 text-rose-300">PE LTP</th>
                <th className="px-2 py-2">PE Bid/Ask</th>
                <th className="px-2 py-2">PE θ</th>
                <th className="px-2 py-2">PE Δ</th>
                <th className="px-2 py-2">PE IV%</th>
                <th className="px-2 py-2">PE OI</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {(chain?.strikes || []).map((row) => (
                <tr
                  key={row.strike_price}
                  className={row.is_atm ? "bg-sky-500/10" : "hover:bg-terminal-surface/40"}
                >
                  <td className="px-2 py-1.5">{row.CE ? row.CE.open_interest.toLocaleString() : "-"}</td>
                  <td className="px-2 py-1.5">{row.CE?.iv ?? "-"}</td>
                  <td className="px-2 py-1.5">{row.CE?.delta ?? "-"}</td>
                  <td className="px-2 py-1.5">{row.CE?.theta ?? "-"}</td>
                  <td className="px-2 py-1.5 text-terminal-muted">
                    {row.CE ? `${row.CE.bid_price ?? "-"}/${row.CE.ask_price ?? "-"}` : "-"}
                  </td>
                  <td className="px-2 py-1.5 text-emerald-300 font-semibold">
                    {row.CE?.ltp ?? "-"}
                    {row.CE && row.CE.warnings.length > 0 && (
                      <span className="ml-1 text-amber-400" title={row.CE.warnings.join(", ")}>
                        !
                      </span>
                    )}
                  </td>
                  <td className="px-3 py-1.5 text-center font-bold bg-terminal-surface/80 text-white">
                    {row.strike_price}
                    {row.is_atm && <span className="ml-1 text-[9px] text-sky-300">ATM</span>}
                  </td>
                  <td className="px-2 py-1.5 text-rose-300 font-semibold">
                    {row.PE?.ltp ?? "-"}
                    {row.PE && row.PE.warnings.length > 0 && (
                      <span className="ml-1 text-amber-400" title={row.PE.warnings.join(", ")}>
                        !
                      </span>
                    )}
                  </td>
                  <td className="px-2 py-1.5 text-terminal-muted">
                    {row.PE ? `${row.PE.bid_price ?? "-"}/${row.PE.ask_price ?? "-"}` : "-"}
                  </td>
                  <td className="px-2 py-1.5">{row.PE?.theta ?? "-"}</td>
                  <td className="px-2 py-1.5">{row.PE?.delta ?? "-"}</td>
                  <td className="px-2 py-1.5">{row.PE?.iv ?? "-"}</td>
                  <td className="px-2 py-1.5">{row.PE ? row.PE.open_interest.toLocaleString() : "-"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
