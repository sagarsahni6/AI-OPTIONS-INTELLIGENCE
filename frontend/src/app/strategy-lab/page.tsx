"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { FlaskConical, Lock, ShieldAlert, TrendingUp } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { Button, StatusPill } from "@/components/common/ui";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { PayoffChart, type PayoffLegInput } from "@/components/charts/PayoffChart";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { apiRequest, getStoredAccessToken } from "@/lib/api";
import { humaniseCode, vetoContextFromBreakdown, vetoCopy } from "@/lib/veto-copy";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import type {
  ScalingLadderItem,
  SimulatedPayoffResponse,
  StockFnoScanResponse,
  TuesdayZeroDteResponse,
} from "@/types/v2";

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
  expected_value_inr?: string | null;
  return_on_margin_pct?: string | null;
  net_greeks?: Record<string, string>;
  legs?: Array<
    PayoffLegInput & {
      trading_symbol: string;
      lot_size: number;
      /** Per-leg ratio in lots (e.g. 1:2:1 broken wing). */
      lots?: number;
    }
  >;
  score_breakdown: Record<string, unknown>;
}

/** Approximate net delta of the simulator legs (L6 direction derivation). */
function estimateNetDelta(
  legs: Array<{ option_type: "CE" | "PE"; side: "BUY" | "SELL"; strike: string; quantity: string }>,
  spot: number
): number {
  if (!Number.isFinite(spot) || spot <= 0) return 0;
  let net = 0;
  for (const leg of legs) {
    const strike = Number(leg.strike);
    const qty = Math.max(0, Number(leg.quantity) || 0);
    if (!Number.isFinite(strike) || qty === 0) continue;
    const moneyness = leg.option_type === "CE" ? (spot - strike) / spot : (strike - spot) / spot;
    const absDelta = Math.min(0.95, Math.max(0.05, 0.5 + moneyness * 5));
    const legDelta = (leg.option_type === "CE" ? absDelta : -absDelta) * (leg.side === "BUY" ? 1 : -1);
    net += legDelta * qty;
  }
  return net;
}

function directionFromNetDelta(netDelta: number): "BULLISH" | "BEARISH" | "NEUTRAL" {
  if (netDelta > 0.5) return "BULLISH";
  if (netDelta < -0.5) return "BEARISH";
  return "NEUTRAL";
}

