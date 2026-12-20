"use client";

/**
 * GEX Visualizer (Tool 1): dealer gamma-exposure profile + hedging
 * simulator. Read-only analytics — GEX v2 is telemetry until outcome
 * validation proves an edge, and this page never gates or sizes trades.
 * Load/poll/stale handling follows the option-chain page pattern: a
 * failed refresh keeps the last snapshot on screen with a warning, and
 * the StaleChip (never a "live" label) carries freshness.
 */
import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { LogIn } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StaleChip,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { useTerminal } from "@/components/common/TerminalProvider";
import {
  CumulativeGammaChart,
  GexProfileChart,
  type GexMarker,
} from "@/components/charts/GexProfileChart";
import {
  bandLabel,
  fetchGexProfile,
  fetchGexSimulation,
  type GexProfile,
  type GexSimulation,
} from "@/components/tools/gexData";
import { ApiError, getStoredAccessToken } from "@/lib/api";
import { formatInr, formatIstTime, formatNumber } from "@/lib/format";
import { usePolling } from "@/lib/polling";
import { humaniseCode } from "@/lib/veto-copy";
import type { DataProvenance } from "@/types/trading";

const UNDERLYINGS = ["NIFTY", "BANKNIFTY", "FINNIFTY", "RELIANCE", "TCS"];
const PROVENANCE_VALUES: DataProvenance[] = [
  "LIVE",
  "PAPER",
  "BACKTEST",
  "DELAYED",
  "ESTIMATED",
  "STALE",
  "SHADOW",
  "UNKNOWN",
];

function crText(value: number | null): string {
  return value === null ? "Unavailable" : `${formatNumber(value, 2)} Cr`;
}

function regimeTone(regime: string | null): "profit" | "loss" | "warn" | "neutral" {
  switch (regime) {
    case "POSITIVE_GAMMA_PINNING":
      return "profit";
    case "NEGATIVE_GAMMA_ACCELERATION":
      return "loss";
    case "TRANSITION_ZONE":
      return "warn";
    default:
      return "neutral";
  }
}

function regimeReadout(profile: GexProfile): string {
  switch (profile.dealerRegime) {
    case "POSITIVE_GAMMA_PINNING":
      return "Dealers are net long gamma at spot: their hedging sells rallies and buys dips, which tends to pin price and dampen moves (mean-reversion conditions).";
    case "NEGATIVE_GAMMA_ACCELERATION":
      return "Dealers are net short gamma at spot: their hedging buys rallies and sells dips, which tends to accelerate moves (trend/momentum conditions).";
    case "TRANSITION_ZONE":
      return "Spot is near the gamma flip: dealer hedging is roughly balanced here and can switch direction with a small move.";
    case "NO_POSITIONING":
      return "No measurable dealer gamma positioning in this chain (open interest or valid IVs are missing), so no regime read is available.";
    default:
      return "Dealer regime unavailable for this snapshot.";
  }
}

