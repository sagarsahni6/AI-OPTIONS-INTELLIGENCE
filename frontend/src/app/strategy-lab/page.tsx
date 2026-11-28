"use client";

import React, { useEffect, useState } from "react";
import { FlaskConical } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface StrategyRow {
  id: string;
  strategy_code: string;
  name: string;
  category: string;
  trading_style: string;
  is_defined_risk: boolean;
  description: string;
  active_version: string;
  eligible_regimes: string[];
  max_holding_minutes: number;
}

interface GeneratedCandidate {
  candidate_id: string;
  signal_id: string;
  strategy_code: string;
  strategy_name: string;
  strategy_version: string;
  trading_style: string;
  direction: string;
  quality_score: string;
  status: string;
  proposed_entry_price: string;
  stop_loss_price: string;
  target_price: string;
  max_loss_per_lot_inr: string;
  estimated_margin_per_lot_inr: string;
  reward_to_risk: string;
  breakevens: string[];
  score_breakdown: Record<string, unknown>;
}

export default function StrategyLabPage() {
  const [strategies, setStrategies] = useState<StrategyRow[]>([]);
  const [underlying, setUnderlying] = useState("NIFTY");
  const [generated, setGenerated] = useState<GeneratedCandidate[]>([]);
  const [regime, setRegime] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login to explore versioned strategies and generate candidates.");
      return;
    }
    apiRequest<StrategyRow[]>("/strategies")
      .then(setStrategies)
      .catch((e) => setError(e instanceof Error ? e.message : "Failed to load strategies"));
  }, []);

  async function handleGenerate() {
    setLoading(true);
    setError(null);
    try {
      const res = await apiRequest<{
        market_regime: string;
        candidates: GeneratedCandidate[];
      }>("/strategies/generate", {
        method: "POST",
        body: JSON.stringify({ underlying, timeframe: "5m" }),
      });
      setRegime(res.market_regime);
      setGenerated(res.candidates);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Generation failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">Strategy Lab</h1>
              <ProvenanceBadge label="PAPER" />
            </div>
            <p className="text-xs text-terminal-muted">
              Versioned buying, scalping, and defined-risk credit strategies with transparent multi-factor scoring
            </p>
          </div>
          <div className="flex items-center gap-2 text-xs font-mono">
            <select
              value={underlying}
              onChange={(e) => setUnderlying(e.target.value)}
              className="rounded border border-terminal-border bg-terminal-panel px-2.5 py-1.5 text-white"
            >
              {["NIFTY", "BANKNIFTY", "FINNIFTY"].map((u) => (
                <option key={u} value={u}>
                  {u}
                </option>
              ))}
            </select>
            <button
              type="button"
              onClick={handleGenerate}
              disabled={loading}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 disabled:opacity-60 text-white font-sans font-medium"
            >
              <FlaskConical className="w-3.5 h-3.5" />
              <span>{loading ? "Generating..." : "Evaluate & Score Candidates"}</span>
            </button>
          </div>
        </div>

        {error && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {error}
          </div>
        )}

        {generated.length > 0 && (
          <div className="space-y-2">
            <div className="text-xs font-mono text-sky-300">
              Evaluated Regime: {regime} ({generated.length} strategies matched)
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              {generated.map((c) => (
                <div
                  key={c.candidate_id}
                  className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-2"
                >
                  <div className="flex items-center justify-between">
                    <div>
                      <div className="text-sm font-semibold text-white">{c.strategy_name}</div>
                      <div className="text-[11px] font-mono text-terminal-muted">
                        {c.strategy_code} v{c.strategy_version} · {c.trading_style} · {c.direction}
                      </div>
                    </div>
                    <div className="text-right font-mono">
                      <div className="text-sm font-bold text-sky-300">{c.quality_score}/100</div>
                      <div className="text-[10px] text-emerald-300">{c.status}</div>
                    </div>
                  </div>
                  <div className="grid grid-cols-3 gap-2 text-[11px] font-mono tabular-nums pt-1">
                    <div>Entry: {c.proposed_entry_price}</div>
                    <div>SL: {c.stop_loss_price}</div>
                    <div>Target: {c.target_price}</div>
                    <div>Max Loss/Lot: ₹{c.max_loss_per_lot_inr}</div>
                    <div>Margin/Lot: ₹{c.estimated_margin_per_lot_inr}</div>
                    <div>R:R: {c.reward_to_risk}</div>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="rounded-lg border border-terminal-border bg-terminal-panel overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono uppercase tracking-wider text-terminal-muted">
            Versioned Strategy Registry ({strategies.length})
          </div>
          <table className="w-full text-left text-xs font-mono">
            <thead className="bg-terminal-bg/60 text-terminal-muted border-b border-terminal-border">
              <tr>
                <th className="px-3 py-2">Code</th>
                <th className="px-3 py-2">Category</th>
                <th className="px-3 py-2">Style</th>
                <th className="px-3 py-2">Defined Risk</th>
                <th className="px-3 py-2">Regimes</th>
                <th className="px-3 py-2">Max Hold</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border/60">
              {strategies.map((s) => (
                <tr key={s.id} className="hover:bg-terminal-surface/50">
                  <td className="px-3 py-2 text-white">
                    {s.strategy_code} <span className="text-terminal-muted">v{s.active_version}</span>
                  </td>
                  <td className="px-3 py-2 text-sky-300">{s.category}</td>
                  <td className="px-3 py-2">{s.trading_style}</td>
                  <td className="px-3 py-2 text-emerald-300">{s.is_defined_risk ? "YES" : "NO"}</td>
                  <td className="px-3 py-2 text-terminal-muted">{s.eligible_regimes.join(", ")}</td>
                  <td className="px-3 py-2">{s.max_holding_minutes}m</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