export default function StrategyLabPage() {
  const { activeProvenance } = useTerminal();
  const [strategies, setStrategies] = useState<StrategyRow[]>([]);
  const [ladderRows, setLadderRows] = useState<ScalingLadderItem[]>([]);
  const [ladderTargetLots, setLadderTargetLots] = useState<Record<string, number>>({});
  const [scalingBusyCode, setScalingBusyCode] = useState<string | null>(null);
  const [ladderFilter, setLadderFilter] = useState<"ALL" | "READY" | "LIVE" | "DEMOTED">("ALL");
  const [underlying, setUnderlying] = useState("NIFTY");
  const [generated, setGenerated] = useState<GeneratedCandidate[]>([]);
  const [regime, setRegime] = useState<string>("");
  const [generatedSpot, setGeneratedSpot] = useState<number>(0);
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
  const [simSpot, setSimSpot] = useState("24500");
  const [simSpotShockPct, setSimSpotShockPct] = useState("0");
  const [simIvShockPts, setSimIvShockPts] = useState("0");
  const [simDaysForward, setSimDaysForward] = useState("0");
  const [simStrategyCode, setSimStrategyCode] = useState("IRON_CONDOR");
  const [simLegs, setSimLegs] = useState<
    Array<{
      option_type: "CE" | "PE";
      side: "BUY" | "SELL";
      strike: string;
      premium: string;
      quantity: string;
      iv_pct: string;
      dte_days: string;
    }>
  >([
    { option_type: "PE", side: "SELL", strike: "24200", premium: "110", quantity: "65", iv_pct: "15", dte_days: "7" },
    { option_type: "PE", side: "BUY", strike: "24000", premium: "55", quantity: "65", iv_pct: "16", dte_days: "7" },
    { option_type: "CE", side: "SELL", strike: "24800", premium: "105", quantity: "65", iv_pct: "14.5", dte_days: "7" },
    { option_type: "CE", side: "BUY", strike: "25000", premium: "48", quantity: "65", iv_pct: "15.5", dte_days: "7" },
  ]);
  const [simResult, setSimResult] = useState<SimulatedPayoffResponse | null>(null);
  const [simBusy, setSimBusy] = useState(false);
  const [shadowConfirm, setShadowConfirm] = useState(false);
  const [zeroDte, setZeroDte] = useState<TuesdayZeroDteResponse | null>(null);
  const [zeroDteLoading, setZeroDteLoading] = useState(false);
  const [stockFnoScan, setStockFnoScan] = useState<StockFnoScanResponse | null>(null);
  const [stockFnoLoading, setStockFnoLoading] = useState(false);
  const [busyCandidate, setBusyCandidate] = useState<{ id: string; action: "paper" | "stage" } | null>(null);
  const [stagedProposal, setStagedProposal] = useState<{ candidateId: string; proposalId: string; symbol: string } | null>(null);
  const [scaleConfirmItem, setScaleConfirmItem] = useState<ScalingLadderItem | null>(null);
  const [simSeedLabel, setSimSeedLabel] = useState<string>("Fallback example values — live chain seed has not loaded yet");
  const [simSeedTone, setSimSeedTone] = useState<"warn" | "profit">("warn");
  const [seedingSim, setSeedingSim] = useState(false);

  async function runPayoffSimulation() {
    const spot = Number(simSpot);
    const spotShock = Number(simSpotShockPct || 0);
    const ivShock = Number(simIvShockPts || 0);
    const daysForward = Number(simDaysForward || 0);
    const simErrors: string[] = [];
    if (!Number.isFinite(spot) || spot <= 0) simErrors.push("Spot price must be a number greater than 0.");
    if (!Number.isFinite(spotShock)) simErrors.push("Spot shock % must be a number.");
    if (!Number.isFinite(ivShock)) simErrors.push("IV shock (pts) must be a number.");
    if (!Number.isInteger(daysForward) || daysForward < 0 || daysForward > 365)
      simErrors.push("Days forward must be a whole number between 0 and 365.");
    simLegs.forEach((lg, i) => {
      const strike = Number(lg.strike);
      const premium = Number(lg.premium);
      const quantity = Number(lg.quantity);
      const iv = Number(lg.iv_pct || 15);
      const dte = Number(lg.dte_days || 7);
      if (!Number.isFinite(strike) || strike <= 0) simErrors.push(`Leg ${i + 1}: strike must be greater than 0.`);
      if (!Number.isFinite(premium) || premium < 0) simErrors.push(`Leg ${i + 1}: premium must be 0 or more.`);
      if (!Number.isInteger(quantity) || quantity < 1)
        simErrors.push(`Leg ${i + 1}: quantity must be a whole number of at least 1 unit.`);
      if (!Number.isFinite(iv) || iv < 0 || iv > 200) simErrors.push(`Leg ${i + 1}: IV % must be between 0 and 200.`);
      if (!Number.isInteger(dte) || dte < 0) simErrors.push(`Leg ${i + 1}: DTE must be a whole number of 0 or more.`);
    });
    if (simErrors.length > 0) {
      setActionNotice(`Simulation not run: ${simErrors[0]}`);
      return;
    }
    setSimBusy(true);
    setActionNotice(null);
    try {
      const res = await apiRequest<SimulatedPayoffResponse>("/strategies/simulate-payoff", {
        method: "POST",
        body: JSON.stringify({
          underlying,
          spot_price: simSpot,
          spot_shock_pct: spotShock,
          iv_shock_pts: ivShock,
          days_forward: daysForward,
          legs: simLegs.map((lg) => ({
            option_type: lg.option_type,
            side: lg.side,
            strike: lg.strike,
            premium: lg.premium,
            quantity: Number(lg.quantity),
            iv_pct: Number(lg.iv_pct || 15),
            dte_days: Number(lg.dte_days || 7),
          })),
        }),
      });
      setSimResult(res);
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "What-if simulation failed");
    } finally {
      setSimBusy(false);
    }
  }


  /** L5: seed the payoff simulator from the live chain instead of stale magic numbers. */
  async function seedSimulationFromChain() {
    if (!getStoredAccessToken()) {
      setSimSeedLabel("Fallback example values — sign in to seed from the live chain");
      setSimSeedTone("warn");
      return;
    }
    setSeedingSim(true);
    try {
      const chain = await apiRequest<{
        spot_price: string;
        expiry_date: string;
        provenance: string;
        snapshot_ts_utc: string;
        strikes: Array<{
          strike_price: string;
          is_atm: boolean;
          CE: { ltp: string; iv: string | null } | null;
          PE: { ltp: string; iv: string | null } | null;
        }>;
      }>(`/market/options/chain?underlying=${encodeURIComponent(underlying)}`);
      const spot = Number(chain.spot_price);
      if (!Number.isFinite(spot) || spot <= 0 || chain.strikes.length === 0) {
        throw new Error("chain payload had no usable spot/strikes");
      }
      const sorted = [...chain.strikes].sort((a, b) => Number(a.strike_price) - Number(b.strike_price));
      const nearest = (target: number) =>
        sorted.reduce((best, row) =>
          Math.abs(Number(row.strike_price) - target) < Math.abs(Number(best.strike_price) - target) ? row : best
        );
      const step = sorted.length > 1 ? Math.abs(Number(sorted[1].strike_price) - Number(sorted[0].strike_price)) || 100 : 100;
      const expiryMs = Date.parse(chain.expiry_date);
      const dte = Number.isFinite(expiryMs)
        ? String(Math.max(0, Math.round((expiryMs - Date.now()) / 86400000)))
        : "7";
      // Lot size from the scrip master for this underlying (65 is only
      // NIFTY's lot) — fall back to 65 with the label saying so.
      let seedLotSize = 65;
      let lotSizeKnown = false;
      try {
        const rows = await apiRequest<
          Array<{ underlying_name: string; instrument_type: string; lot_size: number }>
        >("/market/watchlist");
        const match =
          rows.find((r) => r.underlying_name === underlying && r.instrument_type === "INDEX") ??
          rows.find((r) => r.underlying_name === underlying);
        if (match && match.lot_size > 0) {
          seedLotSize = match.lot_size;
          lotSizeKnown = true;
        }
      } catch {
        // Keep the fallback; the seed label below discloses it.
      }
      const leg = (
        row: (typeof sorted)[number],
        optionType: "CE" | "PE",
        side: "BUY" | "SELL"
      ) => {
        const cell = optionType === "CE" ? row.CE : row.PE;
        return {
          option_type: optionType,
          side,
          strike: row.strike_price,
          premium: cell?.ltp ?? "0",
          quantity: String(seedLotSize),
          iv_pct: cell?.iv ?? "15",
          dte_days: dte,
        };
      };
      const shortPut = nearest(spot - 3 * step);
      const longPut = nearest(spot - 5 * step);
      const shortCall = nearest(spot + 3 * step);
      const longCall = nearest(spot + 5 * step);
      setSimSpot(String(Math.round(spot)));
      setSimLegs([
        leg(shortPut, "PE", "SELL"),
        leg(longPut, "PE", "BUY"),
        leg(shortCall, "CE", "SELL"),
        leg(longCall, "CE", "BUY"),
      ]);
      const snapMs = Date.parse(chain.snapshot_ts_utc);
      setSimSeedLabel(
        `Seeded from live chain · ${underlying} spot ${formatNumber(spot, 2)} · expiry ${chain.expiry_date} · ${chain.provenance}${Number.isFinite(snapMs) ? ` · snapshot ${formatIstTime(snapMs)}` : ""} · premiums are chain LTPs · quantity ${seedLotSize} units${lotSizeKnown ? ` (scrip-master lot size for ${underlying})` : " (lot size lookup failed — edit to your lot size)"}`
      );
      setSimSeedTone("profit");
    } catch (e) {
      setSimSeedLabel(
        `Fallback example values — live chain seed failed (${e instanceof Error ? e.message : "error"}). Values below are illustrative, not market data.`
      );
      setSimSeedTone("warn");
    } finally {
      setSeedingSim(false);
    }
  }

  async function sendLabToShadow() {
    setActionNotice(null);
    try {
      const res = await apiRequest<{
        candidate_id: string;
        strategy_code: string;
        execution_mode: string;
      }>("/strategies/send-to-shadow", {
        method: "POST",
        body: JSON.stringify({
          strategy_code: simStrategyCode,
          underlying,
          direction: directionFromNetDelta(
            simResult?.portfolio_greeks?.delta != null
              ? Number(simResult.portfolio_greeks.delta)
              : estimateNetDelta(simLegs, Number(simSpot))
          ),
          legs: simLegs,
          confirmed: shadowConfirm,
        }),
      });
      setShadowConfirm(false);
      setActionNotice(
        `Queued ${res.strategy_code} build (${res.candidate_id}) into ${res.execution_mode} mode; Phase 3/5 promotion gates remain unchanged.`
      );
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Send to shadow mode failed");
    }
  }

  async function loadTuesdayZeroDte() {
    setZeroDteLoading(true);
    setActionNotice(null);
    try {
      const res = await apiRequest<TuesdayZeroDteResponse>(
        `/strategies/tuesday-0dte?symbol=${encodeURIComponent(underlying)}&structure=IRON_FLY`
      );
      setZeroDte(res);
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Tuesday 0DTE playbook failed");
    } finally {
      setZeroDteLoading(false);
    }
  }

  async function loadStockFnoScanner() {
    setStockFnoLoading(true);
    setActionNotice(null);
    try {
      const res = await apiRequest<StockFnoScanResponse>("/strategies/stock-fno-scan?limit=6");
      setStockFnoScan(res);
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Stock F&O scan failed");
    } finally {
      setStockFnoLoading(false);
    }
  }

  async function executePaperCandidate(c: GeneratedCandidate) {
    setActionNotice(null);
    if (!c.legs || c.legs.length === 0) return;
    const legLots = c.legs.map((l) => Math.max(1, l.lots ?? 1));
    const unequalRatios = new Set(legLots).size > 1;
    if (c.legs.length > 1 && unequalRatios) {
      // The paper basket API cannot carry per-leg ratios yet; running
      // this as 1:1:1 would silently change the payoff and risk (M8).
      setActionNotice(
        `Paper basket not submitted: this candidate uses unequal leg ratios (${legLots.join(":")}) which the paper basket cannot represent yet. Stage it for approval instead — proposal staging preserves the ratios.`
      );
      return;
    }
    setBusyCandidate({ id: c.candidate_id, action: "paper" });
    try {
      if (c.legs.length > 1) {
        const res = await apiRequest<{ basket_id: string; reserved_margin_inr: string }>("/paper/baskets", {
          method: "POST",
          body: JSON.stringify({
            legs: c.legs.map((l) => ({
              trading_symbol: l.trading_symbol,
              side: l.side,
              lots: Math.max(1, l.lots ?? 1),
            })),
            lots: legLots[0] ?? 1,
            strategy_code: c.strategy_code,
          }),
        });
        setActionNotice(`Paper basket submitted (${c.strategy_code}, margin ${formatInr(res.reserved_margin_inr)}).`);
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
    } finally {
      setBusyCandidate(null);
    }
  }

  async function stageProposalCandidate(c: GeneratedCandidate) {
    setActionNotice(null);
    if (!c.legs || c.legs.length === 0) return;
    setBusyCandidate({ id: c.candidate_id, action: "stage" });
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
          // CreateProposalRequest forbids extra fields (max_loss_per_lot_inr
          // is computed server-side); legs carry quantity/premium instead.
          legs: c.legs.length > 1 ? c.legs : undefined,
        }),
      });
      setStagedProposal({ candidateId: c.candidate_id, proposalId: res.id, symbol: res.trading_symbol });
      setActionNotice(`Proposal staged for ${res.trading_symbol} — review it in Approvals before anything can execute.`);
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Failed to stage proposal");
    } finally {
      setBusyCandidate(null);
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
        `Backtested ${res.strategy_code} on ${underlying}: ${res.metrics.total_trades} trades, Net ${formatInr(res.metrics.net_pnl_inr, 2, { signed: true })}, Win ${res.metrics.win_rate_pct}% (saved to /backtesting).`
      );
    } catch (e) {
      setActionNotice(e instanceof Error ? e.message : "Backtest execution failed");
    }
  }

  async function refreshLadder() {
    if (!getStoredAccessToken()) return;
    try {
      const [stratRes, ladRes] = await Promise.all([
        apiRequest<StrategyRow[]>("/strategies"),
        apiRequest<ScalingLadderItem[]>("/strategies/scaling-ladder"),
      ]);
      setStrategies(stratRes);
      setLadderRows(ladRes);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed to load strategies");
    }
  }

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login to explore versioned strategies and generate candidates.");
      return;
    }
    void refreshLadder();
    void seedSimulationFromChain();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [underlying]);

  function requestScaleUp(item: ScalingLadderItem) {
    setActionNotice(null);
    setError(null);
    const desiredLots = ladderTargetLots[item.strategy_code] ?? item.next_allowed_lots;
    if (item.safety_lock.live_safety_review_required) {
      setError(
        `Scale-up BLOCKED for ${item.strategy_code}: manual safety review required on /risk (${humaniseCode(item.safety_lock.incident_reason ?? "SAFETY_INCIDENT")}).`
      );
      return;
    }
    if (!item.eligible_for_next_stage || desiredLots > item.next_allowed_lots || desiredLots <= item.allowed_max_lots) {
      const extra: string[] = [];
      if (desiredLots > item.next_allowed_lots) {
        extra.push(`REQUESTED_${desiredLots}L_EXCEEDS_STEP_${item.next_allowed_lots}L`);
      }
      if (desiredLots <= item.allowed_max_lots) {
        extra.push(`Target of ${desiredLots} lot(s) does not increase the current maximum of ${item.allowed_max_lots} lot(s)`);
      }
      setError(
        `Scale-up BLOCKED for ${item.strategy_code}: ${[...item.blockers.map(humaniseCode), ...extra.map(humaniseCode)].join(" · ")}`
      );
      return;
    }
    // C8: never send confirmed:true without the explicit confirmation dialog.
    setScaleConfirmItem(item);
  }

  async function executeScaleUp(item: ScalingLadderItem) {
    const desiredLots = ladderTargetLots[item.strategy_code] ?? item.next_allowed_lots;
    setScalingBusyCode(item.strategy_code);
    try {
      const updated = await apiRequest<ScalingLadderItem>(`/strategies/${item.strategy_code}/scale-up`, {
        method: "POST",
        body: JSON.stringify({ target_lots: desiredLots, confirmed: true }),
      });
      setScaleConfirmItem(null);
      await refreshLadder();
      setActionNotice(
        `${updated.strategy_code} advanced to ${updated.current_stage} (max ${updated.allowed_max_lots} lot(s)).`
      );
    } catch (e) {
      setScaleConfirmItem(null);
      setError(e instanceof Error ? e.message : `Scale-up rejected for ${item.strategy_code}`);
      await refreshLadder();
    } finally {
      setScalingBusyCode(null);
    }
  }

  async function handleGenerate() {
    setLoading(true);
    setError(null);
    try {
      const res = await apiRequest<{
        market_regime: string;
        spot_price?: string | number;
        candidates: GeneratedCandidate[];
      }>("/strategies/generate", {
        method: "POST",
        body: JSON.stringify({ underlying, timeframe: "5m" }),
      });
      setRegime(res.market_regime);
      setGeneratedSpot(Number(res.spot_price) || 0);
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
              <Button variant="primary" className="font-sans" onClick={handleGenerate} disabled={loading}>
                <FlaskConical className="w-3.5 h-3.5" aria-hidden="true" />
                <span>{loading ? "Generating..." : "Evaluate & Score Candidates"}</span>
              </Button>
              <Button variant="ghost" className="font-sans" onClick={handleCalibrateGammaBlast} disabled={calibrating}>
                <span>{calibrating ? "Calibrating..." : "Calibrate Gamma Blast"}</span>
              </Button>
            </div>
          }
        />

        {error && <NoticeBanner message={error} tone="warning" />}
        {error?.includes("/login") && (
          <Link
            href="/login?next=/strategy-lab"
            className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white"
          >
            Sign in to view Strategy Lab
          </Link>
        )}
        {actionNotice && <NoticeBanner message={actionNotice} tone="info" />}

        {calibration && (
          <div className="terminal-card p-3.5 text-xs font-mono space-y-1.5 border-violet-border bg-violet/40">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="font-semibold text-violet">
                Gamma Blast Walk-Forward Calibration ({calibration.underlying_name} ·{" "}
                {calibration.candidates_evaluated} grid configs)
              </span>
              <span className="text-violet font-semibold">
                Optimal: SL {(Number(calibration.recommended_params.stop_loss_pct) * 100).toFixed(0)}% · Target{" "}
                {(Number(calibration.recommended_params.target_pct) * 100).toFixed(0)}% · Trail{" "}
                {calibration.recommended_params.trailing_sl_pct}%
              </span>
            </div>
            <div className="flex flex-wrap gap-4 text-data text-terminal-secondary tabular-nums">
              <span>
                In-Sample ({calibration.in_sample.trades} trades): {formatInr(calibration.in_sample.net_pnl_inr, 2, { signed: true })} (PF{" "}
                {calibration.in_sample.profit_factor})
              </span>
              <span>
                Out-of-Sample ({calibration.out_of_sample.trades} trades): {formatInr(calibration.out_of_sample.net_pnl_inr, 2, { signed: true })}{" "}
                (PF {calibration.out_of_sample.profit_factor})
              </span>
            </div>
          </div>
        )}

        <div className="terminal-card p-4 space-y-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-terminal-text">
                Interactive Payoff Builder &amp; What-If Greeks Simulator
              </h2>
              <p className="text-data text-terminal-muted">
                Test custom multi-leg payoff scenarios across spot shocks, IV shifts &amp; days-to-expiry decay, then queue directly to SHADOW mode (Phase 3/5 promotion gates unchanged).
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2 font-mono">
              <Button variant="primary" onClick={runPayoffSimulation} disabled={simBusy}>
                {simBusy ? "Simulating..." : "Simulate Payoff & Greeks"}
              </Button>
              <Button variant="outline" onClick={loadTuesdayZeroDte} disabled={zeroDteLoading}>
                {zeroDteLoading ? "Loading 0DTE..." : "Tuesday 0DTE Playbook"}
              </Button>
              <Button variant="outline" onClick={loadStockFnoScanner} disabled={stockFnoLoading}>
                {stockFnoLoading ? "Scanning Stocks..." : "Stock F&O Scanner"}
              </Button>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <StatusPill tone={simSeedTone}>{simSeedTone === "profit" ? "Live-chain seeded" : "Fallback values"}</StatusPill>
            <span className="text-data text-terminal-secondary">{simSeedLabel}</span>
            <Button variant="outline" busy={seedingSim} onClick={() => void seedSimulationFromChain()}>
              Re-seed from live chain
            </Button>
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 font-mono">
            <label className="space-y-1">
              <span className="text-meta text-terminal-muted">STRATEGY CODE</span>
              <input
                type="text"
                value={simStrategyCode}
                onChange={(e) => setSimStrategyCode(e.target.value.toUpperCase())}
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1">
              <span className="text-meta text-terminal-muted">SPOT PRICE</span>
              <input
                type="number"
                value={simSpot}
                onChange={(e) => setSimSpot(e.target.value)}
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1">
              <span className="text-meta text-terminal-muted">SPOT SHOCK %</span>
              <input
                type="number"
                step="0.5"
                value={simSpotShockPct}
                onChange={(e) => setSimSpotShockPct(e.target.value)}
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1">
              <span className="text-meta text-terminal-muted">IV SHOCK (PTS)</span>
              <input
                type="number"
                step="0.5"
                value={simIvShockPts}
                onChange={(e) => setSimIvShockPts(e.target.value)}
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1">
              <span className="text-meta text-terminal-muted">DAYS FORWARD</span>
              <input
                type="number"
                min={0}
                max={30}
                value={simDaysForward}
                onChange={(e) => setSimDaysForward(e.target.value)}
                className="terminal-input w-full"
              />
            </label>
          </div>

          <div className="space-y-1.5 font-mono text-data">
            {simLegs.map((lg, idx) => (
              <div key={idx} className="grid grid-cols-3 sm:grid-cols-8 gap-1.5 items-center">
                <select
                  aria-label={`Leg ${idx + 1} side`}
                  value={lg.side}
                  onChange={(e) =>
                    setSimLegs((prev) =>
                      prev.map((row, rIdx) => (rIdx === idx ? { ...row, side: e.target.value as "BUY" | "SELL" } : row))
                    )
                  }
                  className="terminal-input"
                >
                  <option value="BUY">BUY</option>
                  <option value="SELL">SELL</option>
                </select>
                <select
                  aria-label={`Leg ${idx + 1} option type`}
                  value={lg.option_type}
                  onChange={(e) =>
                    setSimLegs((prev) =>
                      prev.map((row, rIdx) => (rIdx === idx ? { ...row, option_type: e.target.value as "CE" | "PE" } : row))
                    )
                  }
                  className="terminal-input"
                >
                  <option value="CE">CE</option>
                  <option value="PE">PE</option>
                </select>
                <input
                  type="number"
                  aria-label={`Leg ${idx + 1} strike`}
                  value={lg.strike}
                  onChange={(e) =>
                    setSimLegs((prev) => prev.map((row, rIdx) => (rIdx === idx ? { ...row, strike: e.target.value } : row)))
                  }
                  placeholder="Strike"
                  className="terminal-input"
                />
                <input
                  type="number"
                  aria-label={`Leg ${idx + 1} premium`}
                  value={lg.premium}
                  onChange={(e) =>
                    setSimLegs((prev) => prev.map((row, rIdx) => (rIdx === idx ? { ...row, premium: e.target.value } : row)))
                  }
                  placeholder="Prem"
                  className="terminal-input"
                />
                <input
                  type="number"
                  aria-label={`Leg ${idx + 1} quantity`}
                  value={lg.quantity}
                  onChange={(e) =>
                    setSimLegs((prev) => prev.map((row, rIdx) => (rIdx === idx ? { ...row, quantity: e.target.value } : row)))
                  }
                  placeholder="Qty"
                  className="terminal-input"
                />
                <input
                  type="number"
                  step="0.5"
                  aria-label={`Leg ${idx + 1} IV`}
                  value={lg.iv_pct}
                  onChange={(e) =>
                    setSimLegs((prev) => prev.map((row, rIdx) => (rIdx === idx ? { ...row, iv_pct: e.target.value } : row)))
                  }
                  placeholder="IV%"
                  className="terminal-input"
                />
                <input
                  type="number"
                  aria-label={`Leg ${idx + 1} DTE`}
                  value={lg.dte_days}
                  onChange={(e) =>
                    setSimLegs((prev) => prev.map((row, rIdx) => (rIdx === idx ? { ...row, dte_days: e.target.value } : row)))
                  }
                  placeholder="DTE"
                  className="terminal-input"
                />
                <Button variant="danger-outline" onClick={() => setSimLegs((prev) => (prev.length > 1 ? prev.filter((_, rIdx) => rIdx !== idx) : prev))}>
                  Remove
                </Button>
              </div>
            ))}
            <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
              <Button variant="outline" onClick={() =>
                  setSimLegs((prev) => [
                    ...prev,
                    { option_type: "CE", side: "BUY", strike: simSpot, premium: "80", quantity: "65", iv_pct: "15", dte_days: "7" },
                  ])
                }>
                + Add Leg
              </Button>
              <div className="flex flex-wrap items-center gap-2 font-sans">
                <label className="flex items-center gap-1.5 text-terminal-secondary cursor-pointer">
                  <input
                    type="checkbox"
                    checked={shadowConfirm}
                    onChange={(e) => setShadowConfirm(e.target.checked)}
                  />
                  <span>Queue into PAPER/SHADOW validation</span>
                </label>
                <span className="text-data text-terminal-secondary">
                  Derived direction:{" "}
                  <strong>
                    {directionFromNetDelta(
                      simResult?.portfolio_greeks?.delta != null
                        ? Number(simResult.portfolio_greeks.delta)
                        : estimateNetDelta(simLegs, Number(simSpot))
                    )}
                  </strong>{" "}
                  (net Δ ≈{" "}
                  {formatNumber(
                    simResult?.portfolio_greeks?.delta != null
                      ? Number(simResult.portfolio_greeks.delta)
                      : estimateNetDelta(simLegs, Number(simSpot)),
                    2
                  )}
                  )
                </span>
                <Button variant="success" onClick={sendLabToShadow} disabled={!shadowConfirm}>
                  Send to Shadow Mode
                </Button>
              </div>
            </div>
          </div>

          <PayoffChart
            spotPrice={Number(simSpot) || 0}
            breakevens={simResult?.breakevens || []}
            legs={simLegs.map((lg) => ({
              option_type: lg.option_type,
              side: lg.side,
              strike_price: lg.strike,
              entry_price: lg.premium,
              lot_size: Math.max(1, Number(lg.quantity || 65)),
              iv_pct: lg.iv_pct,
              dte_days: lg.dte_days,
            }))}
            height={130}
          />

          {simResult && (
            <div className="grid grid-cols-2 sm:grid-cols-5 gap-2 rounded border border-terminal-border bg-terminal-bg p-2.5 font-mono text-data tabular-nums">
              <div>
                <div className="text-meta text-terminal-muted">SHOCKED MTM</div>
                <div className={`font-semibold ${simResult.shocked_mtm_pnl_inr >= 0 ? "text-profit" : "text-loss"}`}>
                  {formatInr(simResult.shocked_mtm_pnl_inr, 2, { signed: true })} (@ {simResult.shocked_spot})
                </div>
              </div>
              <div>
                <div className="text-meta text-terminal-muted">MAX LOSS / PROFIT</div>
                <div className="text-terminal-text font-semibold">
                  {simResult.max_loss_inr ? formatInr(simResult.max_loss_inr) : "Uncapped"} / {simResult.max_profit_inr ? formatInr(simResult.max_profit_inr) : "Uncapped"}
                </div>
              </div>
              <div>
                <div className="text-meta text-terminal-muted">DELTA / GAMMA</div>
                <div className="text-terminal-text font-semibold">
                  {simResult.portfolio_greeks.delta} / {simResult.portfolio_greeks.gamma}
                </div>
              </div>
              <div>
                <div className="text-meta text-terminal-muted">THETA / VEGA</div>
                <div className="text-terminal-text font-semibold">
                  {formatInr(simResult.portfolio_greeks.theta_per_day_inr, 2, { signed: true })}/d · {formatInr(simResult.portfolio_greeks.vega_per_1pct_inr, 2, { signed: true })}/1%
                </div>
              </div>
              <div>
                <div className="text-meta text-terminal-muted">BREAKEVENS</div>
                <div className="text-info font-semibold truncate">
                  {simResult.breakevens.length > 0 ? simResult.breakevens.join(", ") : "-"}
                </div>
              </div>
            </div>
          )}

          {(zeroDte || stockFnoScan) && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 pt-2 border-t border-terminal-border">
              {zeroDte && (
                <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5 font-mono text-data">
                  <div className="flex justify-between font-semibold text-terminal-text">
                    <span>Tuesday 0DTE Playbook ({zeroDte.underlying_name} · {zeroDte.structure_mode})</span>
                    <span className={zeroDte.ready_for_0dte_entry ? "text-profit" : "text-warn"}>
                      {zeroDte.ready_for_0dte_entry ? "0DTE READY" : `BLOCKED (${zeroDte.dte_days} DTE)`}
                    </span>
                  </div>
                  <div className="text-terminal-secondary">
                    Cutoff {zeroDte.entry_cutoff_ist} IST · Flatten {zeroDte.flatten_deadline_ist} IST · Budget ≤{zeroDte.zero_dte_budget_pct}% ({formatInr(zeroDte.zero_dte_budget_inr)})
                  </div>
                  <div className="text-terminal-secondary">
                    Max Loss {formatInr(zeroDte.max_loss_per_lot_inr)} · ELM Margin {formatInr(zeroDte.elm_margin_inr)} · Net Γ {zeroDte.per_trade_greeks.net_gamma} · Net Θ {formatInr(zeroDte.per_trade_greeks.net_theta_per_day_inr, 2, { signed: true })}
                  </div>
                  {zeroDte.blockers.length > 0 && (
                    <div className="text-warn">Blockers: {zeroDte.blockers.map(humaniseCode).join(" · ")}</div>
                  )}
                </div>
              )}

              {stockFnoScan && (
                <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5 font-mono text-data">
                  <div className="flex justify-between font-semibold text-terminal-text">
                    <span>Stock F&amp;O Momentum ({stockFnoScan.candidates_count} setups)</span>
                    <span className="text-profit">
                      {stockFnoScan.routed_through_risk_engine ? "RISK-ENGINE GATED" : "UNVERIFIED"}
                    </span>
                  </div>
                  {stockFnoScan.items.slice(0, 4).map((it) => (
                    <div key={it.underlying_name} className="flex justify-between border-t border-terminal-border pt-1">
                      <span className="text-terminal-text">
                        {it.underlying_name} ({it.strategy_code}, Score {it.quality_score})
                      </span>
                      <span className={it.risk_passed ? "text-profit" : "text-loss"}>
                        {it.risk_passed ? `PASS ${it.computed_lots}L (ML ${formatInr(it.max_loss_inr)})` : `BLOCKED: ${it.risk_failed_rules.join(",")}`}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>

        {generated.length > 0 && (
          <div className="space-y-2.5">
            <div className="text-xs font-mono font-semibold text-info">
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
                      <div className="text-data font-mono text-terminal-muted">
                        {c.strategy_code} v{c.strategy_version} · {c.trading_style} · {c.direction}
                      </div>
                    </div>
                    <div className="text-right font-mono">
                      <div className="text-sm font-bold text-info">{c.quality_score}/100</div>
                      <div
                        className={`text-meta font-semibold ${c.status === "CANDIDATE" ? "text-profit" : "text-warn"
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
                  <div className="flex flex-wrap gap-1.5 text-meta font-mono">
                    {c.score_breakdown?.quant_edge_pts !== undefined && (
                      <span className="px-1.5 py-0.5 rounded bg-info-bg text-info border border-info-border">
                        Quant Edge: {String(c.score_breakdown.quant_edge_pts)}/20
                      </span>
                    )}
                    {Boolean(c.score_breakdown?.gex_regime) && (
                      <span className="px-1.5 py-0.5 rounded bg-terminal-surface text-terminal-secondary border border-terminal-border">
                        GEX: {String(c.score_breakdown.gex_regime)}
                      </span>
                    )}
                    {c.score_breakdown?.vrp_pct !== undefined && c.score_breakdown?.vrp_pct !== null && (
                      <span className="px-1.5 py-0.5 rounded bg-violet-bg text-violet border border-violet-border">
                        VRP: {String(c.score_breakdown.vrp_pct)}%
                      </span>
                    )}
                    {Boolean(c.score_breakdown?.oi_flow_bias) && (
                      <span className="px-1.5 py-0.5 rounded bg-profit-bg text-profit border border-profit-border">
                        OI Flow: {String(c.score_breakdown.oi_flow_bias)}
                      </span>
                    )}
                  </div>
                  {((c.veto_reasons && c.veto_reasons.length > 0) ||
                    (Array.isArray(c.score_breakdown?.veto_reasons) &&
                      (c.score_breakdown.veto_reasons as string[]).length > 0)) && (
                      <div className="rounded border border-warn-border bg-warn-bg px-2.5 py-1.5 text-data text-warn">
                        <span className="font-semibold">Vetoed — why: </span>
                        {(
                          c.veto_reasons ||
                          (c.score_breakdown.veto_reasons as string[])
                        )
                          .map((code) =>
                            vetoCopy(
                              code,
                              vetoContextFromBreakdown(c.score_breakdown, {
                                expected_value_inr: c.expected_value_inr,
                                max_loss_per_lot_inr: c.max_loss_per_lot_inr,
                              })
                            )
                          )
                          .join(" · ")}
                      </div>
                    )}
                  <div className="grid grid-cols-3 gap-2 text-data font-mono tabular-nums pt-2 border-t border-terminal-border text-terminal-secondary">
                    <div>
                      <span className="text-terminal-muted">Entry: </span>
                      <span className="text-terminal-text font-semibold">
                        {c.proposed_entry_price}
                      </span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">SL: </span>
                      <span className="text-loss font-semibold">{c.stop_loss_price}</span>
                    </div>
                    <div>
                      <span className="text-terminal-muted">Target: </span>
                      <span className="text-profit font-semibold">{c.target_price}</span>
                    </div>
                    <div>Max Loss/Lot: {formatInr(c.max_loss_per_lot_inr)}</div>
                    <div>Margin/Lot: {formatInr(c.estimated_margin_per_lot_inr)}</div>
                    <div>R:R: {c.reward_to_risk}</div>
                    {c.prob_of_profit_pct && <div>POP: {c.prob_of_profit_pct}%</div>}
                    {c.return_on_margin_pct && <div>ROM: {c.return_on_margin_pct}%</div>}
                    <div>
                      EV:{" "}
                      {c.expected_value_inr !== null && c.expected_value_inr !== undefined ? (
                        <span className={Number(c.expected_value_inr) >= 0 ? "text-profit font-semibold" : "text-loss font-semibold"}>
                          {formatInr(c.expected_value_inr, 0, { signed: true })}
                        </span>
                      ) : (
                        <span className="font-semibold">EV unavailable</span>
                      )}
                    </div>
                    <div>
                      {String(c.score_breakdown?.calibration_status ?? "UNAVAILABLE") === "AVAILABLE" ? (
                        <>
                          <span className="font-semibold text-profit">Calibrated</span>
                          {c.score_breakdown?.calibrated_ev_inr !== null &&
                            c.score_breakdown?.calibrated_ev_inr !== undefined && (
                              <> · Cal EV {formatInr(String(c.score_breakdown.calibrated_ev_inr), 0, { signed: true })}</>
                            )}
                        </>
                      ) : (
                        <span className="font-semibold">Uncalibrated</span>
                      )}
                    </div>
                    {c.net_greeks && (
                      <div>
                        Δ {c.net_greeks.net_delta} · Θ {c.net_greeks.net_theta_per_day}
                      </div>
                    )}
                  </div>
                  {c.legs && c.legs.length > 0 && (
                    <>
                      <PayoffChart legs={c.legs} breakevens={c.breakevens} spotPrice={generatedSpot || undefined} height={115} />
                      <div className="space-y-2 pt-1">
                        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
                          <div className="rounded border border-info-border bg-info-bg px-2.5 py-1.5 text-data font-semibold text-info">
                            PAPER — simulated fills, no real money
                          </div>
                          <div className="rounded border border-loss-solid bg-loss-bg px-2.5 py-1.5 text-data font-semibold text-loss">
                            LIVE-CAPABLE — staging creates an approval that can execute with real money
                          </div>
                        </div>
                        {c.legs.length > 1 && new Set(c.legs.map((l) => Math.max(1, l.lots ?? 1))).size > 1 && (
                          <p className="text-data font-semibold text-warn">
                            Unequal leg ratios ({c.legs.map((l) => Math.max(1, l.lots ?? 1)).join(":")}) —
                            the paper basket cannot represent these yet, so Paper Trade is disabled for
                            this candidate. Stage for Approval preserves the ratios.
                          </p>
                        )}
                        <div className="flex flex-wrap gap-2">
                          <Button
                            variant="primary"
                            busy={busyCandidate?.id === c.candidate_id && busyCandidate.action === "paper"}
                            disabled={
                              busyCandidate?.id === c.candidate_id ||
                              (c.legs.length > 1 &&
                                new Set(c.legs.map((l) => Math.max(1, l.lots ?? 1))).size > 1)
                            }
                            onClick={() => void executePaperCandidate(c)}
                          >
                            Paper Trade {c.legs.length > 1 ? "Basket" : "Order"} (no real money)
                          </Button>
                          <Button
                            variant="live"
                            busy={busyCandidate?.id === c.candidate_id && busyCandidate.action === "stage"}
                            disabled={busyCandidate?.id === c.candidate_id}
                            onClick={() => void stageProposalCandidate(c)}
                          >
                            Stage for Approval (can go LIVE)
                          </Button>
                        </div>
                        {stagedProposal?.candidateId === c.candidate_id && (
                          <div className="flex flex-wrap items-center gap-2 text-data">
                            <StatusPill tone="profit">Proposal staged</StatusPill>
                            <span className="text-terminal-secondary">
                              {stagedProposal.symbol} is waiting for review — nothing has executed yet.
                            </span>
                            <Link
                              href={`/approvals?proposal_id=${encodeURIComponent(stagedProposal.proposalId)}`}
                              className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid hover:bg-info-solid-hover px-3 py-2 font-semibold text-white"
                            >
                              Review proposal in Approvals
                            </Link>
                          </div>
                        )}
                      </div>
                    </>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border flex flex-wrap items-center justify-between gap-2 bg-terminal-bg/60">
            <div className="flex items-center gap-2 text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted">
              <TrendingUp className="w-3.5 h-3.5 text-info" aria-hidden="true" />
              <span>Phase 5 Scaling Ladder Enforcement ({ladderRows.length})</span>
            </div>
            <div className="flex flex-wrap items-center gap-1.5 text-data font-mono">
              {(["ALL", "READY", "LIVE", "DEMOTED"] as const).map((tab) => (
                <Button variant="tab" size="sm" pressed={ladderFilter === tab} key={tab} onClick={() => setLadderFilter(tab)}>
                  {tab}
                </Button>
              ))}
            </div>
          </div>

          {ladderRows.some((r) => r.safety_lock.live_safety_review_required) && (
            <div className="px-4 py-2.5 bg-loss-bg border-b border-loss-border flex flex-wrap items-center justify-between gap-2 text-xs font-mono text-loss">
              <div className="flex items-center gap-2">
                <ShieldAlert className="w-4 h-4 text-loss shrink-0" aria-hidden="true" />
                <span>
                  SAFETY INCIDENT LIVE LOCK ACTIVE:{" "}
                  {ladderRows[0]?.safety_lock.incident_reason ?? "Manual safety review required"}
                </span>
              </div>
              <Link
                href="/risk"
                className="inline-flex min-h-[40px] items-center px-2.5 py-1 rounded bg-loss-solid text-white font-sans font-semibold hover:bg-loss-solid-hover"
              >
                Review &amp; Clear on /risk
              </Link>
            </div>
          )}

          <div className="divide-y divide-terminal-border">
            {ladderRows
              .filter((r) => {
                if (ladderFilter === "READY") return r.eligible_for_next_stage;
                if (ladderFilter === "LIVE") return r.current_stage !== "PAPER_SHADOW";
                if (ladderFilter === "DEMOTED") return r.demotion.is_demoted;
                return true;
              })
              .map((row) => {
                const desiredLots = ladderTargetLots[row.strategy_code] ?? row.next_allowed_lots;
                const targetViolates = desiredLots > row.next_allowed_lots || desiredLots <= row.allowed_max_lots;
                const canScaleUp =
                  row.eligible_for_next_stage && !targetViolates && !row.safety_lock.live_safety_review_required;
                const paperTradesPct = Math.min(100, Math.round((row.paper_summary.trades / 50) * 100));
                const paperDaysPct = Math.min(100, Math.round((row.paper_summary.days / 42) * 100));
                const microPct = Math.min(100, Math.round((row.live_stage_summary.trades / 30) * 100));
                const scaleTradesPct = Math.min(100, Math.round((row.live_stage_summary.trades / 50) * 100));
                const progressPct =
                  row.current_stage === "PAPER_SHADOW"
                    ? Math.round((paperTradesPct + paperDaysPct) / 2)
                    : row.current_stage === "LIVE_MICRO_1_LOT"
                      ? microPct
                      : scaleTradesPct;

                return (
                  <div key={row.strategy_code} className="p-3.5 text-xs font-mono space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="font-semibold text-terminal-text">{row.strategy_code}</span>
                        <span
                          className={`px-2 py-0.5 rounded text-meta font-semibold border ${row.current_stage === "PAPER_SHADOW"
                              ? "bg-terminal-surface border-terminal-border-strong text-terminal-secondary"
                              : row.current_stage === "LIVE_MICRO_1_LOT"
                                ? "bg-violet-bg border-violet-border text-violet"
                                : row.current_stage === "LIVE_SMALL_2_3_LOTS"
                                  ? "bg-profit-bg border-profit-border text-profit"
                                  : "bg-profit-bg border-profit-border text-profit"
                            }`}
                        >
                          {row.current_stage} · {row.allowed_max_lots}L MAX
                        </span>
                        {row.demotion.is_demoted && (
                          <span className="px-2 py-0.5 rounded text-meta font-semibold border bg-loss-bg border-loss-border text-loss">
                            AUTO-DEMOTED TO SHADOW
                          </span>
                        )}
                      </div>

                      <div className="flex flex-wrap items-center gap-2">
                        <label className="inline-flex items-center gap-1 text-data text-terminal-muted">
                          <span>Target Lots ({row.allowed_max_lots + 1}–{row.next_allowed_lots})</span>
                          <input
                            type="number"
                            min={row.allowed_max_lots + 1}
                            max={row.next_allowed_lots}
                            aria-label={`Target lots for ${row.strategy_code}`}
                            value={desiredLots}
                            onChange={(e) =>
                              setLadderTargetLots((prev) => ({
                                ...prev,
                                [row.strategy_code]: Math.min(
                                  row.next_allowed_lots,
                                  Math.max(1, Number(e.target.value) || 1)
                                ),
                              }))
                            }
                            className="terminal-input w-16 py-0.5 text-center"
                          />
                        </label>
                        <Button
                          variant={canScaleUp ? "success" : "outline"}
                          busy={scalingBusyCode === row.strategy_code}
                          busyLabel="Advancing…"
                          disabled={!canScaleUp}
                          onClick={() => requestScaleUp(row)}
                        >
                          {!canScaleUp && <Lock className="w-3 h-3" aria-hidden="true" />}
                          <span>{canScaleUp ? `Scale Up -> ${row.next_stage}` : "Scale-Up Blocked"}</span>
                        </Button>
                      </div>
                    </div>

                    <div className="space-y-1">
                      <div className="flex flex-wrap justify-between text-data text-terminal-secondary tabular-nums">
                        <span>{row.current_stage_label}</span>
                        <span>
                          Next: {row.next_stage} ({row.next_allowed_lots}L) · {progressPct}% gate progress
                        </span>
                      </div>
                      <div
                        role="progressbar"
                        aria-label={`Scaling gate progress for ${row.strategy_code}`}
                        aria-valuemin={0}
                        aria-valuemax={100}
                        aria-valuenow={progressPct}
                        aria-valuetext={`${row.paper_summary.trades} of 50 paper trades, ${row.paper_summary.days} of 42 paper days, ${row.live_stage_summary.trades} live trades at current stage`}
                        className="h-2.5 w-full rounded-full bg-terminal-surface overflow-hidden"
                      >
                        <div
                          className={`h-full rounded-full ${row.eligible_for_next_stage ? "bg-profit-solid" : "bg-info-solid"
                            }`}
                          style={{ width: `${Math.max(3, progressPct)}%` }}
                        />
                      </div>
                      <div className="text-data text-terminal-secondary">
                        {row.paper_summary.trades}/50 paper trades · {row.paper_summary.days}/42 paper days ·{" "}
                        {row.live_stage_summary.trades} live trades at this stage · next step allows up to{" "}
                        {row.next_allowed_lots} lot(s)
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-3 text-data text-terminal-muted tabular-nums">
                      <span>
                        Paper: {row.paper_summary.days}d/42d · {row.paper_summary.trades}/50 trades · Exp {formatInr(row.paper_summary.net_expectancy_inr, 2, { signed: true })} · MaxDD {row.paper_summary.max_drawdown_pct}%/&lt;8%
                      </span>
                      <span>
                        Stage Live: {row.live_stage_summary.trades} trades · Exp {formatInr(row.live_stage_summary.net_expectancy_inr, 2, { signed: true })}
                      </span>
                      <span>
                        Trailing-30 Live: {row.demotion.trailing_live_trades}/{row.demotion.demotion_window_trades}{" "}
                        (Exp{" "}
                        {row.demotion.trailing_live_expectancy_inr !== null
                          ? formatInr(row.demotion.trailing_live_expectancy_inr, 2, { signed: true })
                          : "N/A"}
                        )
                      </span>
                    </div>

                    {(row.blockers.length > 0 || targetViolates) && (
                      <div className="text-data text-warn bg-warn-bg border border-warn-border rounded px-2 py-1">
                        Gate Blockers:{" "}
                        {[
                          ...row.blockers.map(humaniseCode),
                          ...(desiredLots > row.next_allowed_lots
                            ? [humaniseCode(`REQUESTED_${desiredLots}L_EXCEEDS_STEP_${row.next_allowed_lots}L`)]
                            : []),
                          ...(desiredLots <= row.allowed_max_lots
                            ? [`Target must exceed the current maximum of ${row.allowed_max_lots} lot(s)`]
                            : []),
                        ].join(" · ")}
                      </div>
                    )}
                  </div>
                );
              })}
          </div>
        </div>

        <div className="terminal-card overflow-x-auto">
          <div className="px-4 py-2.5 border-b border-terminal-border text-xs font-mono font-semibold uppercase tracking-wider text-terminal-muted bg-terminal-bg/60">
            Versioned Strategy Registry ({strategies.length})
          </div>
          <Table caption="Versioned strategy registry with stage, paper evidence and scaling eligibility">
            <TableHead>
              <Tr>
                <Th scope="col" className="">Code</Th>
                <Th scope="col" className="">Category</Th>
                <Th scope="col" className="">Style</Th>
                <Th scope="col" className="">Defined Risk</Th>
                <Th scope="col" className="">Regimes</Th>
                <Th scope="col" className="">Max Hold</Th>
                <Th scope="col" className="">Action</Th>
              </Tr>
            </TableHead>
            <tbody className="divide-y divide-terminal-border">
              {strategies.length === 0 ? (
                <Tr>
                  <Td colSpan={7} className="text-center text-terminal-muted font-sans">
                    No strategies loaded.
                  </Td>
                </Tr>
              ) : (
                strategies.map((s) => (
                  <Tr key={s.id} className="hover:bg-terminal-surface/60 transition-colors">
                    <Td className="font-semibold text-terminal-text">
                      {s.strategy_code}{" "}
                      <span className="text-terminal-muted font-normal">v{s.active_version}</span>
                    </Td>
                    <Td className="text-info font-medium">{s.category}</Td>
                    <Td className="text-terminal-secondary">{s.trading_style}</Td>
                    <Td className="">
                      <span
                        className={`inline-flex px-1.5 py-0.5 rounded text-meta font-semibold border ${s.is_defined_risk
                            ? "bg-profit-bg border-profit-border text-profit"
                            : "bg-loss-bg border-loss-border text-loss"
                          }`}
                      >
                        {s.is_defined_risk ? "YES" : "NO"}
                      </span>
                    </Td>
                    <Td className="text-terminal-muted">
                      {s.eligible_regimes.join(", ")}
                    </Td>
                    <Td className="text-terminal-secondary">
                      {s.max_holding_minutes}m
                    </Td>
                    <Td className="">
                      <Button variant="outline" className="text-data font-sans" onClick={() => runQuickBacktest(s.strategy_code)}>
                        Run Backtest
                      </Button>
                    </Td>
                  </Tr>
                ))
              )}
            </tbody>
          </Table>
        </div>

        <ConfirmAction
          open={scaleConfirmItem !== null}
          title={scaleConfirmItem ? `Scale up ${scaleConfirmItem.strategy_code}?` : "Scale up strategy?"}
          tone="live"
          confirmLabel="Confirm scale-up"
          busy={scalingBusyCode !== null}
          requireCheckboxLabel={
            scaleConfirmItem
              ? `I understand this raises live exposure for ${scaleConfirmItem.strategy_code} to ${ladderTargetLots[scaleConfirmItem.strategy_code] ?? scaleConfirmItem.next_allowed_lots} lot(s) and that live trades can lose real money.`
              : undefined
          }
          onCancel={() => setScaleConfirmItem(null)}
          onConfirm={() => {
            if (scaleConfirmItem) void executeScaleUp(scaleConfirmItem);
          }}
          body={
            scaleConfirmItem ? (
              <div className="space-y-2">
                <p>
                  <strong>Stage change:</strong> {scaleConfirmItem.current_stage} →{" "}
                  {scaleConfirmItem.next_stage}
                </p>
                <p>
                  <strong>Max lots:</strong> {scaleConfirmItem.allowed_max_lots} →{" "}
                  {ladderTargetLots[scaleConfirmItem.strategy_code] ?? scaleConfirmItem.next_allowed_lots}{" "}
                  lot(s)
                </p>
                <p>
                  <strong>Paper evidence:</strong> {scaleConfirmItem.paper_summary.trades} trades over{" "}
                  {scaleConfirmItem.paper_summary.days} days · expectancy{" "}
                  {formatInr(scaleConfirmItem.paper_summary.net_expectancy_inr, 2, { signed: true })}/trade ·
                  win rate {formatNumber(scaleConfirmItem.paper_summary.win_rate_pct, 1)}% · max drawdown{" "}
                  {formatNumber(scaleConfirmItem.paper_summary.max_drawdown_pct, 2)}%
                </p>
                <p>
                  <strong>Live-stage evidence:</strong> {scaleConfirmItem.live_stage_summary.trades} trades ·
                  expectancy {formatInr(scaleConfirmItem.live_stage_summary.net_expectancy_inr, 2, { signed: true })}/trade
                  · max drawdown {formatNumber(scaleConfirmItem.live_stage_summary.max_drawdown_pct, 2)}%
                </p>
                <p>
                  This only raises the allowed size. It does not place an order, but future approved
                  trades for this strategy may use the larger size with real money.
                </p>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
