"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { LogIn, X } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { GammaBlastRadarPanel } from "@/components/common/GammaBlastBadge";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, PayoffRiskStrip, SectionHeader, SkeletonRows, StaleChip, StatCard, StatusPill,
  TickValue,
} from "@/components/common/ui";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { humaniseCode } from "@/lib/veto-copy";
import type { DataProvenance } from "@/types/trading";
import type { GammaBlastSignal, GexV2ProfileResponse, VrpSviDashboardResponse } from "@/types/v2";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { reconcileByKey } from "@/lib/reconcile";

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
        className="absolute inset-y-0 rounded bg-info/25"
        style={align === "right" ? { right: 0, width: `${pct}%` } : { left: 0, width: `${pct}%` }}
      />
      <span className="relative block px-1">
        {formatNumber(leg.open_interest, 0)}
        {leg.oi_change != null && leg.oi_change !== 0 && (
          <span className={leg.oi_change > 0 ? "text-profit" : "text-loss"}>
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

/**
 * Preserve strike-row object identity across snapshots so memoized rows
 * re-render only when their own data changed (D2). Falls back to the raw
 * payload when the underlying/expiry changed.
 */
function mergeChain(prev: OptionChainData | null, next: OptionChainData): OptionChainData {
  if (
    !prev ||
    prev.underlying_name !== next.underlying_name ||
    prev.expiry_date !== next.expiry_date
  ) {
    return next;
  }
  return {
    ...next,
    strikes: reconcileByKey(prev.strikes, next.strikes, (r) => r.strike_price),
  };
}

function LtpCell({
  optionType,
  row,
  bg,
  itm,
  selectedToken,
  selectedOptionType,
  onSelect,
}: {
  optionType: "CE" | "PE";
  row: OptionStrikeRow;
  bg: string;
  itm: boolean;
  selectedToken: string | null;
  selectedOptionType: "CE" | "PE" | null;
  onSelect: (optionType: "CE" | "PE", row: OptionStrikeRow) => void;
}) {
  const leg = optionType === "CE" ? row.CE : row.PE;
  if (!leg) return <Td className={`text-terminal-muted ${bg}`}>—</Td>;
  const isSelected = selectedToken === leg.token && selectedOptionType === optionType;
  return (
    <Td className={`${bg}`}>
      <Button variant="tab" size="sm" pressed={isSelected} className="w-full font-mono" onClick={(e) => { e.stopPropagation(); onSelect(optionType, row); }}>
        <TickValue value={Number(leg.ltp)} className="block tabular-nums">{formatNumber(leg.ltp, 2)}</TickValue>
        <span className="flex flex-wrap justify-end gap-1 pt-0.5">
          {itm && <StatusPill tone="info">ITM</StatusPill>}
          {leg.warnings.map((w) => (
            <StatusPill key={w} tone="warn">
              {humaniseCode(w)}
            </StatusPill>
          ))}
        </span>
        {/* Name-from-content: visible LTP/pills lead the accessible name
            (WCAG 2.5.3), sr-only suffix states the action + instrument. */}
        <span className="sr-only">
          — select {leg.trading_symbol} {optionType} {row.strike_price} for order ticket
        </span>
      </Button>
    </Td>
  );
}

function GreeksCells({ leg, bg }: { leg: OptionLegCell | null; bg: string }) {
  return (
    <>
      <Td className={`text-terminal-secondary ${bg}`}>{leg?.gamma ?? "—"}</Td>
      <Td className={`text-terminal-secondary ${bg}`}>{leg?.vega ?? "—"}</Td>
      <Td className={`text-terminal-secondary ${bg}`}>{leg?.theta ?? "—"}</Td>
    </>
  );
}

const STRIKE_TD_CLASS =
  "sticky left-0 z-10 text-center font-bold border-x border-terminal-border bg-terminal-panel";

/**
 * One strike row, memoized (D2): with mergeChain preserving unchanged
 * row identity and all other props primitive/stable, a WS tick
 * re-renders only the strikes whose payload actually changed.
 */
const ChainStrikeRow = React.memo(function ChainStrikeRow({
  row,
  maxOi,
  isCeItm,
  isPeItm,
  rowSelectSide,
  isMaxPain,
  showSpotDivider,
  spotPrice,
  selectedToken,
  selectedOptionType,
  onSelect,
}: {
  row: OptionStrikeRow;
  maxOi: number;
  /** Spot-derived flags are precomputed by the parent so a spot tick
   *  re-renders only rows whose flags actually flip (D2). */
  isCeItm: boolean;
  isPeItm: boolean;
  rowSelectSide: "CE" | "PE";
  isMaxPain: boolean;
  showSpotDivider: boolean;
  spotPrice: string;
  selectedToken: string | null;
  selectedOptionType: "CE" | "PE" | null;
  onSelect: (optionType: "CE" | "PE", row: OptionStrikeRow) => void;
}) {
  const ceBg = row.is_atm ? "bg-info/70" : isCeItm ? "bg-info/55" : "";
  const peBg = row.is_atm ? "bg-info/70" : isPeItm ? "bg-warn/55" : "";
  const ceLiq = row.CE ? liquidityLabel(row.CE.liquidity_score) : null;
  const peLiq = row.PE ? liquidityLabel(row.PE.liquidity_score) : null;
  return (
    <React.Fragment>
      {showSpotDivider && (
        <Tr aria-label={`Spot price ${spotPrice} divider`}>
          <Td colSpan={19} className="bg-loss-bg border-y-2 border-loss-solid text-left">
            <span className="text-data font-bold text-loss">
              — SPOT {formatNumber(spotPrice, 2)} — strikes above are higher than spot —
            </span>
          </Td>
        </Tr>
      )}
      <Tr
        className={row.is_atm ? "bg-info/80" : "hover:bg-terminal-surface/50 transition-colors"}
        onClick={() => onSelect(rowSelectSide, row)}
      >
        <Td className={`text-terminal-secondary ${ceBg}`}>
          <OiCell leg={row.CE} maxOi={maxOi} align="right" />
        </Td>
        <Td className={`text-terminal-secondary ${ceBg}`}>{row.CE?.iv ?? "—"}</Td>
        <Td className={`text-terminal-secondary ${ceBg}`}>
          {row.CE?.delta ?? "—"}
          {row.CE?.prob_itm && (
            <span className="ml-1 text-meta text-terminal-muted">
              ({Math.round(Number(row.CE.prob_itm) * 100)}%)
            </span>
          )}
        </Td>
        <GreeksCells leg={row.CE} bg={ceBg} />
        <Td className={`text-terminal-muted ${ceBg}`}>
          {row.CE ? `${row.CE.bid_price ?? "—"}/${row.CE.ask_price ?? "—"}` : "—"}
        </Td>
        <Td className={`${ceBg}`}>
          {ceLiq ? <StatusPill tone={ceLiq.tone}>{ceLiq.text}</StatusPill> : "—"}
        </Td>
        <LtpCell
          optionType="CE"
          row={row}
          bg={ceBg}
          itm={isCeItm}
          selectedToken={selectedToken}
          selectedOptionType={selectedOptionType}
          onSelect={onSelect}
        />
        <Th scope="row" className={`${STRIKE_TD_CLASS} ${row.is_atm ? "bg-info/70 text-terminal-text" : "text-terminal-text"}`}>
          {formatNumber(row.strike_price, 0)}
          {row.is_atm && (
            <span className="ml-1.5 inline-flex items-center px-1 py-0.5 leading-none rounded bg-info-solid text-white text-meta font-semibold">
              ATM
            </span>
          )}
          {isMaxPain && (
            <span className="ml-1.5">
              <StatusPill tone="info">Max pain</StatusPill>
            </span>
          )}
        </Th>
        <LtpCell
          optionType="PE"
          row={row}
          bg={peBg}
          itm={isPeItm}
          selectedToken={selectedToken}
          selectedOptionType={selectedOptionType}
          onSelect={onSelect}
        />
        <Td className={`text-terminal-muted ${peBg}`}>
          {row.PE ? `${row.PE.bid_price ?? "—"}/${row.PE.ask_price ?? "—"}` : "—"}
        </Td>
        <Td className={`${peBg}`}>
          {peLiq ? <StatusPill tone={peLiq.tone}>{peLiq.text}</StatusPill> : "—"}
        </Td>
        <GreeksCells leg={row.PE} bg={peBg} />
        <Td className={`text-terminal-secondary ${peBg}`}>
          {row.PE?.delta ?? "—"}
          {row.PE?.prob_itm && (
            <span className="ml-1 text-meta text-terminal-muted">
              ({Math.round(Number(row.PE.prob_itm) * 100)}%)
            </span>
          )}
        </Td>
        <Td className={`text-terminal-secondary ${peBg}`}>{row.PE?.iv ?? "—"}</Td>
        <Td className={`text-terminal-secondary ${peBg}`}>
          <OiCell leg={row.PE} maxOi={maxOi} align="left" />
        </Td>
      </Tr>
    </React.Fragment>
  );
});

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
      setChain((prev) => mergeChain(prev, p as unknown as OptionChainData));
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

  const chainSeqRef = useRef(0);
  const analyticsSeqRef = useRef(0);

  const loadChain = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      setLoading(false);
      return;
    }
    setAuthenticated(true);
    const seq = ++chainSeqRef.current;
    const requestedUnderlying = underlyingRef.current;
    const qs = new URLSearchParams({ underlying: requestedUnderlying });
    if (expiryRef.current) qs.set("expiry_date", expiryRef.current);
    try {
      const res = await apiRequest<OptionChainData>(`/market/options/chain?${qs.toString()}`);
      // A slow response for the previous underlying must never land
      // under the new header (S7).
      if (chainSeqRef.current !== seq || underlyingRef.current !== requestedUnderlying) return;
      if (res.underlying_name && res.underlying_name !== requestedUnderlying) return;
      setChain((prev) => mergeChain(prev, res));
      setNotice(null);
      if (!expiryRef.current && res.expiry_date) setExpiry(res.expiry_date);
    } catch (e) {
      if (chainSeqRef.current !== seq) return;
      if (!(e instanceof ApiError && e.code === "ABORTED")) {
        setNotice(e instanceof Error ? e.message : "Failed to load option chain");
      }
    } finally {
      if (chainSeqRef.current === seq) setLoading(false);
    }
  }, []);

  const loadAnalytics = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    const seq = ++analyticsSeqRef.current;
    const q = new URLSearchParams({ symbol: underlyingRef.current });
    if (expiryRef.current) q.set("expiry_date", expiryRef.current);
    try {
      const res = await apiRequest<VrpSviDashboardResponse>(`/analytics/vrp-dashboard?${q.toString()}`);
      if (analyticsSeqRef.current !== seq) return;
      setVrpDash(res);
      setVrpError(null);
    } catch (e) {
      if (analyticsSeqRef.current !== seq) return;
      setVrpError(e instanceof Error ? e.message : "VRP dashboard unavailable");
    }
    try {
      const res = await apiRequest<GexV2ProfileResponse>(`/analytics/gex-v2?${q.toString()}`);
      if (analyticsSeqRef.current !== seq) return;
      setGexV2(res);
      setGexError(null);
    } catch (e) {
      if (analyticsSeqRef.current !== seq) return;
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

  // Re-resolve the selected leg from the latest chain snapshot so the
  // ticket prices from live values, not the click-time freeze (M7).
  const liveLeg = useMemo(() => {
    if (!selected || !chain) return null;
    const row = chain.strikes.find(
      (r) => Number(r.strike_price) === Number(selected.strike)
    );
    const leg = row ? (selected.optionType === "CE" ? row.CE : row.PE) : null;
    return leg && leg.token === selected.leg.token ? leg : null;
  }, [selected, chain]);
  const ticketLeg = liveLeg ?? selected?.leg ?? null;
  const legStale = selected !== null && chain !== null && liveLeg === null;

  const lotsValue = Number(ticketLots);
  const lotsError =
    ticketLots.trim() === "" || !Number.isInteger(lotsValue) || lotsValue < 1 || lotsValue > 50
      ? "Lots must be a whole number between 1 and 50."
      : null;

  // ---- Order ticket payoff (single leg, expiry payoff) ----
  const ticket = useMemo(() => {
    if (!selected || !chain || !ticketLeg) return null;
    const premium = Number(ticketLeg.ltp);
    const strike = Number(selected.strike);
    const lots = lotsError === null ? lotsValue : 1;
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
  }, [selected, chain, ticketLeg, ticketSide, lotsValue, lotsError, lotSize, spotValue]);

  async function stageForApproval() {
    if (!selected || !ticket || !ticketLeg || legStale || lotsError !== null) return;
    setStaging(true);
    setStageError(null);
    try {
      const res = await apiRequest<{ id: string; trading_symbol: string }>("/approvals/proposals", {
        method: "POST",
        // CreateProposalRequest forbids extra fields: quantity travels in
        // the leg payload; the risk engine sizes the final proposal.
        body: JSON.stringify({
          trading_symbol: ticketLeg.trading_symbol,
          // Short legs stage under the short-side spread codes, never the
          // long-momentum codes (M7). The leg payload carries the true
          // single-leg SELL; naked-short gates apply at approval.
          strategy_code:
            ticketSide === "SELL"
              ? selected.optionType === "CE"
                ? "BEAR_CALL_SPREAD"
                : "BULL_PUT_SPREAD"
              : selected.optionType === "CE"
                ? "LONG_CALL_MOMENTUM"
                : "LONG_PUT_MOMENTUM",
          side: ticketSide,
          order_type: "LIMIT",
          ttl_seconds: 120,
          legs: [
            {
              trading_symbol: ticketLeg.trading_symbol,
              side: ticketSide,
              option_type: selected.optionType,
              strike_price: selected.strike,
              premium: ticketLeg.ltp,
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

  const returnFocusRef = useRef<HTMLElement | null>(null);
  const ticketHeadingRef = useRef<HTMLHeadingElement | null>(null);
  const stagedLinkRef = useRef<HTMLAnchorElement | null>(null);
  const selectedKey = selected ? `${selected.leg.token}:${selected.optionType}` : null;
  // Move focus to the ticket when a leg is selected: the ticket renders
  // above the chain table, so without this a keyboard user who activated
  // an LTP deep in the table would have to Shift+Tab back through every
  // row to reach it (D4 walkthrough).
  useEffect(() => {
    if (selectedKey) ticketHeadingRef.current?.focus();
  }, [selectedKey]);
  // After staging, focus the next action instead of dropping to <body>
  // when the confirm dialog unmounts.
  useEffect(() => {
    if (staged) stagedLinkRef.current?.focus();
  }, [staged]);
  const selectLeg = useCallback((optionType: "CE" | "PE", row: OptionStrikeRow) => {
    const leg = optionType === "CE" ? row.CE : row.PE;
    if (!leg) return;
    // Remember the activating control so closing the ticket can return
    // focus to it instead of dropping keyboard users at the top (D4).
    if (typeof document !== "undefined" && document.activeElement instanceof HTMLElement) {
      returnFocusRef.current = document.activeElement;
    }
    setSelected({ optionType, strike: row.strike_price, leg });
    setStaged(null);
    setStageError(null);
  }, []);

  const chainStale = notice !== null && chain !== null;
  const displayLeg = ticketLeg ?? selected?.leg ?? null;

  const thClass = "sticky top-0 bg-terminal-panel z-20";
  const strikeThClass = `${thClass} left-0 z-30 text-center border-x border-terminal-border text-terminal-text font-bold`;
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
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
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
          <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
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
                <span className="text-data text-terminal-muted">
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
                    {vrpError && <p className="text-warn">Refresh failed ({vrpError}) — showing last VRP data.</p>}
                    <div className="flex flex-wrap justify-end">
                      <StatusPill tone={vrpDash.short_vol_gating.short_vol_allowed ? "profit" : "warn"}>
                        Short-vol gate: {vrpDash.short_vol_gating.regime_band} ({vrpDash.short_vol_gating.size_multiplier}x)
                      </StatusPill>
                    </div>
                    <div className="grid grid-cols-4 gap-2 font-mono text-data tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">ATM IV</div>
                        <div className="font-semibold text-terminal-text">{vrpDash.atm_iv_pct ?? "—"}%</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">20D HV</div>
                        <div className="font-semibold text-terminal-text">{vrpDash.hv_20_pct ?? "—"}%</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">VRP PTS</div>
                        <div className={`font-semibold ${(vrpDash.atm_vrp_pct ?? 0) >= 0 ? "text-profit" : "text-loss"}`}>
                          {vrpDash.atm_vrp_pct !== null
                            ? `${vrpDash.atm_vrp_pct >= 0 ? "+" : ""}${vrpDash.atm_vrp_pct}`
                            : "—"}
                        </div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">IVP / IVR</div>
                        <div className="font-semibold text-terminal-text">
                          {vrpDash.iv_percentile ?? "—"} / {vrpDash.iv_rank ?? "—"}
                        </div>
                      </div>
                    </div>
                    {vrpDash.primary_strike_buckets.length > 0 && (
                      <div className="grid grid-cols-2 sm:grid-cols-5 gap-1.5 font-mono text-data">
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
                      <div className="text-data font-mono text-warn bg-warn-bg border border-warn-border rounded px-2.5 py-1.5">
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
                    {gexError && <p className="text-warn">Refresh failed ({gexError}) — showing last GEX data.</p>}
                    <div className="flex flex-wrap justify-end">
                      <StatusPill tone={gexV2.may_gate_trades ? "profit" : "neutral"}>
                        {gexV2.may_gate_trades ? "Validated gate active" : "Telemetry only (pending 20+ outcomes)"}
                      </StatusPill>
                    </div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-data tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">NET GEX</div>
                        <div className="font-semibold text-terminal-text">{gexV2.total_net_gex_cr} Cr</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">GAMMA FLIP</div>
                        <div className="font-semibold text-terminal-text">{gexV2.gamma_flip_level ?? "—"}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">DEALER REGIME</div>
                        <div className="font-semibold text-terminal-text break-words">{gexV2.dealer_regime}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-meta text-terminal-muted">INTRADAY BIAS</div>
                        <div className="font-semibold text-terminal-text">{gexV2.intraday_bias_signal}</div>
                      </div>
                    </div>
                    <div className="text-data font-mono text-terminal-secondary bg-terminal-bg border border-terminal-border rounded px-2.5 py-1.5 flex flex-wrap justify-between gap-2">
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
          <section aria-label="Order ticket" className="terminal-card border-info-border p-4 space-y-3">
            <div className="flex flex-wrap items-start justify-between gap-2">
              <div>
                <h2
                  ref={ticketHeadingRef}
                  tabIndex={-1}
                  className="text-sm font-semibold text-terminal-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-info-solid"
                >
                  Order ticket — {displayLeg?.trading_symbol}
                </h2>
                <p className="text-data text-terminal-muted">
                  {underlying} {selected.strike} {selected.optionType} · expiry {chain.expiry_date} ·
                  LTP {formatInr(displayLeg?.ltp)} · Bid/Ask {formatInr(displayLeg?.bid_price, 2, { fallback: "—" })}/
                  {formatInr(displayLeg?.ask_price, 2, { fallback: "—" })} · IV {displayLeg?.iv ?? "—"}% · Δ{" "}
                  {displayLeg?.delta} · Γ {displayLeg?.gamma} · Vega {displayLeg?.vega} · θ {displayLeg?.theta}
                </p>
                <p className="text-data text-terminal-muted">
                  Ticket prices track the live chain · snapshot {formatIstTime(snapshotMs)}
                  {legStale && (
                    <span className="font-semibold text-warn">
                      {" "}
                      — this leg is no longer in the chain; values shown are from selection time and
                      staging is disabled. Re-select the leg.
                    </span>
                  )}
                </p>
              </div>
              <Button
                variant="ghost"
                aria-label="Close order ticket"
                onClick={() => {
                  setSelected(null);
                  returnFocusRef.current?.focus();
                }}
              >
                <X className="w-4 h-4" aria-hidden="true" />
                Close
              </Button>
            </div>

            <div className="flex flex-wrap items-end gap-3 text-xs">
              <div>
                <span className="block text-data font-medium text-terminal-muted mb-1">Side</span>
                <div role="radiogroup" aria-label="Order side" className="flex gap-1">
                  {(["BUY", "SELL"] as const).map((s) => (
                    <Button
                      key={s}
                      variant={ticketSide === s ? (s === "BUY" ? "primary" : "danger") : "tab"}
                      role="radio"
                      aria-checked={ticketSide === s}
                      onClick={() => setTicketSide(s)}
                    >
                      {s}
                    </Button>
                  ))}
                </div>
              </div>
              <label className="space-y-1">
                <span className="block text-data font-medium text-terminal-muted">Lots</span>
                <input
                  type="number"
                  min={1}
                  max={50}
                  value={ticketLots}
                  aria-invalid={lotsError ? true : undefined}
                  aria-describedby={lotsError ? "ticket-lots-error" : undefined}
                  onChange={(e) => setTicketLots(e.target.value)}
                  className="terminal-input w-20 min-h-[40px]"
                />
                {lotsError && (
                  <span id="ticket-lots-error" role="alert" className="block text-data font-semibold text-loss">
                    {lotsError}
                  </span>
                )}
              </label>
              <label className="space-y-1">
                <span className="block text-data font-medium text-terminal-muted">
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
                <span className="block text-data text-terminal-muted">{lotSizeSource}</span>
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
            <p className="text-data text-terminal-muted">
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
                  ref={stagedLinkRef}
                  href={`/approvals?proposal_id=${encodeURIComponent(staged.id)}`}
                  className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid hover:bg-info-solid-hover px-3 py-2 font-semibold text-white"
                >
                  Review proposal in Approvals
                </Link>
              </div>
            ) : (
              <div className="flex flex-wrap gap-2">
                <Link
                  href={`/paper-trading?symbol=${encodeURIComponent(displayLeg?.trading_symbol ?? "")}&side=${ticketSide}&lots=${ticket.lots}&option_type=${selected.optionType}&strike=${encodeURIComponent(selected.strike)}`}
                  aria-disabled={lotsError !== null || legStale}
                  className={`inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface px-4 py-2 text-xs font-semibold text-terminal-text ${
                    lotsError !== null || legStale ? "pointer-events-none opacity-50" : ""
                  }`}
                >
                  Open in Paper Trading (no real money)
                </Link>
                <Button
                  variant="live"
                  busy={staging}
                  disabled={lotsError !== null || legStale}
                  onClick={() => setStageConfirmOpen(true)}
                >
                  Stage for Approval (can go LIVE)
                </Button>
              </div>
            )}
          </section>
        )}

        <div className="flex flex-wrap items-center gap-4 text-data text-terminal-muted">
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-info-bg border border-info-border" aria-hidden="true" />
            CE in-the-money shading (also labelled ITM)
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-warn-bg border border-warn-border" aria-hidden="true" />
            PE in-the-money shading (also labelled ITM)
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-info-border border border-info-border" aria-hidden="true" />
            ATM strike
          </span>
          <span>OI bars are scaled to the largest OI in view. LTP colours are neutral — click an LTP to open its ticket.</span>
        </div>

        {chain && (
          <div className="terminal-card overflow-auto max-h-[68vh]">
            <p className="px-3 pt-2 text-data text-terminal-muted">
              Scroll horizontally for all Greeks → · Strike column and header stay visible while scrolling.
            </p>
            <Table caption={<>{underlying} option chain for expiry {chain.expiry_date}: call and put open interest with change, implied volatility, delta, gamma, vega, theta, bid/ask, liquidity and last traded price by strike. Spot is {chain.spot_price}.</>} className="min-w-[1500px] text-data text-right">
              <TableHead>
                <Tr>
                  <Th scope="col" className={thClass}>CE OI (ΔOI)</Th>
                  <Th scope="col" className={thClass}>CE IV%</Th>
                  <Th scope="col" className={thClass}>CE Δ / P(ITM)%</Th>
                  <Th scope="col" className={thClass}>CE Γ</Th>
                  <Th scope="col" className={thClass}>CE Vega</Th>
                  <Th scope="col" className={thClass}>CE θ</Th>
                  <Th scope="col" className={thClass}>CE Bid/Ask</Th>
                  <Th scope="col" className={thClass}>CE Liquidity</Th>
                  <Th scope="col" className={`${thClass} font-semibold text-terminal-text`}>CE LTP</Th>
                  <Th scope="col" className={strikeThClass}>STRIKE</Th>
                  <Th scope="col" className={`${thClass} font-semibold text-terminal-text`}>PE LTP</Th>
                  <Th scope="col" className={thClass}>PE Bid/Ask</Th>
                  <Th scope="col" className={thClass}>PE Liquidity</Th>
                  <Th scope="col" className={thClass}>PE Γ</Th>
                  <Th scope="col" className={thClass}>PE Vega</Th>
                  <Th scope="col" className={thClass}>PE θ</Th>
                  <Th scope="col" className={thClass}>PE Δ / P(ITM)%</Th>
                  <Th scope="col" className={thClass}>PE IV%</Th>
                  <Th scope="col" className={thClass}>PE OI (ΔOI)</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {visibleStrikes.length === 0 ? (
                  <Tr>
                    <Td colSpan={19} className="">
                      <EmptyState
                        title="No option chain strikes loaded"
                        description="The chain payload contained no strikes for this underlying/expiry."
                        action={
                          <Button variant="outline" onClick={() => void loadChain()}>
                            Retry
                          </Button>
                        }
                      />
                    </Td>
                  </Tr>
                ) : (
                  visibleStrikes.map((row, rowIdx) => (
                    <ChainStrikeRow
                      key={row.strike_price}
                      row={row}
                      maxOi={maxOi}
                      isCeItm={spotValue > 0 && Number(row.strike_price) < spotValue}
                      isPeItm={spotValue > 0 && Number(row.strike_price) > spotValue}
                      rowSelectSide={Number(row.strike_price) <= spotValue ? "CE" : "PE"}
                      isMaxPain={chain.max_pain_strike === row.strike_price}
                      showSpotDivider={rowIdx === spotDividerIdx}
                      spotPrice={chain.spot_price}
                      selectedToken={selected?.leg.token ?? null}
                      selectedOptionType={selected?.optionType ?? null}
                      onSelect={selectLeg}
                    />
                  ))
                )}
              </tbody>
            </Table>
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
                    {displayLeg?.trading_symbol}
                  </strong>{" "}
                  ({underlying} {selected.strike} {selected.optionType}, expiry {chain?.expiry_date}) at
                  LTP {formatInr(displayLeg?.ltp)} (chain snapshot {formatIstTime(snapshotMs)}).
                </p>
                {ticketSide === "SELL" && (
                  <p className="font-semibold text-warn">
                    Single short leg: staged under the{" "}
                    {selected.optionType === "CE" ? "BEAR_CALL_SPREAD" : "BULL_PUT_SPREAD"} code with
                    one SELL leg. Naked-short risk gates and SPAN margin apply at approval/execution.
                  </p>
                )}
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
