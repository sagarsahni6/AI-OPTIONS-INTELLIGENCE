"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { LogIn, X } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { GammaBlastRadarPanel } from "@/components/common/GammaBlastBadge";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  PayoffRiskStrip,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import type { DataProvenance } from "@/types/trading";
import type { GammaBlastSignal, GexV2ProfileResponse, VrpSviDashboardResponse } from "@/types/v2";

interface OptionLegCell {
  token: string;
  trading_symbol: string;
  ltp: string;
  bid_price: string | null;
  ask_price: string | null;
  volume: number;
  open_interest: number;
  oi_change?: number | null;
  oi_buildup?: string | null;
  iv: string | null;
  delta: string;
  gamma: string;
  theta: string;
  vega: string;
  prob_itm?: string;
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
  synthetic_forward_price?: string;
  atm_strike: string;
  pcr_oi: string | null;
  pcr_volume: string | null;
  atm_iv: string | null;
  iv_skew_25d?: string | null;
  iv_term_spread?: string | null;
  total_net_gex?: string | null;
  gamma_flip_strike?: string | null;
  oi_resistance_strike?: string | null;
  oi_support_strike?: string | null;
  expected_move_points: string | null;
  expected_move_pct: string | null;
  max_pain_strike: string | null;
  greeks_flow?: {
    net_call_oi_change: number;
    net_put_oi_change: number;
    call_delta_flow: string;
    put_delta_flow: string;
    dominant_positioning: string;
  };
  gamma_blast?: GammaBlastSignal | null;
  snapshot_ts_utc: string;
  provenance: DataProvenance;
  strikes: OptionStrikeRow[];
}

interface SelectedLeg {
  optionType: "CE" | "PE";
  strike: string;
  leg: OptionLegCell;
}

function humaniseCode(code: string): string {
  return code
    .replaceAll("_", " ")
    .toLowerCase()
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function buildupLabel(tag?: string | null): { text: string; tone: "profit" | "loss" | "info" | "warn" } | null {
  switch (tag) {
    case "LONG_BUILDUP":
      return { text: "Long buildup", tone: "profit" };
    case "SHORT_BUILDUP":
      return { text: "Short buildup", tone: "loss" };
    case "SHORT_COVERING":
      return { text: "Short covering", tone: "info" };
    case "LONG_UNWINDING":
      return { text: "Long unwinding", tone: "warn" };
    default:
      return tag ? { text: humaniseCode(tag), tone: "info" } : null;
  }
}

function liquidityLabel(score: string): { text: string; tone: "profit" | "warn" | "loss" | "neutral" } {
  const n = Number(score);
  if (!Number.isFinite(n)) return { text: "Liquidity unknown", tone: "neutral" };
  if (n >= 70) return { text: `Liquid (${formatNumber(n, 0)})`, tone: "profit" };
  if (n >= 40) return { text: `Moderate (${formatNumber(n, 0)})`, tone: "warn" };
  return { text: `Illiquid (${formatNumber(n, 0)})`, tone: "loss" };
}

function OiCell({ leg, maxOi, align }: { leg: OptionLegCell | null; maxOi: number; align: "left" | "right" }) {
  if (!leg) return <span className="text-terminal-muted">—</span>;
  const pct = maxOi > 0 ? Math.min(100, (leg.open_interest / maxOi) * 100) : 0;
  const buildup = buildupLabel(leg.oi_buildup);
  return (
    <span className="relative block min-w-[110px]">
      <span
        aria-hidden="true"
        className="absolute inset-y-0 rounded bg-sky-100 dark:bg-sky-900/40"
        style={align === "right" ? { right: 0, width: `${pct}%` } : { left: 0, width: `${pct}%` }}
      />
      <span className="relative block px-1">
        {formatNumber(leg.open_interest, 0)}
        {leg.oi_change != null && leg.oi_change !== 0 && (
          <span className={leg.oi_change > 0 ? "text-emerald-700" : "text-rose-700"}>
            {" "}
            ({leg.oi_change > 0 ? "+" : "−"}
            {formatNumber(Math.abs(leg.oi_change), 0)})
          </span>
        )}
      </span>
      {buildup && (
        <span className="relative block px-1 pt-0.5">
          <StatusPill tone={buildup.tone}>{buildup.text}</StatusPill>
        </span>
      )}
    </span>
  );
}

const UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];

