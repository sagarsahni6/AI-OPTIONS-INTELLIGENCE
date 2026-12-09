"use client";

import React, { useEffect, useState } from "react";
import { FlaskConical } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { PayoffChart, type PayoffLegInput } from "@/components/charts/PayoffChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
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
  capital_feasible?: boolean;
  suggested_lots?: number;
  sizing_note?: string;
  veto_reasons?: string[];
  proposed_entry_price: string;
  stop_loss_price: string;
  target_price: string;
  max_loss_per_lot_inr: string;
  max_profit_per_lot_inr?: string | null;
  estimated_margin_per_lot_inr: string;
  reward_to_risk: string;
  breakevens: string[];
  prob_of_profit_pct?: string | null;
  return_on_margin_pct?: string | null;
  net_greeks?: Record<string, string>;
  legs?: Array<
    PayoffLegInput & {
      trading_symbol: string;
      lot_size: number;
    }
  >;
  score_breakdown: Record<string, unknown>;
}

export default function StrategyLabPage() {
  const { activeProvenance } = useTerminal();
  const [strategies, setStrategies] = useState<StrategyRow[]>([]);
  const [underlying, setUnderlying] = useState("NIFTY");
  const [generated, setGenerated] = useState<GeneratedCandidate[]>([]);
  const [regime, setRegime] = useState<string>("");
  const [loading, setLoading] = useState(false);
  const [calibrating, setCalibrating] = useState(false);
  const [calibration, setCalibration] = useState<{
    underlying_name: string;
    recommended_params: { stop_loss_pct: string; target_pct: string; trailing_sl_pct: string };
    in_sample: { trades: number; net_pnl_inr: string; profit_factor: string };
    out_of_sample: { trades: number; net_pnl_inr: string; profit_factor: string };
    candidates_evaluated: number;
  } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [actionNotice, setActionNotice] = useState<string | null>(null);

  async function executePaperCandidate(c: GeneratedCandidate) {
    setActionNotice(null);
    if (!c.legs || c.legs.length === 0) return;
    try {
      if (c.legs.length > 1) {
        const res = await apiRequest<{ basket_id: string; reserved_margin_inr: string }>("/paper/baskets", {
          method: "POST",
          body: JSON.stringify({
            legs: c.legs.map((l) => ({ trading_symbol: l.trading_symbol, side: l.side })),
            lots: 1,
            strategy_code: c.strategy_code,
          }),
        });
        setActionNotice(`Paper basket submitted (${c.strategy_code}, margin ₹${res.reserved_margin_inr}).`);
      } else {
        const leg = c.legs[0];
        const res = await apiRequest<{ status: string; trading_symbol: string }>("/paper/orders", {
          method: "POST",
          body: JSON.stringify({
            trading_symbol: leg.trading_symbol,
            side: leg.side,
            order_type: "MARKET",
            lots: 1,
            stop_loss_price: c.stop_loss_price,
            target_price: c.target_price,
            strategy_code: c.strategy_code,
          }),
        });
        setActionNotice(`Paper order ${res.status} for ${res.trading_symbol}.`);
      }
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Failed to submit paper strategy");
    }
  }

  async function stageProposalCandidate(c: GeneratedCandidate) {
    setActionNotice(null);
    if (!c.legs || c.legs.length === 0) return;
    try {
      const firstLeg = c.legs[0];
      const res = await apiRequest<{ id: string; trading_symbol: string }>("/approvals/proposals", {
        method: "POST",
        body: JSON.stringify({
          trading_symbol: firstLeg.trading_symbol,
          strategy_code: c.strategy_code,
          side: firstLeg.side,
          order_type: "LIMIT",
          stop_loss_price: c.stop_loss_price,
          target_price: c.target_price,
          ttl_seconds: 120,
          legs: c.legs.length > 1 ? c.legs : undefined,
          max_loss_per_lot_inr: c.legs.length > 1 ? c.max_loss_per_lot_inr : undefined,
        }),
      });
      setActionNotice(`Proposal staged for ${res.trading_symbol} — review on /approvals.`);
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Failed to stage proposal");
    }
  }

  async function runQuickBacktest(strategyCode: string) {
    setActionNotice(null);
    try {
      const res = await apiRequest<{
        id: string;
        strategy_code: string;
        metrics: { total_trades: number; net_pnl_inr: string; win_rate_pct: string };
      }>(`/strategies/${strategyCode}/backtest`, {
        method: "POST",
        body: JSON.stringify({ underlying_name: underlying }),
      });
      setActionNotice(
        `Backtested ${res.strategy_code} on ${underlying}: ${res.metrics.total_trades} trades, Net ₹${res.metrics.net_pnl_inr}, Win ${res.metrics.win_rate_pct}% (saved to /backtesting).`
      );
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Backtest execution failed");
    }
  }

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

  async function handleCalibrateGammaBlast() {
    setCalibrating(true);
    setError(null);
    setActionNotice(null);
    try {
      const res = await apiRequest<{
        underlying_name: string;
        recommended_params: { stop_loss_pct: string; target_pct: string; trailing_sl_pct: string };
        in_sample: { trades: number; net_pnl_inr: string; profit_factor: string };
        out_of_sample: { trades: number; net_pnl_inr: string; profit_factor: string };
        candidates_evaluated: number;
      }>("/backtests/calibrate-gamma-blast", {
        method: "POST",
        body: JSON.stringify({ underlying_name: underlying }),
      });
      setCalibration(res);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Calibration failed");
    } finally {
      setCalibrating(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Strategy Lab"
          subtitle="Versioned buying, scalping, and defined-risk credit strategies with transparent multi-factor scoring"
          badge={<ProvenanceBadge label={activeProvenance} />}
          actions={
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              <select
                aria-label="Select underlying"
                value={underlying}
                onChange={(e) => setUnderlying(e.target.value)}
                className="terminal-input"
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
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-white font-sans font-semibold shadow-panel transition-colors"
              >
                <FlaskConical className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{loading ? "Generating..." : "Evaluate & Score Candidates"}</span>
              </button>
              <button
                type="button"
                onClick={handleCalibrateGammaBlast}
                disabled={calibrating}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-violet-300 bg-violet-50 hover:bg-violet-100 disabled:opacity-60 text-violet-900 font-sans font-semibold transition-colors"
              >
                <span>{calibrating ? "Calibrating..." : "Calibrate Gamma Blast"}</span>
              </button>
            </div>
          }
        />

        {error && <NoticeBanner message={error} tone="warning" />}
        {actionNotice && <NoticeBanner message={actionNotice} tone="info" />}

        {calibration && (
          <div className="terminal-card p-3.5 text-xs font-mono space-y-1.5 border-violet-200 bg-violet-50/40">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-violet-900">
                Gamma Blast Walk-Forward Calibration ({calibration.underlying_name} ·{" "}
                {calibration.candidates_evaluated} grid configs)
              </span>
              <span className="text-violet-800 font-semibold">
                Optimal: SL {(Number(calibration.recommended_params.stop_loss_pct) * 100).toFixed(0)}% · Target{" "}
                {(Number(calibration.recommended_params.target_pct) * 100).toFixed(0)}% · Trail{" "}
                {calibration.recommended_params.trailing_sl_pct}%
              </span>
            </div>
            <div className="flex flex-wrap gap-4 text-[11px] text-terminal-secondary tabular-nums">
              <span>
                In-Sample ({calibration.in_sample.trades} trades): ₹{calibration.in_sample.net_pnl_inr} (PF{" "}
                {calibration.in_sample.profit_factor})
              </span>
              <span>
                Out-of-Sample ({calibration.out_of_sample.trades} trades): ₹{calibration.out_of_sample.net_pnl_inr}{" "}
                (PF {calibration.out_of_sample.profit_factor})
              </span>
            </div>
          </div>
        )}

        {generated.length > 0 && (
          <div className="space-y-2.5">
            <div className="text-xs font-mono font-semibold text-sky-800">
              Evaluated Regime: {regime} ({generated.length} strategies matched)
            </div>
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
              {generated.map((c) => (
                <div key={c.candidate_id} className="terminal-card p-4 space-y-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <div>
                      <div className="text-sm font-semibold text-terminal-text">
                        {c.strategy_name}
                      </div>
                      <div className="text-[11px] font-mono text-terminal-muted">
                        {c.strategy_code} v{c.strategy_version} · {c.trading_style} · {c.direction}
                      </div>
                    </div>
                    <div className="text-right font-mono">
                      <div className="text-sm font-bold text-sky-700">{c.quality_score}/100</div>
                      <div
                        className={`text-[10px] font-semibold ${
                          c.status === "CANDIDATE" ? "text-emerald-700" : "text-amber-700"
                        }`}
                      >
                        {c.status}
                        {typeof c.capital_feasible === "boolean"
                          ? c.capital_feasible
                            ? ` · ${c.suggested_lots ?? 1}L FIT`
                            : " · BUDGET CAP"
                          : ""}
                      </div>
                    </div>
                  </div>
                  <div className="flex flex-wrap gap-1.5 text-[10px] font-mono">
                    {c.score_breakdown?.quant_edge_pts !== undefined && (
                      <span className="px-1.5 py-0.5 rounded bg-sky-50 text-sky-800 border border-sky-200">
                        Quant Edge: {String(c.score_breakdown.quant_edge_pts)}/20
                      </span>
                    )}
                    {Boolean(c.score_breakdown?.gex_regime) && (
                      <span className="px-1.5 py-0.5 rounded bg-slate-100 text-slate-700 border border-slate-200">
                        GEX: {String(c.score_breakdown.gex_regime)}
                      </span>
                    )}
                    {c.score_breakdown?.vrp_pct !== undefined && c.score_breakdown?.vrp_pct !== null && (
                      <span className="px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-800 border border-indigo-200">
                        VRP: {String(c.score_breakdown.vrp_pct)}%
                      </span>
                    )}
                    {Boolean(c.score_breakdown?.oi_flow_bias) && (
                      <span className="px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-800 border border-emerald-200">
                        OI Flow: {String(c.score_breakdown.oi_flow_bias)}
                      </span>
                    )}
                  </div>
                  {((c.veto_reasons && c.veto_reasons.length > 0) ||
                    (Array.isArray(c.score_breakdown?.veto_reasons) &&
                      (c.score_breakdown.veto_reasons as string[]).length > 0)) && (
                    <div className="rounded border border-amber-300 bg-amber-50 px-2.5 py-1.5 text-[11px] font-mono text-amber-900">
                      Veto:{" "}
                      {(
                        c.veto_reasons ||
                        (c.score_breakdown.veto_reasons as string[])
                      ).join(" · ")}
                    </div>
                  )}
                  <div className="grid grid-cols-3 gap-2 text-[11px] font-mono tabular-nums pt-2 border-t border-terminal-border text-terminal-secondary">
                    <div>
                      <span className="text-terminal-muted">Entry: </span>
                      <span className="text-terminal-text font-semibold">
                        {c.proposed_entry_price}
                      </span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">SL: </span>
                      <span className="text-rose-700 font-semibold">{c.stop_loss_price}</span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">Target: </span>
                      <span className="text-emerald-700 font-semibold">{c.target_price}</span>
                    </div>
                    <div>Max Loss/Lot: ₹{c.max_loss_per_lot_inr}</div>
                    <div>Margin/Lot: ₹{c.estimated_margin_per_lot_inr}</div>
                    <div>R:R: {c.reward_to_risk}</div>
                    {c.prob_of_profit_pct && <div>POP: {c.prob_of_profit_pct}%</div>}
                    {c.return_on_margin_pct && <div>ROM: {c.return_on_margin_pct}%</div>}
                    {c.net_greeks && (
                      <div>
                        Δ {c.net_greeks.net_delta} · Θ {c.net_greeks.net_theta_per_day}
                      </div>
                    )}
                  </div>
                  {c.legs && c.legs.length > 0 && (
                    <>
                      <PayoffChart legs={c.legs} breakevens={c.breakevens} height={115} />
                      <div className="flex flex-wrap gap-2 pt-1">
                        <button
                          type="button"
                          onClick={() => executePaperCandidate(c)}
                          className="px-2.5 py-1 rounded bg-sky-700 hover:bg-sky-800 text-white text-[11px] font-semibold"
                        >
                          Paper Trade {c.legs.length > 1 ? "Basket" : "Order"}
                        </button>
                        <button
                          type="button"
                          onClick={() => stageProposalCandidate(c)}
                          className="px-2.5 py-1 rounded border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-terminal-text text-[11px] font-semibold"
                        >
                          Stage Approval Proposal
                        </button>
                      </div>
                    </>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Versioned Strategy Registry ({strategies.length})
          </div>
          <table className="w-full text-left text-xs font-mono">
            <thead className="terminal-table-head">
              <tr>
                <th className="px-3 py-2.5">Code</th>
                <th className="px-3 py-2.5">Category</th>
                <th className="px-3 py-2.5">Style</th>
                <th className="px-3 py-2.5">Defined Risk</th>
                <th className="px-3 py-2.5">Regimes</th>
                <th className="px-3 py-2.5">Max Hold</th>
                <th className="px-3 py-2.5">Action</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {strategies.length === 0 ? (
                <tr>
                  <td colSpan={7} className="px-3 py-8 text-center text-terminal-muted font-sans">
                    No strategies loaded.
                  </td>
                </tr>
              ) : (
                strategies.map((s) => (
                  <tr key={s.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <td className="px-3 py-2 font-semibold text-terminal-text">
                      {s.strategy_code}{" "}
                      <span className="text-terminal-muted font-normal">v{s.active_version}</span>
                    </td>
                    <td className="px-3 py-2 text-sky-700 font-medium">{s.category}</td>
                    <td className="px-3 py-2 text-terminal-secondary">{s.trading_style}</td>
                    <td className="px-3 py-2">
                      <span
                        className={`inline-flex px-1.5 py-0.5 rounded text-[10px] font-semibold border ${
                          s.is_defined_risk
                            ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                            : "bg-rose-50 border-rose-200 text-rose-800"
                        }`}
                      >
                        {s.is_defined_risk ? "YES" : "NO"}
                      </span>
                    </td>
                    <td className="px-3 py-2 text-terminal-muted">
                      {s.eligible_regimes.join(", ")}
                    </td>
                    <td className="px-3 py-2 text-terminal-secondary">
                      {s.max_holding_minutes}m
                    </td>
                    <td className="px-3 py-2">
                      <button
                        type="button"
                        onClick={() => runQuickBacktest(s.strategy_code)}
                        className="px-2 py-0.5 rounded border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-sky-700 text-[11px] font-sans font-semibold"
                      >
                        Run Backtest
                      </button>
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
