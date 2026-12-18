"use client";

import React, { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { AppShell } from "@/components/common/AppShell";
import { GammaBlastRadarPanel } from "@/components/common/GammaBlastBadge";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { useTerminal } from "@/components/common/TerminalProvider";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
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

function buildupShortLabel(tag?: string | null): { code: string; tone: string } | null {
  switch (tag) {
    case "LONG_BUILDUP":
      return { code: "LB", tone: "border-emerald-200 bg-emerald-50 text-emerald-800" };
    case "SHORT_BUILDUP":
      return { code: "SB", tone: "border-rose-200 bg-rose-50 text-rose-800" };
    case "SHORT_COVERING":
      return { code: "SC", tone: "border-sky-200 bg-sky-50 text-sky-800" };
    case "LONG_UNWINDING":
      return { code: "LU", tone: "border-amber-200 bg-amber-50 text-amber-800" };
    default:
      return null;
  }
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

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to load live/simulated option chain and Greeks.");
      return;
    }
    let cancelled = false;
    let inFlight = false;
    const controller = new AbortController();
    const loadChain = () => {
      if (inFlight || cancelled) return;
      inFlight = true;
      const qs = new URLSearchParams({ underlying });
      if (expiry) qs.set("expiry_date", expiry);
      apiRequest<OptionChainData>(`/market/options/chain?${qs.toString()}`, {
        signal: controller.signal,
      })
        .then((res) => {
          if (cancelled) return;
          setChain(res);
          setNotice(null);
          if (!expiry && res.expiry_date) setExpiry(res.expiry_date);
        })
        .catch((e) => {
          if (!cancelled && !(e instanceof ApiError && e.code === "ABORTED")) {
            setNotice(e instanceof Error ? e.message : "Failed to load option chain");
          }
        })
        .finally(() => {
          inFlight = false;
        });
    };
    loadChain();
    const qVrp = new URLSearchParams({ symbol: underlying });
    if (expiry) qVrp.set("expiry_date", expiry);
    void apiRequest<VrpSviDashboardResponse>(`/analytics/vrp-dashboard?${qVrp.toString()}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (!cancelled) setVrpDash(res);
      })
      .catch(() => null);
    void apiRequest<GexV2ProfileResponse>(`/analytics/gex-v2?${qVrp.toString()}`, {
      signal: controller.signal,
    })
      .then((res) => {
        if (!cancelled) setGexV2(res);
      })
      .catch(() => null);
    const timer = window.setInterval(loadChain, wsConnected ? 15000 : 5000);
    return () => {
      cancelled = true;
      controller.abort();
      window.clearInterval(timer);
    };
  }, [underlying, expiry, wsConnected]);

  const strikes = chain?.strikes ?? [];
  const atmIdx = strikes.findIndex((s) => s.is_atm);
  const visibleStrikes =
    nearAtmOnly && atmIdx >= 0
      ? strikes.slice(Math.max(0, atmIdx - 8), Math.min(strikes.length, atmIdx + 9))
      : strikes;
  const spotValue = Number(chain?.spot_price ?? 0);
  const snapshotIst = chain?.snapshot_ts_utc
    ? new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(new Date(chain.snapshot_ts_utc))
    : null;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Options Chain & Greeks"
          subtitle="BSM European Greeks, solved IV, PCR, expected move, and liquidity scoring"
          badge={
            <>
              <ProvenanceBadge label={chain?.provenance || activeProvenance} />
              <span
                className={`text-[10px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  wsConnected
                    ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                    : "border-slate-200 bg-slate-100 text-slate-700"
                }`}
              >
                {wsConnected ? "WS LIVE" : "REST"}
              </span>
              {snapshotIst && (
                <span className="text-[10px] font-mono text-terminal-muted">
                  Snapshot {snapshotIst} IST
                </span>
              )}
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
                className="terminal-input"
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
                className="terminal-input"
              >
                {(chain?.available_expiries || []).map((exp) => (
                  <option key={exp} value={exp}>
                    {exp}
                  </option>
                ))}
              </select>
              <button
                type="button"
                onClick={() => setNearAtmOnly((v) => !v)}
                aria-pressed={nearAtmOnly}
                className={`px-2.5 py-1.5 rounded-md border font-sans font-medium transition-colors ${
                  nearAtmOnly
                    ? "bg-sky-700 border-sky-700 text-white"
                    : "bg-terminal-panel border-terminal-border-strong text-terminal-secondary hover:bg-terminal-surface"
                }`}
              >
                {nearAtmOnly ? "Near ATM (±8)" : "All Strikes"}
              </button>
            </div>
          }
        />

        {notice && <NoticeBanner message={notice} tone="warning" />}
        {!notice && chain?.provenance === "STALE" && (
          <NoticeBanner
            tone="info"
            message="Option contract quotes carry exchange last-session/delayed timestamps (>5s). Displaying latest chain snapshot; live order safety checks enforce fresh market hours."
          />
        )}

        {chain && (
          <div className="space-y-2.5">
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 text-xs font-mono">
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">SPOT / SYN FWD</div>
                <div className="text-terminal-text font-semibold mt-0.5 tabular-nums">
                  {chain.spot_price} / {chain.synthetic_forward_price ?? chain.spot_price}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">PCR (OI / VOL)</div>
                <div className="text-sky-700 font-semibold mt-0.5 tabular-nums">
                  {chain.pcr_oi ?? "-"} / {chain.pcr_volume ?? "-"}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">ATM IV / 25Δ SKEW</div>
                <div className="text-terminal-text font-semibold mt-0.5 tabular-nums">
                  {chain.atm_iv ? `${chain.atm_iv}%` : "N/A"} /{" "}
                  {chain.iv_skew_25d ? `${chain.iv_skew_25d}%` : "-"}
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">1-SD EXP MOVE</div>
                <div className="text-amber-700 font-semibold mt-0.5 tabular-nums">
                  ±{chain.expected_move_points ?? "-"} ({chain.expected_move_pct ?? "-"}%)
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">MAX PAIN / OI WALLS</div>
                <div className="text-terminal-text font-semibold mt-0.5 tabular-nums">
                  {chain.max_pain_strike ?? "-"} ({chain.oi_support_strike ?? "-"}–
                  {chain.oi_resistance_strike ?? "-"})
                </div>
              </div>
              <div className="terminal-card p-3">
                <div className="text-[11px] text-terminal-muted">NET GEX / FLIP</div>
                <div className="text-violet-700 font-semibold mt-0.5 truncate tabular-nums">
                  {chain.total_net_gex ?? "0"} · {chain.gamma_flip_strike ?? "-"}
                </div>
              </div>
            </div>

            {chain.greeks_flow && (
              <div className="terminal-card px-3.5 py-2.5 flex flex-wrap items-center justify-between gap-2 text-xs font-mono tabular-nums">
                <div className="flex flex-wrap items-center gap-3">
                  <span className="text-terminal-muted">POSITIONING:</span>
                  <span className="px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800 font-semibold">
                    {chain.greeks_flow.dominant_positioning.replaceAll("_", " ")}
                  </span>
                  <span className="text-terminal-secondary">
                    CE ΔOI {chain.greeks_flow.net_call_oi_change.toLocaleString()} (ΔFlow{" "}
                    {chain.greeks_flow.call_delta_flow})
                  </span>
                  <span className="text-terminal-secondary">
                    PE ΔOI {chain.greeks_flow.net_put_oi_change.toLocaleString()} (ΔFlow{" "}
                    {chain.greeks_flow.put_delta_flow})
                  </span>
                </div>
                <Link
                  href="/paper-trading"
                  className="text-[11px] font-semibold text-sky-700 hover:underline"
                >
                  Stage ATM Trade →
                </Link>
              </div>
            )}

            <GammaBlastRadarPanel signal={chain.gamma_blast} />

            {(vrpDash || gexV2) && (
              <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-xs">
                {vrpDash && (
                  <div className="terminal-card p-3.5 space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-terminal-text">
                        VRP (IV − 20D HV) &amp; SVI Vol Surface
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded border font-mono text-[10px] font-semibold ${
                          vrpDash.short_vol_gating.short_vol_allowed
                            ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                            : "border-amber-200 bg-amber-50 text-amber-800"
                        }`}
                      >
                        SHORT-VOL GATE: {vrpDash.short_vol_gating.regime_band} (
                        {vrpDash.short_vol_gating.size_multiplier}x)
                      </span>
                    </div>
                    <div className="grid grid-cols-4 gap-2 font-mono text-[11px] tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">ATM IV</div>
                        <div className="font-semibold text-terminal-text">
                          {vrpDash.atm_iv_pct ?? "-"}%
                        </div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">20D HV</div>
                        <div className="font-semibold text-terminal-text">
                          {vrpDash.hv_20_pct ?? "-"}%
                        </div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">VRP PTS</div>
                        <div
                          className={`font-semibold ${
                            (vrpDash.atm_vrp_pct ?? 0) >= 0 ? "text-emerald-700" : "text-rose-700"
                          }`}
                        >
                          {vrpDash.atm_vrp_pct !== null
                            ? `${vrpDash.atm_vrp_pct >= 0 ? "+" : ""}${vrpDash.atm_vrp_pct}`
                            : "-"}
                        </div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">IVP / IVR</div>
                        <div className="font-semibold text-sky-700">
                          {vrpDash.iv_percentile ?? "-"} / {vrpDash.iv_rank ?? "-"}
                        </div>
                      </div>
                    </div>
                    {vrpDash.primary_strike_buckets.length > 0 && (
                      <div className="grid grid-cols-2 sm:grid-cols-5 gap-1.5 font-mono text-[10px]">
                        {vrpDash.primary_strike_buckets.map((b) => (
                          <div
                            key={b.bucket}
                            className="rounded border border-terminal-border bg-terminal-surface px-2 py-1"
                          >
                            <div className="text-terminal-muted truncate">{b.bucket}</div>
                            <div className="text-terminal-text font-semibold">
                              IV {b.mean_iv_pct ?? "-"}% · VRP{" "}
                              {b.vrp_pct !== null ? `${b.vrp_pct >= 0 ? "+" : ""}${b.vrp_pct}` : "-"}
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
                )}

                {gexV2 && (
                  <div className="terminal-card p-3.5 space-y-2.5">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="font-mono font-semibold text-terminal-text">
                        GEX v2 Dealer Positioning &amp; Outcome Validation
                      </span>
                      <span
                        className={`px-2 py-0.5 rounded border font-mono text-[10px] font-semibold ${
                          gexV2.may_gate_trades
                            ? "border-emerald-200 bg-emerald-50 text-emerald-800"
                            : "border-slate-300 bg-slate-100 text-slate-700"
                        }`}
                      >
                        {gexV2.may_gate_trades ? "VALIDATED_GATE_ACTIVE" : "TELEMETRY_ONLY (PENDING 20+ OUTCOMES)"}
                      </span>
                    </div>
                    <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-[11px] tabular-nums">
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">NET GEX</div>
                        <div className="font-semibold text-violet-700">{gexV2.total_net_gex_cr} Cr</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">GAMMA FLIP</div>
                        <div className="font-semibold text-terminal-text">{gexV2.gamma_flip_level ?? "-"}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">DEALER REGIME</div>
                        <div className="font-semibold text-sky-700 truncate">{gexV2.dealer_regime}</div>
                      </div>
                      <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                        <div className="text-[10px] text-terminal-muted">INTRADAY BIAS</div>
                        <div className="font-semibold text-amber-700">{gexV2.intraday_bias_signal}</div>
                      </div>
                    </div>
                    <div className="text-[11px] font-mono text-terminal-secondary bg-terminal-bg border border-terminal-border rounded px-2.5 py-1.5 flex flex-wrap justify-between gap-2">
                      <span>
                        0DTE Inputs: Center {gexV2.zero_dte_strike_inputs.iron_fly_center_strike ?? "-"} · Call Wall{" "}
                        {gexV2.zero_dte_strike_inputs.recommended_short_call_strike ?? "-"} · Put Wall{" "}
                        {gexV2.zero_dte_strike_inputs.recommended_short_put_strike ?? "-"}
                      </span>
                      {gexV2.outcome_validation && (
                        <span>
                          Samples {gexV2.outcome_validation.sample_count}/
                          {gexV2.outcome_validation.min_samples_required}
                        </span>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        <div className="flex flex-wrap items-center gap-4 text-[11px] text-terminal-muted">
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-sky-100 border border-sky-200" />
            CE ITM Shading
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-amber-100 border border-amber-200" />
            PE ITM Shading
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm bg-sky-200 border border-sky-300" />
            ATM Strike
          </span>
        </div>

        <div className="terminal-card overflow-x-auto max-h-[68vh]">
          <table className="w-full text-[11px] font-mono tabular-nums text-right">
            <thead className="terminal-table-head whitespace-nowrap shadow-panel">
              <tr>
                <th className="px-2 py-2.5">CE OI (ΔOI)</th>
                <th className="px-2 py-2.5">CE IV%</th>
                <th className="px-2 py-2.5">CE Δ / P%</th>
                <th className="px-2 py-2.5">CE θ</th>
                <th className="px-2 py-2.5">CE Bid/Ask</th>
                <th className="px-2 py-2.5 text-emerald-700 font-semibold">CE LTP</th>
                <th className="px-3 py-2.5 text-center bg-terminal-surface border-x border-terminal-border text-terminal-text font-bold">
                  STRIKE
                </th>
                <th className="px-2 py-2.5 text-rose-700 font-semibold">PE LTP</th>
                <th className="px-2 py-2.5">PE Bid/Ask</th>
                <th className="px-2 py-2.5">PE θ</th>
                <th className="px-2 py-2.5">PE Δ / P%</th>
                <th className="px-2 py-2.5">PE IV%</th>
                <th className="px-2 py-2.5">PE OI (ΔOI)</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-terminal-border">
              {visibleStrikes.length === 0 ? (
                <tr>
                  <td colSpan={13} className="px-3 py-8 text-center text-terminal-muted font-sans">
                    No option chain strikes loaded.
                  </td>
                </tr>
              ) : (
                visibleStrikes.map((row) => {
                  const strikeNum = Number(row.strike_price);
                  const isCeItm = spotValue > 0 && strikeNum < spotValue;
                  const isPeItm = spotValue > 0 && strikeNum > spotValue;
                  const ceBg = row.is_atm
                    ? "bg-sky-100/70"
                    : isCeItm
                      ? "bg-sky-50/55"
                      : "";
                  const peBg = row.is_atm
                    ? "bg-sky-100/70"
                    : isPeItm
                      ? "bg-amber-50/55"
                      : "";

                  return (
                    <tr
                      key={row.strike_price}
                      className={
                        row.is_atm
                          ? "bg-sky-50/80"
                          : "hover:bg-terminal-surface/50 transition-colors"
                      }
                    >
                      <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                        {buildupShortLabel(row.CE?.oi_buildup) && (
                          <span
                            title={row.CE?.oi_buildup || ""}
                            className={`mr-1.5 inline-block px-1 py-0.2 rounded border text-[9px] font-bold ${
                              buildupShortLabel(row.CE?.oi_buildup)!.tone
                            }`}
                          >
                            {buildupShortLabel(row.CE?.oi_buildup)!.code}
                          </span>
                        )}
                        {row.CE ? row.CE.open_interest.toLocaleString() : "-"}
                        {row.CE?.oi_change != null && row.CE.oi_change !== 0 && (
                          <span
                            className={`ml-1 text-[10px] ${
                              row.CE.oi_change > 0 ? "text-emerald-700" : "text-rose-700"
                            }`}
                          >
                            ({row.CE.oi_change > 0 ? "+" : ""}
                            {row.CE.oi_change.toLocaleString()})
                          </span>
                        )}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                        {row.CE?.iv ?? "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                        {row.CE?.delta ?? "-"}
                        {row.CE?.prob_itm && (
                          <span className="ml-1 text-[10px] text-terminal-muted">
                            ({Math.round(Number(row.CE.prob_itm) * 100)}%)
                          </span>
                        )}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${ceBg}`}>
                        {row.CE?.theta ?? "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-muted ${ceBg}`}>
                        {row.CE ? `${row.CE.bid_price ?? "-"}/${row.CE.ask_price ?? "-"}` : "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-emerald-700 font-semibold ${ceBg}`}>
                        {row.CE?.ltp ?? "-"}
                        {row.CE && row.CE.warnings.length > 0 && (
                          <span
                            className="ml-1 text-amber-700 font-bold"
                            title={row.CE.warnings.join(", ")}
                          >
                            !
                          </span>
                        )}
                      </td>
                      <td
                        className={`px-3 py-1.5 text-center font-bold border-x border-terminal-border ${
                          row.is_atm
                            ? "bg-sky-100 text-sky-950"
                            : "bg-terminal-surface text-terminal-text"
                        }`}
                      >
                        {row.strike_price}
                        {row.is_atm && (
                          <span className="ml-1.5 inline-flex items-center px-1 py-0.5 leading-none rounded bg-sky-700 text-white text-[9px] font-semibold">
                            ATM
                          </span>
                        )}
                      </td>
                      <td className={`px-2 py-1.5 text-rose-700 font-semibold ${peBg}`}>
                        {row.PE?.ltp ?? "-"}
                        {row.PE && row.PE.warnings.length > 0 && (
                          <span
                            className="ml-1 text-amber-700 font-bold"
                            title={row.PE.warnings.join(", ")}
                          >
                            !
                          </span>
                        )}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-muted ${peBg}`}>
                        {row.PE ? `${row.PE.bid_price ?? "-"}/${row.PE.ask_price ?? "-"}` : "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                        {row.PE?.theta ?? "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                        {row.PE?.delta ?? "-"}
                        {row.PE?.prob_itm && (
                          <span className="ml-1 text-[10px] text-terminal-muted">
                            ({Math.round(Number(row.PE.prob_itm) * 100)}%)
                          </span>
                        )}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                        {row.PE?.iv ?? "-"}
                      </td>
                      <td className={`px-2 py-1.5 text-terminal-secondary ${peBg}`}>
                        {row.PE ? row.PE.open_interest.toLocaleString() : "-"}
                        {row.PE?.oi_change != null && row.PE.oi_change !== 0 && (
                          <span
                            className={`ml-1 text-[10px] ${
                              row.PE.oi_change > 0 ? "text-emerald-700" : "text-rose-700"
                            }`}
                          >
                            ({row.PE.oi_change > 0 ? "+" : ""}
                            {row.PE.oi_change.toLocaleString()})
                          </span>
                        )}
                        {buildupShortLabel(row.PE?.oi_buildup) && (
                          <span
                            title={row.PE?.oi_buildup || ""}
                            className={`ml-1.5 inline-block px-1 py-0.2 rounded border text-[9px] font-bold ${
                              buildupShortLabel(row.PE?.oi_buildup)!.tone
                            }`}
                          >
                            {buildupShortLabel(row.PE?.oi_buildup)!.code}
                          </span>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </AppShell>
  );
}