export default function OptionChainPage() {
  const { activeProvenance } = useTerminal();
  const [underlying, setUnderlying] = useState("NIFTY");
  const [expiry, setExpiry] = useState<string>("");
  const [chain, setChain] = useState<OptionChainData | null>(null);
  const [vrpDash, setVrpDash] = useState<VrpSviDashboardResponse | null>(null);
  const [gexV2, setGexV2] = useState<GexV2ProfileResponse | null>(null);
  const [nearAtmOnly, setNearAtmOnly] = useState(false);
  const [notice, setNotice] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [vrpError, setVrpError] = useState<string | null>(null);
  const [gexError, setGexError] = useState<string | null>(null);
  const [selected, setSelected] = useState<SelectedLeg | null>(null);
  const [ticketSide, setTicketSide] = useState<"BUY" | "SELL">("BUY");
  const [ticketLots, setTicketLots] = useState("1");
  const [lotSize, setLotSize] = useState<string>("");
  const [lotSizeSource, setLotSizeSource] = useState<string>("lot size not loaded yet");
  const [stageConfirmOpen, setStageConfirmOpen] = useState(false);
  const [staging, setStaging] = useState(false);
  const [staged, setStaged] = useState<{ id: string; symbol: string } | null>(null);
  const [stageError, setStageError] = useState<string | null>(null);
  const underlyingRef = useRef(underlying);
  const expiryRef = useRef(expiry);
  underlyingRef.current = underlying;
  expiryRef.current = expiry;

  const handleOptionStream = useCallback((msg: LiveStreamMessage) => {
    if (msg.channel !== "market:options") return;
    const p = msg.payload;
    if (p.underlying_name !== underlyingRef.current) return;
    if (Array.isArray(p.strikes)) {
      if (expiryRef.current && typeof p.expiry_date === "string" && p.expiry_date !== expiryRef.current) {
        return;
      }
      setChain(p as unknown as OptionChainData);
      setNotice(null);
      setLoading(false);
      return;
    }
    setChain((prev) =>
      prev
        ? {
            ...prev,
            spot_price: String(p.spot_price ?? prev.spot_price),
            pcr_oi: p.pcr_oi != null ? String(p.pcr_oi) : prev.pcr_oi,
            snapshot_ts_utc: String(p.snapshot_ts_utc ?? msg.ts_utc),
          }
        : prev
    );
  }, []);

  const { connected: wsConnected, sendJson } = useLiveStream(["market:options"], {
    onMessage: handleOptionStream,
  });

  useEffect(() => {
    if (!wsConnected || !getStoredAccessToken()) return;
    sendJson({
      action: "subscribe_options",
      underlying,
      expiry_date: expiry || null,
    });
  }, [wsConnected, underlying, expiry, sendJson]);

  const loadChain = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      setLoading(false);
      return;
    }
    setAuthenticated(true);
    const qs = new URLSearchParams({ underlying: underlyingRef.current });
    if (expiryRef.current) qs.set("expiry_date", expiryRef.current);
    try {
      const res = await apiRequest<OptionChainData>(`/market/options/chain?${qs.toString()}`);
      setChain(res);
      setNotice(null);
      if (!expiryRef.current && res.expiry_date) setExpiry(res.expiry_date);
    } catch (e) {
      if (!(e instanceof ApiError && e.code === "ABORTED")) {
        setNotice(e instanceof Error ? e.message : "Failed to load option chain");
      }
    } finally {
      setLoading(false);
    }
  }, []);

  const loadAnalytics = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    const q = new URLSearchParams({ symbol: underlyingRef.current });
    if (expiryRef.current) q.set("expiry_date", expiryRef.current);
    try {
      const res = await apiRequest<VrpSviDashboardResponse>(`/analytics/vrp-dashboard?${q.toString()}`);
      setVrpDash(res);
      setVrpError(null);
    } catch (e) {
      setVrpError(e instanceof Error ? e.message : "VRP dashboard unavailable");
    }
    try {
      const res = await apiRequest<GexV2ProfileResponse>(`/analytics/gex-v2?${q.toString()}`);
      setGexV2(res);
      setGexError(null);
    } catch (e) {
      setGexError(e instanceof Error ? e.message : "GEX v2 profile unavailable");
    }
  }, []);

  const loadLotSize = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const rows = await apiRequest<Array<{ underlying_name: string; instrument_type: string; lot_size: number }>>(
        "/market/watchlist"
      );
      const match =
        rows.find((r) => r.underlying_name === underlyingRef.current && r.instrument_type === "INDEX") ??
        rows.find((r) => r.underlying_name === underlyingRef.current);
      if (match && match.lot_size > 0) {
        setLotSize(String(match.lot_size));
        setLotSizeSource(`lot size from scrip master (watchlist) for ${underlyingRef.current}`);
      } else {
        setLotSizeSource("lot size not found in scrip master — enter it manually");
      }
    } catch (e) {
      setLotSizeSource(
        `lot size lookup failed (${e instanceof Error ? e.message : "error"}) — enter it manually`
      );
    }
  }, []);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    setSelected(null);
    setStaged(null);
    void loadChain();
    void loadAnalytics();
    void loadLotSize();
  }, [underlying, expiry, loadChain, loadAnalytics, loadLotSize]);

  usePolling(loadChain, wsConnected ? 15000 : 5000, {
    enabled: authenticated === true,
    runImmediately: false,
  });

  const strikes = chain?.strikes ?? [];
  const atmIdx = strikes.findIndex((s) => s.is_atm);
  const visibleStrikes =
    nearAtmOnly && atmIdx >= 0
      ? strikes.slice(Math.max(0, atmIdx - 8), Math.min(strikes.length, atmIdx + 9))
      : strikes;
  const spotValue = Number(chain?.spot_price ?? 0);
  const snapshotMs = chain?.snapshot_ts_utc ? Date.parse(chain.snapshot_ts_utc) : null;
  const maxOi = useMemo(
    () =>
      Math.max(
        1,
        ...visibleStrikes.flatMap((s) => [s.CE?.open_interest ?? 0, s.PE?.open_interest ?? 0])
      ),
    [visibleStrikes]
  );
  // Spot divider goes before the first strike above spot.
  const spotDividerIdx = useMemo(() => {
    if (!(spotValue > 0)) return -1;
    return visibleStrikes.findIndex((s) => Number(s.strike_price) > spotValue);
  }, [visibleStrikes, spotValue]);

  // ---- Order ticket payoff (single leg, expiry payoff) ----
  const ticket = useMemo(() => {
    if (!selected || !chain) return null;
    const premium = Number(selected.leg.ltp);
    const strike = Number(selected.strike);
    const lots = Math.max(1, Math.floor(Number(ticketLots) || 1));
    const lot = Number(lotSize);
    const qty = Number.isFinite(lot) && lot > 0 ? lots * lot : null;
    const breakeven =
      Number.isFinite(premium) && Number.isFinite(strike)
        ? selected.optionType === "CE"
          ? strike + premium
          : strike - premium
        : null;
    const debit = qty !== null && Number.isFinite(premium) ? premium * qty : null;
    const maxLoss = ticketSide === "BUY" ? debit : null; // short single leg: uncapped
    const maxGain = ticketSide === "SELL" ? debit : null; // long single leg: uncapped
    const margin = ticketSide === "BUY" ? debit : null; // short margin needs broker SPAN — unavailable here
    const payoffAt = (spotAtExpiry: number) => {
      if (qty === null || !Number.isFinite(premium) || !Number.isFinite(strike)) return 0;
      const intrinsic =
        selected.optionType === "CE"
          ? Math.max(0, spotAtExpiry - strike)
          : Math.max(0, strike - spotAtExpiry);
      const perUnit = ticketSide === "BUY" ? intrinsic - premium : premium - intrinsic;
      return perUnit * qty;
    };
    const shocks =
      spotValue > 0 && qty !== null
        ? [-2, -1, 1, 2].map((pct) => ({
            label: `${pct > 0 ? "+" : ""}${pct}%`,
            pnlInr: payoffAt(spotValue * (1 + pct / 100)),
          }))
        : [];
    return { premium, strike, lots, qty, breakeven, debit, maxLoss, maxGain, margin, shocks };
  }, [selected, chain, ticketSide, ticketLots, lotSize, spotValue]);

  async function stageForApproval() {
    if (!selected || !ticket) return;
    setStaging(true);
    setStageError(null);
    try {
      const res = await apiRequest<{ id: string; trading_symbol: string }>("/approvals/proposals", {
        method: "POST",
        // CreateProposalRequest forbids extra fields: quantity travels in
        // the leg payload; the risk engine sizes the final proposal.
        body: JSON.stringify({
          trading_symbol: selected.leg.trading_symbol,
          strategy_code: selected.optionType === "CE" ? "LONG_CALL_MOMENTUM" : "LONG_PUT_MOMENTUM",
          side: ticketSide,
          order_type: "LIMIT",
          ttl_seconds: 120,
          legs: [
            {
              trading_symbol: selected.leg.trading_symbol,
              side: ticketSide,
              option_type: selected.optionType,
              strike_price: selected.strike,
              premium: selected.leg.ltp,
              quantity: ticket.qty ?? 1,
            },
          ],
        }),
      });
      setStaged({ id: res.id, symbol: res.trading_symbol });
      setStageConfirmOpen(false);
    } catch (e) {
      setStageError(e instanceof Error ? e.message : "Failed to stage proposal");
      setStageConfirmOpen(false);
    } finally {
      setStaging(false);
    }
  }

  const selectLeg = (optionType: "CE" | "PE", row: OptionStrikeRow) => {
    const leg = optionType === "CE" ? row.CE : row.PE;
    if (!leg) return;
    setSelected({ optionType, strike: row.strike_price, leg });
    setStaged(null);
    setStageError(null);
  };

  const chainStale = notice !== null && chain !== null;

  const thClass = "px-2 py-2.5 sticky top-0 bg-terminal-panel z-20";
  const strikeThClass = `${thClass} left-0 z-30 text-center border-x border-terminal-border text-terminal-text font-bold`;
  const strikeTdClass = "px-3 py-1.5 sticky left-0 z-10 text-center font-bold border-x border-terminal-border bg-terminal-panel";

  const renderLtpCell = (optionType: "CE" | "PE", row: OptionStrikeRow, bg: string) => {
    const leg = optionType === "CE" ? row.CE : row.PE;
    if (!leg) return <td className={`px-2 py-1.5 text-terminal-muted ${bg}`}>—</td>;
    const strikeNum = Number(row.strike_price);
    const itm = spotValue > 0 && (optionType === "CE" ? strikeNum < spotValue : strikeNum > spotValue);
    const isSelected =
      selected?.leg.token === leg.token && selected?.optionType === optionType;
    return (
      <td className={`px-2 py-1 ${bg}`}>
        <button
          type="button"
          onClick={(e) => { e.stopPropagation(); selectLeg(optionType, row); }}
          aria-pressed={isSelected}
          aria-label={`Select ${leg.trading_symbol} ${optionType} ${row.strike_price} for order ticket, LTP ${leg.ltp}`}
          className={`min-h-[40px] w-full rounded px-1.5 py-1 text-right font-semibold text-terminal-text hover:bg-sky-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-sky-600 ${isSelected ? "bg-sky-200 ring-1 ring-sky-600" : ""}`}
        >
          <span className="block tabular-nums">{formatNumber(leg.ltp, 2)}</span>
          <span className="flex flex-wrap justify-end gap-1 pt-0.5">
            {itm && <StatusPill tone="info">ITM</StatusPill>}
            {leg.warnings.map((w) => (
              <StatusPill key={w} tone="warn">
                {humaniseCode(w)}
              </StatusPill>
            ))}
          </span>
        </button>
      </td>
    );
  };

  const renderGreeks = (leg: OptionLegCell | null, bg: string) => (
    <>
      <td className={`px-2 py-1.5 text-terminal-secondary ${bg}`}>{leg?.gamma ?? "—"}</td>
      <td className={`px-2 py-1.5 text-terminal-secondary ${bg}`}>{leg?.vega ?? "—"}</td>
      <td className={`px-2 py-1.5 text-terminal-secondary ${bg}`}>{leg?.theta ?? "—"}</td>
    </>
  );

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Options Chain & Greeks"
          subtitle="BSM European Greeks, solved IV, PCR, expected move, and liquidity scoring"
          badge={
            <>
              <ProvenanceBadge label={chain?.provenance || activeProvenance} />
              <StatusPill tone={wsConnected ? "profit" : "neutral"}>
                {wsConnected ? "WS LIVE" : "REST"}
              </StatusPill>
              <StaleChip updatedAt={snapshotMs} />
            </>
          }
          actions={
            <div className="flex flex-wrap items-center gap-2 text-xs font-mono">
              <select
                aria-label="Select underlying"
                value={underlying}
                onChange={(e) => {
                  setUnderlying(e.target.value);
                  setExpiry("");
                }}
                className="terminal-input min-h-[40px]"
              >
                {UNDERLYINGS.map((u) => (
                  <option key={u} value={u}>
                    {u}
                  </option>
                ))}
              </select>
              <select
                aria-label="Select expiry date"
                value={expiry}
                onChange={(e) => setExpiry(e.target.value)}
                className="terminal-input min-h-[40px]"
              >
                {(chain?.available_expiries || []).map((exp) => (
                  <option key={exp} value={exp}>
                    {exp}
                  </option>
                ))}
              </select>
              <Button
                variant={nearAtmOnly ? "primary" : "outline"}
                aria-pressed={nearAtmOnly}
                onClick={() => setNearAtmOnly((v) => !v)}
              >
                {nearAtmOnly ? "Near ATM (±8)" : "All Strikes"}
              </Button>
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to load the live/simulated option chain and Greeks.
            </p>
            <Link
              href="/login?next=/option-chain"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-sky-700 hover:bg-sky-800 px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view option chain
            </Link>
          </div>
        )}

        {notice && !chain && authenticated && (
          <PanelError message={`Option chain unavailable: ${notice}`} onRetry={() => void loadChain()} />
        )}
        {chainStale && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-amber-800">
            <span>Refresh failed ({notice}) — showing last chain snapshot. Verify before trading.</span>
            <Button variant="outline" onClick={() => void loadChain()}>
              Retry
            </Button>
          </div>
        )}
        {!notice && chain?.provenance === "STALE" && (
          <NoticeBanner
            tone="warning"
            message="Option contract quotes carry exchange last-session/delayed timestamps (>5s). Displaying latest chain snapshot; live order safety checks enforce fresh market hours."
          />
        )}

        {loading && !chain && authenticated ? (
          <SkeletonRows rows={8} />
        ) : chain ? (
          <div className={`space-y-2.5 ${chainStale ? "opacity-60" : ""}`}>
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5">
              <StatCard
                label="Spot / Synthetic fwd"
                value={`${formatNumber(chain.spot_price, 2)} / ${formatNumber(chain.synthetic_forward_price ?? chain.spot_price, 2)}`}
                sub={<StaleChip updatedAt={snapshotMs} />}
              />
              <StatCard
                label="PCR (OI / Vol)"
                value={`${chain.pcr_oi ?? "—"} / ${chain.pcr_volume ?? "—"}`}
              />
              <StatCard
                label="ATM IV / 25Δ skew"
                value={`${chain.atm_iv ? `${chain.atm_iv}%` : "Unavailable"} / ${chain.iv_skew_25d ? `${chain.iv_skew_25d}%` : "—"}`}
                tone={chain.atm_iv ? "neutral" : "warn"}
              />
              <StatCard
                label="1-SD expected move"
                value={`±${chain.expected_move_points ?? "—"} (${chain.expected_move_pct ?? "—"}%)`}
              />
              <StatCard
                label="Max pain / OI walls"
                value={`${chain.max_pain_strike ?? "—"} (${chain.oi_support_strike ?? "—"}–${chain.oi_resistance_strike ?? "—"})`}
              />
              <StatCard
                label="Net GEX / flip"
                value={`${chain.total_net_gex ?? "Unavailable"} · ${chain.gamma_flip_strike ?? "—"}`}
                tone={chain.total_net_gex ? "neutral" : "warn"}
              />
            </div>

            {chain.greeks_flow && (
              <div className="terminal-card px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs font-mono tabular-nums">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-terminal-muted">POSITIONING:</span>
                  <StatusPill tone="info">{chain.greeks_flow.dominant_positioning.replaceAll("_", " ")}</StatusPill>
                  <span className="text-terminal-secondary">
                    CE ΔOI {formatNumber(chain.greeks_flow.net_call_oi_change, 0)} (ΔFlow{" "}
                    {chain.greeks_flow.call_delta_flow})
                  </span>
                  <span className="text-terminal-secondary">
                    PE ΔOI {formatNumber(chain.greeks_flow.net_put_oi_change, 0)} (ΔFlow{" "}
                    {chain.greeks_flow.put_delta_flow})
                  </span>
                </div>
                <span className="text-[11px] text-terminal-muted">
                  Click any LTP in the chain to open its order ticket.
                </span>
              </div>
            )}

            <GammaBlastRadarPanel signal={chain.gamma_blast} />

            <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-xs">
              <section aria-label="VRP and SVI dashboard" className="terminal-card p-3.5 space-y-2.5">
                <SectionHeader title="VRP (IV − 20D HV) & SVI vol surface" />
                {vrpError && !vrpDash ? (
                  <PanelError message={`VRP dashboard unavailable: ${vrpError}`} onRetry={() => void loadAnalytics()} />
                ) : vrpDash ? (
                  <div className={vrpError ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                    {vrpError && <p className="text-amber-800">Refresh failed ({vrpError}) — showing last VRP data.</p>}
                    <div className="flex flex-wrap justify-end">
                      <StatusPill tone={vrpDash.short_vol_gating.short_vol_allowed ? "profit" : "warn"}>
                        Short-vol gate: {vrpDash.short_vol_gating.regime_band} ({vrpDash.short_vol_gating.size_multiplier}x)
                      </StatusPill>
                    </div>
                    <div className="grid grid-cols-4 gap-2 font-mono text-[11px] tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">ATM IV</div>
                        <div className="font-semibold text-terminal-text">{vrpDash.atm_iv_pct ?? "—"}%</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">20D HV</div>
                        <div className="font-semibold text-terminal-text">{vrpDash.hv_20_pct ?? "—"}%</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">VRP PTS</div>
                        <div className={`font-semibold ${(vrpDash.atm_vrp_pct ?? 0) >= 0 ? "text-emerald-700" : "text-rose-700"}`}>
                          {vrpDash.atm_vrp_pct !== null
                            ? `${vrpDash.atm_vrp_pct >= 0 ? "+" : ""}${vrpDash.atm_vrp_pct}`
                            : "—"}
                        </div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">IVP / IVR</div>
                        <div className="font-semibold text-terminal-text">
                          {vrpDash.iv_percentile ?? "—"} / {vrpDash.iv_rank ?? "—"}
                        </div>
                      </div>
                    </div>
                    {vrpDash.primary_strike_buckets.length > 0 && (
                      <div className="grid grid-cols-2 sm:grid-cols-5 gap-1.5 font-mono text-[11px]">
                        {vrpDash.primary_strike_buckets.map((b) => (
                          <div key={b.bucket} className="rounded border border-terminal-border bg-terminal-surface px-2 py-1">
                            <div className="text-terminal-muted break-words">{b.bucket}</div>
                            <div className="text-terminal-text font-semibold">
                              IV {b.mean_iv_pct ?? "—"}% · VRP{" "}
                              {b.vrp_pct !== null ? `${b.vrp_pct >= 0 ? "+" : ""}${b.vrp_pct}` : "—"}
                            </div>
                          </div>
                        ))}
                      </div>
                    )}
                    {(vrpDash.primary_svi.wing_mispricings || []).length > 0 && (
                      <div className="text-[11px] font-mono text-amber-900 bg-amber-50 border border-amber-200 rounded px-2.5 py-1.5">
                        SVI Wing Mispricings:{" "}
                        {(vrpDash.primary_svi.wing_mispricings || [])
                          .slice(0, 3)
                          .map((f) => `${f.strike_price} ${f.signal} (${f.edge_pts > 0 ? "+" : ""}${f.edge_pts}v)`)
                          .join(" · ")}
                      </div>
                    )}
                  </div>
                ) : (
                  <SkeletonRows rows={2} />
                )}
              </section>

              <section aria-label="GEX v2 dealer positioning" className="terminal-card p-3.5 space-y-2.5">
                <SectionHeader title="GEX v2 dealer positioning & outcome validation" />
                {gexError && !gexV2 ? (
                  <PanelError message={`GEX v2 unavailable: ${gexError}`} onRetry={() => void loadAnalytics()} />
                ) : gexV2 ? (
                  <div className={gexError ? "opacity-60 space-y-2.5" : "space-y-2.5"}>
                    {gexError && <p className="text-amber-800">Refresh failed ({gexError}) — showing last GEX data.</p>}
                    <div className="flex flex-wrap justify-end">
                      <StatusPill tone={gexV2.may_gate_trades ? "profit" : "neutral"}>
                        {gexV2.may_gate_trades ? "Validated gate active" : "Telemetry only (pending 20+ outcomes)"}
                      </StatusPill>
                    </div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-[11px] tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">NET GEX</div>
                        <div className="font-semibold text-terminal-text">{gexV2.total_net_gex_cr} Cr</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">GAMMA FLIP</div>
                        <div className="font-semibold text-terminal-text">{gexV2.gamma_flip_level ?? "—"}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">DEALER REGIME</div>
                        <div className="font-semibold text-terminal-text break-words">{gexV2.dealer_regime}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">INTRADAY BIAS</div>
                        <div className="font-semibold text-terminal-text">{gexV2.intraday_bias_signal}</div>
                      </div>
                    </div>
                    <div className="text-[11px] font-mono text-terminal-secondary bg-terminal-bg border border-terminal-border rounded px-2.5 py-1.5 flex flex-wrap justify-between gap-2">
                      <span>
                        0DTE Inputs: Center {gexV2.zero_dte_strike_inputs.iron_fly_center_strike ?? "—"} · Call Wall{" "}
                        {gexV2.zero_dte_strike_inputs.recommended_short_call_strike ?? "—"} · Put Wall{" "}
                        {gexV2.zero_dte_strike_inputs.recommended_short_put_strike ?? "—"}
                      </span>
                      {gexV2.outcome_validation && (
                        <span>
                          Samples {gexV2.outcome_validation.sample_count}/
                          {gexV2.outcome_validation.min_samples_required}
                        </span>
                      )}
                    </div>
                  </div>
                ) : (
                  <SkeletonRows rows={2} />
                )}
              </section>
            </div>
          </div>
        ) : null}

        {/* Order ticket */}
        {selected && chain && ticket && (
          <section aria-label="Order ticket" className="terminal-card border-sky-300 p-4 space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-terminal-text">
                  Order ticket — {selected.leg.trading_symbol}
                </h2>
                <p className="text-[11px] text-terminal-muted">
                  {underlying} {selected.strike} {selected.optionType} · expiry {chain.expiry_date} ·
                  LTP {formatInr(selected.leg.ltp)} · Bid/Ask {formatInr(selected.leg.bid_price, 2, { fallback: "—" })}/
                  {formatInr(selected.leg.ask_price, 2, { fallback: "—" })} · IV {selected.leg.iv ?? "—"}% · Δ{" "}
                  {selected.leg.delta} · Γ {selected.leg.gamma} · Vega {selected.leg.vega} · θ {selected.leg.theta}
                </p>
              </div>
              <Button variant="ghost" aria-label="Close order ticket" onClick={() => setSelected(null)}>
                <X className="w-4 h-4" aria-hidden="true" />
                Close
              </Button>
            </div>

            <div className="flex flex-wrap items-end gap-3 text-xs">
              <div>
                <span className="block text-[11px] font-medium text-terminal-muted mb-1">Side</span>
                <div role="radiogroup" aria-label="Order side" className="flex gap-1">
                  {(["BUY", "SELL"] as const).map((s) => (
                    <button
                      key={s}
                      type="button"
                      role="radio"
                      aria-checked={ticketSide === s}
                      onClick={() => setTicketSide(s)}
                      className={`min-h-[40px] px-4 py-2 rounded-md border text-xs font-semibold ${
                        ticketSide === s
                          ? s === "BUY"
                            ? "bg-sky-700 border-sky-700 text-white"
                            : "bg-rose-700 border-rose-700 text-white"
                          : "bg-terminal-panel border-terminal-border-strong text-terminal-secondary"
                      }`}
                    >
                      {s}
                    </button>
                  ))}
                </div>
              </div>
              <label className="space-y-1">
                <span className="block text-[11px] font-medium text-terminal-muted">Lots</span>
                <input
                  type="number"
                  min={1}
                  max={50}
                  value={ticketLots}
                  onChange={(e) => setTicketLots(e.target.value)}
                  className="terminal-input w-20 min-h-[40px]"
                />
              </label>
              <label className="space-y-1">
                <span className="block text-[11px] font-medium text-terminal-muted">
                  Lot size (units/lot)
                </span>
                <input
                  type="number"
                  min={1}
                  value={lotSize}
                  onChange={(e) => setLotSize(e.target.value)}
                  placeholder="Enter lot size"
                  className="terminal-input w-28 min-h-[40px]"
                />
                <span className="block text-[11px] text-terminal-muted">{lotSizeSource}</span>
              </label>
              <div className="font-mono tabular-nums text-terminal-secondary">
                Qty: {ticket.qty !== null ? `${formatNumber(ticket.qty, 0)} units` : "enter lot size"} ·{" "}
                {ticketSide === "BUY" ? "Debit" : "Credit"}:{" "}
                {ticket.debit !== null ? formatInr(ticket.debit) : "—"}
              </div>
            </div>

            <PayoffRiskStrip
              maxLossInr={ticket.maxLoss ?? undefined}
              maxGainInr={ticket.maxGain ?? undefined}
              breakevens={ticket.breakeven !== null ? [ticket.breakeven] : undefined}
              marginInr={ticket.margin ?? undefined}
              spot={spotValue > 0 ? spotValue : undefined}
              shocks={ticket.shocks}
            />
            <p className="text-[11px] text-terminal-muted">
              Expiry payoff for this single leg at the current LTP premium.
              {ticketSide === "SELL"
                ? " A short single leg has uncapped loss and broker SPAN margin — margin is shown as unavailable here and is enforced by the risk engine at staging."
                : " A long single leg has uncapped gain; margin shown equals the premium debit."}{" "}
              Shock P&amp;L values are expiry-payoff estimates, not live MTM.
            </p>

            {stageError && <PanelError message={`Staging failed: ${stageError}`} />}
            {staged ? (
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <StatusPill tone="profit">Proposal staged</StatusPill>
                <span className="text-terminal-secondary">
                  {staged.symbol} is waiting for review.
                </span>
                <Link
                  href={`/approvals?proposal_id=${encodeURIComponent(staged.id)}`}
                  className="inline-flex min-h-[40px] items-center rounded-md bg-sky-700 hover:bg-sky-800 px-3 py-2 font-semibold text-white"
                >
                  Review proposal in Approvals
                </Link>
              </div>
            ) : (
              <div className="flex flex-wrap gap-2">
                <Link
                  href={`/paper-trading?symbol=${encodeURIComponent(selected.leg.trading_symbol)}&side=${ticketSide}&lots=${ticket.lots}&option_type=${selected.optionType}&strike=${encodeURIComponent(selected.strike)}`}
                  className="inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface px-4 py-2 text-xs font-semibold text-terminal-text"
                >
                  Open in Paper Trading (no real money)
                </Link>
                <Button variant="live" busy={staging} onClick={() => setStageConfirmOpen(true)}>
                  Stage for Approval (can go LIVE)
                </Button>
              </div>
            )}
          </section>
        )}

        <div className="flex flex-wrap items-center gap-4 text-[11px] text-terminal-muted">
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-sky-100 border border-sky-200" aria-hidden="true" />
            CE in-the-money shading (also labelled ITM)
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-amber-100 border border-amber-200" aria-hidden="true" />
            PE in-the-money shading (also labelled ITM)
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-sky-200 border border-sky-300" aria-hidden="true" />
            ATM strike
          </span>
          <span>OI bars are scaled to the largest OI in view. LTP colours are neutral — click an LTP to open its ticket.</span>
        </div>

        {chain && (
          <div className="terminal-card overflow-auto max-h-[68vh]">
            <p className="px-3 pt-2 text-[11px] text-terminal-muted">
              Scroll horizontally for all Greeks → · Strike column and header stay visible while scrolling.
            </p>
            <table className="w-full min-w-[1500px] text-[11px] font-mono tabular-nums text-right">
              <caption className="sr-only">
                {underlying} option chain for expiry {chain.expiry_date}: call and put open
                interest with change, implied volatility, delta, gamma, vega, theta, bid/ask,
                liquidity and last traded price by strike. Spot is {chain.spot_price}.
              </caption>
              <thead className="terminal-table-head whitespace-nowrap">
                <tr>
                  <th scope="col" className={thClass}>CE OI (ΔOI)</th>
                  <th scope="col" className={thClass}>CE IV%</th>
                  <th scope="col" className={thClass}>CE Δ / P(ITM)%</th>
                  <th scope="col" className={thClass}>CE Γ</th>
                  <th scope="col" className={thClass}>CE Vega</th>
                  <th scope="col" className={thClass}>CE θ</th>
                  <th scope="col" className={thClass}>CE Bid/Ask</th>
                  <th scope="col" className={thClass}>CE Liquidity</th>
                  <th scope="col" className={`${thClass} font-semibold text-terminal-text`}>CE LTP</th>
                  <th scope="col" className={strikeThClass}>STRIKE</th>
                  <th scope="col" className={`${thClass} font-semibold text-terminal-text`}>PE LTP</th>
                  <th scope="col" className={thClass}>PE Bid/Ask</th>
                  <th scope="col" className={thClass}>PE Liquidity</th>
                  <th scope="col" className={thClass}>PE Γ</th>
                  <th scope="col" className={thClass}>PE Vega</th>
                  <th scope="col" className={thClass}>PE θ</th>
                  <th scope="col" className={thClass}>PE Δ / P(ITM)%</th>
                  <th scope="col" className={thClass}>PE IV%</th>
                  <th scope="col" className={thClass}>PE OI (ΔOI)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-terminal-border">
                {visibleStrikes.length === 0 ? (
                  <tr>
                    <td colSpan={19} className="px-3 py-8">
                      <EmptyState
                        title="No option chain strikes loaded"
                        description="The chain payload contained no strikes for this underlying/expiry."
                        action={
                          <Button variant="outline" onClick={() => void loadChain()}>
                            Retry
                          </Button>
                        }
                      />
                    </td>
                  </tr>
                ) : (
                  visibleStrikes.map((row, rowIdx) => {
                    const strikeNum = Number(row.strike_price);
                    const isCeItm = spotValue > 0 && strikeNum < spotValue;
                    const isPeItm = spotValue > 0 && strikeNum > spotValue;
                    const ceBg = row.is_atm ? "bg-sky-100/70" : isCeItm ? "bg-sky-50/55" : "";
                    const peBg = row.is_atm ? "bg-sky-100/70" : isPeItm ? "bg-amber-50/55" : "";
                    const ceLiq = row.CE ? liquidityLabel(row.CE.liquidity_score) : null;
                    const peLiq = row.PE ? liquidityLabel(row.PE.liquidity_score) : null;
                    return (
                      <React.Fragment key={row.strike_price}>
                        {rowIdx === spotDividerIdx && (
                          <tr aria-label={`Spot price ${chain.spot_price} divider`}>
                            <td colSpan={19} className="px-3 py-1 bg-rose-50 border-y-2 border-rose-400 text-left">
                              <span className="text-[11px] font-bold text-rose-800">
                                — SPOT {formatNumber(chain.spot_price, 2)} — strikes above are higher than spot —
                              </span>
                            </td>
                          </tr>
                        )}
                        <tr
                          className={row.is_atm ? "bg-sky-50/80" : "hover:bg-terminal-surface/50 transition-colors"}
                          onClick={() => selectLeg(strikeNum <= spotValue ? "CE" : "PE", row)}
                        >
                          <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                            <OiCell leg={row.CE} maxOi={maxOi} align="right" />
                          </td>
                          <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>{row.CE?.iv ?? "—"}</td>
                          <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                            {row.CE?.delta ?? "—"}
                            {row.CE?.prob_itm && (
                              <span className="ml-1 text-[10px] text-terminal-muted">
                                ({Math.round(Number(row.CE.prob_itm) * 100)}%)
                              </span>
                            )}
                          </td>
                          {renderGreeks(row.CE, ceBg)}
                          <td className={`px-2 py-1.5 text-terminal-muted ${ceBg}`}>
                            {row.CE ? `${row.CE.bid_price ?? "—"}/${row.CE.ask_price ?? "—"}` : "—"}
                          </td>
                          <td className={`px-2 py-1.5 ${ceBg}`}>
                            {ceLiq ? <StatusPill tone={ceLiq.tone}>{ceLiq.text}</StatusPill> : "—"}
                          </td>
                          {renderLtpCell("CE", row, ceBg)}
                          <th scope="row" className={`${strikeTdClass} ${row.is_atm ? "bg-sky-100 text-sky-950" : "text-terminal-text"}`}>
                            {formatNumber(row.strike_price, 0)}
                            {row.is_atm && (
                              <span className="ml-1.5 inline-flex items-center px-1 py-0.5 leading-none rounded bg-sky-700 text-white text-[9px] font-semibold">
                                ATM
                              </span>
                            )}
                            {chain.max_pain_strike === row.strike_price && (
                              <span className="ml-1.5">
                                <StatusPill tone="info">Max pain</StatusPill>
                              </span>
                            )}
                          </th>
                          {renderLtpCell("PE", row, peBg)}
                          <td className={`px-2 py-1.5 text-terminal-muted ${peBg}`}>
                            {row.PE ? `${row.PE.bid_price ?? "—"}/${row.PE.ask_price ?? "—"}` : "—"}
                          </td>
                          <td className={`px-2 py-1.5 ${peBg}`}>
                            {peLiq ? <StatusPill tone={peLiq.tone}>{peLiq.text}</StatusPill> : "—"}
                          </td>
                          {renderGreeks(row.PE, peBg)}
                          <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                            {row.PE?.delta ?? "—"}
                            {row.PE?.prob_itm && (
                              <span className="ml-1 text-[10px] text-terminal-muted">
                                ({Math.round(Number(row.PE.prob_itm) * 100)}%)
                              </span>
                            )}
                          </td>
                          <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>{row.PE?.iv ?? "—"}</td>
                          <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                            <OiCell leg={row.PE} maxOi={maxOi} align="left" />
                          </td>
                        </tr>
                      </React.Fragment>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        )}

        <ConfirmAction
          open={stageConfirmOpen && selected !== null && ticket !== null}
          title="Stage this trade for approval?"
          tone="live"
          confirmLabel="Stage for Approval (can go LIVE)"
          busy={staging}
          requireCheckboxLabel="I understand staging creates an approval proposal that, once approved, can execute as a LIVE real-money order."
          onCancel={() => setStageConfirmOpen(false)}
          onConfirm={() => void stageForApproval()}
          body={
            selected && ticket ? (
              <div className="space-y-2">
                <p>
                  <strong>
                    {ticketSide} {ticket.lots} lot(s)
                    {ticket.qty !== null ? ` (${formatNumber(ticket.qty, 0)} units)` : ""} of{" "}
                    {selected.leg.trading_symbol}
                  </strong>{" "}
                  ({underlying} {selected.strike} {selected.optionType}, expiry {chain?.expiry_date}) at
                  LTP {formatInr(selected.leg.ltp)}.
                </p>
                <ul className="list-disc pl-4 space-y-1">
                  <li>
                    Max loss:{" "}
                    {ticket.maxLoss !== null
                      ? formatInr(ticket.maxLoss)
                      : "uncapped for a short single leg — risk engine margin checks apply"}
                  </li>
                  <li>
                    Breakeven:{" "}
                    {ticket.breakeven !== null ? formatNumber(ticket.breakeven, 2) : "unavailable"}
                  </li>
                  <li>
                    {ticketSide === "BUY" ? "Premium debit" : "Premium credit"}:{" "}
                    {ticket.debit !== null ? formatInr(ticket.debit) : "unavailable — set lot size"}
                  </li>
                  <li>Spot now: {formatNumber(chain?.spot_price, 2)} · chain snapshot is shown with its age above.</li>
                </ul>
                <p>
                  Staging does not place an order. A separate approval step is still required, and
                  the risk engine sizes the final proposal quantity — it may differ from the lots
                  selected here.
                </p>
              </div>
            ) : null
          }
        />
      </div>
    </AppShell>
  );
}