export default function GexVisualizerPage() {
  const { activeProvenance } = useTerminal();
  const [underlying, setUnderlying] = useState("NIFTY");
  const [expiry, setExpiry] = useState("");
  const [profile, setProfile] = useState<GexProfile | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(true);
  const [shiftPct, setShiftPct] = useState(0);
  const [simulation, setSimulation] = useState<GexSimulation | null>(null);
  const [simError, setSimError] = useState<string | null>(null);
  const [simLoading, setSimLoading] = useState(false);

  const underlyingRef = useRef(underlying);
  const expiryRef = useRef(expiry);
  underlyingRef.current = underlying;
  expiryRef.current = expiry;
  const profileSeqRef = useRef(0);
  const simSeqRef = useRef(0);

  const loadProfile = useCallback(async () => {
    if (!getStoredAccessToken()) {
      setAuthenticated(false);
      setLoading(false);
      return;
    }
    setAuthenticated(true);
    const seq = ++profileSeqRef.current;
    const requestedUnderlying = underlyingRef.current;
    try {
      const res = await fetchGexProfile(requestedUnderlying, expiryRef.current);
      // A slow response for the previous underlying must never land
      // under the new header (same guard as the option-chain page).
      if (profileSeqRef.current !== seq || underlyingRef.current !== requestedUnderlying) return;
      if (res.underlyingName && res.underlyingName !== requestedUnderlying) return;
      setProfile(res);
      setNotice(null);
      if (!expiryRef.current && res.expiryDate) setExpiry(res.expiryDate);
    } catch (e) {
      if (profileSeqRef.current !== seq) return;
      if (!(e instanceof ApiError && e.code === "ABORTED")) {
        setNotice(e instanceof Error ? e.message : "Failed to load GEX profile");
      }
    } finally {
      if (profileSeqRef.current === seq) setLoading(false);
    }
  }, []);

  const loadSimulation = useCallback(async (shift: number) => {
    if (!getStoredAccessToken()) return;
    const seq = ++simSeqRef.current;
    const requestedUnderlying = underlyingRef.current;
    setSimLoading(true);
    try {
      const res = await fetchGexSimulation(requestedUnderlying, expiryRef.current, shift);
      if (simSeqRef.current !== seq || underlyingRef.current !== requestedUnderlying) return;
      setSimulation(res);
      setSimError(null);
    } catch (e) {
      if (simSeqRef.current !== seq) return;
      if (!(e instanceof ApiError && e.code === "ABORTED")) {
        setSimError(e instanceof Error ? e.message : "Simulation unavailable");
      }
    } finally {
      if (simSeqRef.current === seq) setSimLoading(false);
    }
  }, []);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
    setSimulation(null);
    void loadProfile();
  }, [underlying, expiry, loadProfile]);

  // Debounced simulation fetch: slider drags fire at most one request
  // per pause, and the seq guard drops any out-of-order response.
  useEffect(() => {
    if (authenticated !== true) return;
    const timer = window.setTimeout(() => void loadSimulation(shiftPct), 300);
    return () => window.clearTimeout(timer);
  }, [shiftPct, underlying, expiry, authenticated, loadSimulation]);

  usePolling(loadProfile, 15000, { enabled: authenticated === true, runImmediately: false });

  const profileStale = notice !== null && profile !== null;
  const snapshotMs = profile?.snapshotMs ?? null;
  const provenance: DataProvenance =
    profile?.provenance && PROVENANCE_VALUES.includes(profile.provenance as DataProvenance)
      ? (profile.provenance as DataProvenance)
      : activeProvenance;

  const markers: GexMarker[] = useMemo(() => {
    if (!profile) return [];
    return [
      { value: profile.spot, label: "Spot", kind: "spot" },
      { value: profile.gammaFlipLevel, label: "Flip", kind: "flip" },
      { value: profile.callWallOi?.strike ?? null, label: "Call wall", kind: "wall" },
      { value: profile.putWallOi?.strike ?? null, label: "Put wall", kind: "wall" },
      { value: profile.maxPain.strike, label: "Max pain", kind: "maxpain" },
    ];
  }, [profile]);

  const hasPositioning = useMemo(
    () =>
      (profile?.bars ?? []).some(
        (b) => (b.callGexCr ?? 0) !== 0 || (b.putGexCr ?? 0) !== 0 || (b.netGexCr ?? 0) !== 0
      ),
    [profile]
  );

  const maxPainPayout = useMemo(() => {
    if (!profile || profile.maxPain.strike === null) return null;
    const point = profile.maxPain.curve.find((p) => p.settle === profile.maxPain.strike);
    if (!point) return null;
    return profile.maxPain.units === "INR" ? point.payoutInr : point.payoutIndex;
  }, [profile]);

  const simStaleSnapshot =
    simulation !== null &&
    profile !== null &&
    simulation.snapshotMs !== null &&
    profile.snapshotMs !== null &&
    simulation.snapshotMs < profile.snapshotMs;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="GEX Visualizer"
          subtitle="Dealer gamma exposure by strike, gamma flip, OI walls, max pain and a hedging-flow simulator (telemetry only — never gates trades)"
          badge={
            <>
              <ProvenanceBadge label={provenance} />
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
                {(profile?.availableExpiries || []).map((exp) => (
                  <option key={exp} value={exp}>
                    {exp}
                  </option>
                ))}
              </select>
            </div>
          }
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to load the dealer gamma-exposure profile and hedging simulator. No default
              figures are shown while signed out.
            </p>
            <Link
              href="/login?next=/gex"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md bg-info-solid hover:bg-info-solid-hover px-4 py-2 text-xs font-semibold text-white transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view GEX Visualizer
            </Link>
          </div>
        )}

        {notice && !profile && authenticated && (
          <PanelError message={`GEX profile unavailable: ${notice}`} onRetry={() => void loadProfile()} />
        )}
        {profileStale && (
          <div className="flex flex-wrap items-center gap-2 text-xs text-warn">
            <span>Refresh failed ({notice}) — showing last GEX snapshot. Verify before trading.</span>
            <Button variant="outline" onClick={() => void loadProfile()}>
              Retry
            </Button>
          </div>
        )}

        {loading && !profile && authenticated ? (
          <SkeletonRows rows={8} />
        ) : profile ? (
          <div className={`space-y-3 ${profileStale ? "opacity-60" : ""}`}>
            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-4 gap-2.5">
              <StatCard
                label="Spot"
                value={profile.spot !== null ? formatNumber(profile.spot, 2) : "Unavailable"}
                sub={<StaleChip updatedAt={snapshotMs} />}
              />
              <StatCard
                label="Net GEX (all strikes)"
                value={crText(profile.totalNetGexCr)}
                sub={
                  profile.grossGexCr !== null
                    ? `Gross ${formatNumber(profile.grossGexCr, 2)} Cr`
                    : undefined
                }
                tone={
                  profile.totalNetGexCr === null
                    ? "warn"
                    : profile.totalNetGexCr >= 0
                      ? "profit"
                      : "loss"
                }
              />
              <StatCard
                label="GEX at spot"
                value={crText(profile.gexAtSpotCr)}
                sub="Spot-swept cumulative gamma at current spot"
              />
              <StatCard
                label="Gamma flip"
                value={
                  profile.gammaFlipLevel !== null
                    ? formatNumber(profile.gammaFlipLevel, 2)
                    : "Unavailable"
                }
                sub={profile.flipMethod ? humaniseCode(profile.flipMethod) : undefined}
              />
              <StatCard
                label="Dealer regime"
                value={
                  <StatusPill tone={regimeTone(profile.dealerRegime)}>
                    {profile.dealerRegime ? humaniseCode(profile.dealerRegime) : "Unavailable"}
                  </StatusPill>
                }
                sub={
                  profile.intradayBias
                    ? `Intraday bias: ${humaniseCode(profile.intradayBias)}`
                    : undefined
                }
              />
              <StatCard
                label="Call wall (OI)"
                value={
                  profile.callWallOi
                    ? formatNumber(profile.callWallOi.strike, 0)
                    : "Unavailable"
                }
                sub={
                  profile.callWallOi?.value != null
                    ? `CE OI ${formatNumber(profile.callWallOi.value, 0)}`
                    : undefined
                }
              />
              <StatCard
                label="Put wall (OI)"
                value={
                  profile.putWallOi ? formatNumber(profile.putWallOi.strike, 0) : "Unavailable"
                }
                sub={
                  profile.putWallOi?.value != null
                    ? `PE OI ${formatNumber(profile.putWallOi.value, 0)}`
                    : undefined
                }
              />
              <StatCard
                label="Max pain"
                value={
                  profile.maxPain.strike !== null
                    ? formatNumber(profile.maxPain.strike, 0)
                    : "Unavailable"
                }
                sub={
                  maxPainPayout !== null
                    ? profile.maxPain.units === "INR"
                      ? `Min payout ${formatInr(maxPainPayout, 0)}`
                      : `Min payout index ${formatNumber(maxPainPayout, 0)}`
                    : undefined
                }
              />
            </div>

            <div className="terminal-card px-3.5 py-2.5 text-xs space-y-1">
              <p className="text-terminal-secondary">{regimeReadout(profile)}</p>
              <p className="text-data text-terminal-muted">
                GEX units: ₹ crore per 1% spot move. Sign convention: dealers long calls (+),
                short puts (−). Snapshot {formatIstTime(snapshotMs)}
                {profile.excludedLegs !== null && profile.excludedLegs > 0
                  ? ` · ${profile.excludedLegs} leg(s) excluded for invalid IV`
                  : ""}
                {" · "}GEX is telemetry only until outcome validation proves an edge.
              </p>
            </div>

            {profile.bars.length === 0 ? (
              <EmptyState
                title="No option chain strikes loaded"
                description="The chain payload contained no strikes for this underlying/expiry, so no GEX profile can be drawn."
                action={
                  <Button variant="outline" onClick={() => void loadProfile()}>
                    Retry
                  </Button>
                }
              />
            ) : !hasPositioning ? (
              <NoticeBanner
                tone="warning"
                message="No dealer gamma positioning is measurable in this chain (zero GEX at every strike — open interest or valid IVs are missing). The strike table below still shows the raw OI."
              />
            ) : (
              <section aria-label="GEX by strike chart" className="space-y-2">
                <GexProfileChart bars={profile.bars} markers={markers} />
                <p className="text-data text-terminal-muted">
                  Call-wall and put-wall markers use open interest; the largest-GEX strikes are{" "}
                  {profile.callWallGex
                    ? `call ${formatNumber(profile.callWallGex.strike, 0)} (${crText(profile.callWallGex.value)})`
                    : "call unavailable"}
                  {" and "}
                  {profile.putWallGex
                    ? `put ${formatNumber(profile.putWallGex.strike, 0)} (${crText(profile.putWallGex.value)})`
                    : "put unavailable"}
                  .
                </p>
              </section>
            )}

            {profile.cumulative.length >= 2 && (
              <section aria-label="Cumulative gamma profile" className="space-y-2">
                <CumulativeGammaChart
                  points={profile.cumulative}
                  spot={profile.spot}
                  flip={profile.gammaFlipLevel}
                />
                <p className="text-data text-terminal-muted">
                  G(S) recomputes every leg&apos;s gamma as if spot were at S. Where the curve
                  crosses zero is the gamma flip: above it dealers are net long gamma, below it
                  net short.
                </p>
              </section>
            )}

            <section aria-label="Dealer hedging simulator" className="terminal-card p-3.5 space-y-3">
              <SectionHeader
                title="Dealer-hedging simulator"
                actions={
                  simLoading ? (
                    <span className="text-data font-mono text-terminal-muted" role="status">
                      Simulating…
                    </span>
                  ) : undefined
                }
              />
              <div className="space-y-1.5">
                <label htmlFor="gex-shift-slider" className="block text-xs text-terminal-secondary">
                  Hypothetical spot shift:{" "}
                  <span className="font-mono font-semibold text-terminal-text">
                    {shiftPct > 0 ? "+" : ""}
                    {formatNumber(shiftPct, 2)}%
                  </span>
                  {profile.spot !== null && (
                    <span className="text-terminal-muted">
                      {" "}
                      ({formatNumber(profile.spot, 0)} →{" "}
                      {formatNumber(profile.spot * (1 + shiftPct / 100), 0)})
                    </span>
                  )}
                </label>
                <input
                  id="gex-shift-slider"
                  type="range"
                  min={-3}
                  max={3}
                  step={0.25}
                  value={shiftPct}
                  aria-valuetext={`${shiftPct > 0 ? "+" : ""}${formatNumber(shiftPct, 2)} percent spot shift`}
                  onChange={(e) => setShiftPct(Number(e.target.value))}
                  className="w-full min-h-[40px]"
                />
                <div className="flex justify-between text-meta font-mono text-terminal-muted">
                  <span>−3%</span>
                  <span>0%</span>
                  <span>+3%</span>
                </div>
              </div>

              {simError && !simulation ? (
                <PanelError
                  message={`Simulation unavailable: ${simError}`}
                  onRetry={() => void loadSimulation(shiftPct)}
                />
              ) : simulation ? (
                <div className={simError ? "opacity-60 space-y-3" : "space-y-3"}>
                  {simError && (
                    <p className="text-xs text-warn">
                      Refresh failed ({simError}) — showing last simulation.
                    </p>
                  )}
                  {simStaleSnapshot && (
                    <p className="text-xs text-warn">
                      Simulation uses an older chain snapshot than the profile above — move the
                      slider or wait for the next refresh to re-run it.
                    </p>
                  )}
                  {simulation.status === "UNAVAILABLE" ? (
                    <NoticeBanner
                      tone="warning"
                      message={`Simulation unavailable: ${
                        simulation.reason
                          ? humaniseCode(simulation.reason)
                          : "the chain has no legs that can be repriced"
                      }. No hedge flow is estimated from missing data.`}
                    />
                  ) : (
                    <>
                      <div className="flex flex-wrap items-center gap-2 text-xs">
                        <StatusPill
                          tone={
                            simulation.hedgeDirection === "BUY"
                              ? "profit"
                              : simulation.hedgeDirection === "SELL"
                                ? "loss"
                                : "neutral"
                          }
                        >
                          Dealers {simulation.hedgeDirection ?? "—"} underlying
                        </StatusPill>
                        <span className="font-mono tabular-nums text-terminal-secondary">
                          Hedge flow{" "}
                          {simulation.hedgeFlowUnits !== null
                            ? `${simulation.hedgeFlowUnits > 0 ? "+" : ""}${formatNumber(simulation.hedgeFlowUnits, 0)} units`
                            : "—"}{" "}
                          ({formatInr(simulation.hedgeFlowInr, 0, { signed: true })})
                        </span>
                      </div>
                      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 font-mono text-data tabular-nums">
                        <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                          <div className="text-meta text-terminal-muted">DEALER DELTA NOW</div>
                          <div className="font-semibold text-terminal-text">
                            {simulation.dealerDeltaNow !== null
                              ? formatNumber(simulation.dealerDeltaNow, 0)
                              : "—"}
                          </div>
                        </div>
                        <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                          <div className="text-meta text-terminal-muted">DEALER DELTA SHIFTED</div>
                          <div className="font-semibold text-terminal-text">
                            {simulation.dealerDeltaShifted !== null
                              ? formatNumber(simulation.dealerDeltaShifted, 0)
                              : "—"}
                          </div>
                        </div>
                        <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                          <div className="text-meta text-terminal-muted">GEX NOW</div>
                          <div className="font-semibold text-terminal-text">
                            {crText(simulation.gexNowCr)}
                          </div>
                        </div>
                        <div className="rounded border border-terminal-border bg-terminal-bg p-2">
                          <div className="text-meta text-terminal-muted">GEX SHIFTED</div>
                          <div className="font-semibold text-terminal-text">
                            {crText(simulation.gexShiftedCr)}
                          </div>
                        </div>
                      </div>
                      <p className="text-xs text-terminal-secondary">
                        {simulation.hedgeDirection === "BUY"
                          ? "Dealer delta falls on this move, so dealers must buy the underlying to return to delta-neutral — hedging flow that pushes price further in the same direction as the move when gamma is negative."
                          : simulation.hedgeDirection === "SELL"
                            ? "Dealer delta rises on this move, so dealers must sell the underlying to return to delta-neutral — hedging flow that pushes against the move when gamma is positive."
                            : "Dealer delta is unchanged at this shift, so no re-hedging flow is required."}
                      </p>
                      {simulation.bands.length > 0 && (
                        <div className="grid grid-cols-2 lg:grid-cols-4 gap-2 font-mono text-data tabular-nums">
                          {simulation.bands.map((b) => (
                            <div
                              key={b.band}
                              className="rounded border border-terminal-border bg-terminal-bg p-2"
                            >
                              <div className="text-meta text-terminal-muted">{bandLabel(b.band)}</div>
                              <div className="font-semibold text-terminal-text">
                                {b.hedgeFlowUnits !== null
                                  ? `${b.hedgeFlowUnits > 0 ? "+" : ""}${formatNumber(b.hedgeFlowUnits, 0)} units`
                                  : "—"}
                              </div>
                              <div className="text-terminal-muted">
                                {b.strikes !== null ? `${b.strikes} strike(s)` : ""}
                              </div>
                            </div>
                          ))}
                        </div>
                      )}
                      <p className="text-data text-terminal-muted">
                        Repriced {simulation.legsUsed ?? "—"} leg(s)
                        {simulation.legsExcluded !== null && simulation.legsExcluded > 0
                          ? `, excluded ${simulation.legsExcluded} leg(s) without valid IV/gamma or OI`
                          : ""}
                        . Simulation snapshot {formatIstTime(simulation.snapshotMs)}.
                      </p>
                    </>
                  )}
                  {simulation.assumptions.length > 0 && (
                    <details className="text-xs text-terminal-secondary">
                      <summary className="cursor-pointer font-semibold text-terminal-text">
                        Simulation assumptions
                      </summary>
                      <ul className="mt-1.5 list-disc space-y-1 pl-5">
                        {simulation.assumptions.map((a) => (
                          <li key={a}>{a}</li>
                        ))}
                      </ul>
                    </details>
                  )}
                </div>
              ) : (
                <SkeletonRows rows={2} />
              )}
            </section>

            {profile.bars.length > 0 && (
              <section aria-label="GEX by strike data table" className="space-y-2">
                <SectionHeader title="GEX by strike (data table)" />
                <div className="terminal-card overflow-auto max-h-[52vh]">
                  <Table
                    caption={
                      <>
                        Dealer gamma exposure by strike for {underlying} expiry{" "}
                        {profile.expiryDate ?? expiry}: call and put open interest, call GEX, put
                        GEX and net GEX in crore rupees per one percent move. Spot is{" "}
                        {profile.spot !== null ? formatNumber(profile.spot, 2) : "unavailable"}.
                      </>
                    }
                    className="min-w-[720px] text-data text-right"
                  >
                    <TableHead>
                      <Tr>
                        <Th scope="col" className="text-left">Strike</Th>
                        <Th scope="col">CE OI</Th>
                        <Th scope="col">PE OI</Th>
                        <Th scope="col">Call GEX (Cr)</Th>
                        <Th scope="col">Put GEX (Cr)</Th>
                        <Th scope="col">Net GEX (Cr)</Th>
                        <Th scope="col" className="text-left">Levels</Th>
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {profile.bars.map((b) => {
                        const levels: string[] = [];
                        if (profile.atmStrike === b.strike) levels.push("ATM");
                        if (profile.callWallOi?.strike === b.strike) levels.push("Call wall");
                        if (profile.putWallOi?.strike === b.strike) levels.push("Put wall");
                        if (profile.maxPain.strike === b.strike) levels.push("Max pain");
                        return (
                          <Tr key={b.strike}>
                            <Th scope="row" className="text-left font-bold text-terminal-text">
                              {formatNumber(b.strike, 0)}
                            </Th>
                            <Td>{b.ceOi !== null ? formatNumber(b.ceOi, 0) : "—"}</Td>
                            <Td>{b.peOi !== null ? formatNumber(b.peOi, 0) : "—"}</Td>
                            <Td className="text-profit">
                              {b.callGexCr !== null ? formatNumber(b.callGexCr, 2) : "—"}
                            </Td>
                            <Td className="text-loss">
                              {b.putGexCr !== null ? formatNumber(b.putGexCr, 2) : "—"}
                            </Td>
                            <Td
                              className={
                                b.netGexCr === null
                                  ? ""
                                  : b.netGexCr >= 0
                                    ? "text-profit font-semibold"
                                    : "text-loss font-semibold"
                              }
                            >
                              {b.netGexCr !== null ? formatNumber(b.netGexCr, 2) : "—"}
                            </Td>
                            <Td className="text-left">
                              {levels.length > 0 ? (
                                <span className="flex flex-wrap gap-1">
                                  {levels.map((l) => (
                                    <StatusPill key={l} tone="info">
                                      {l}
                                    </StatusPill>
                                  ))}
                                </span>
                              ) : (
                                "—"
                              )}
                            </Td>
                          </Tr>
                        );
                      })}
                    </tbody>
                  </Table>
                </div>
              </section>
            )}
          </div>
        ) : null}
      </div>
    </AppShell>
  );
}
