"use client";

import React, { useState } from "react";
import Link from "next/link";
import { Bookmark, BookmarkCheck, ExternalLink, X } from "lucide-react";
import { PayoffChart, type PayoffLegInput } from "@/components/charts/PayoffChart";
import { Table, TableHead, Td, Th, Tr } from "@/components/common/Table";
import { Button, StatusPill } from "@/components/common/ui";
import {
  vetoLabel,
  type GeneratorCandidate,
  type GeneratorRun,
} from "@/components/tools/generatorData";
import { formatInr, formatNumber, formatSignedPnl } from "@/lib/format";

const SPOT_SHOCKS = [-3, -2, -1, 0, 1, 2, 3];
const IV_SHOCKS = [-3, 0, 3];

type DrawerTab = "overview" | "greeks" | "adjustment" | "explain";

function humanise(code: string | null): string {
  if (!code) return "Unavailable";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

function Unavailable() {
  return <span className="font-semibold text-warn">Unavailable</span>;
}

export function GeneratorDetailDrawer({
  candidate: c,
  run,
  onClose,
  onSendToPaper,
  onShadowWatch,
  onToggleSave,
  onExplain,
  onRefreshMargin,
  onToggleCompare,
  isCompared,
  saved,
  shadowWatched,
  proposalId,
  busyKey,
}: {
  candidate: GeneratorCandidate;
  run: GeneratorRun | null;
  onClose: () => void;
  onSendToPaper: (c: GeneratorCandidate) => void;
  onShadowWatch: (c: GeneratorCandidate) => void;
  onToggleSave: (c: GeneratorCandidate, nextSaved: boolean) => void;
  onExplain: (c: GeneratorCandidate) => void;
  onRefreshMargin: (c: GeneratorCandidate) => void;
  onToggleCompare: (id: string) => void;
  isCompared: boolean;
  saved: boolean;
  shadowWatched: boolean;
  proposalId: string | null;
  busyKey: string | null;
}) {
  const [tab, setTab] = useState<DrawerTab>("overview");
  const [scenarioMode, setScenarioMode] = useState<"t0" | "expiry">("t0");

  const greyed = !c.actionable;
  const busy = (kind: string) => busyKey === `${c.candidateId}:${kind}`;
  const expiry = c.expiryDate ?? run?.expiryDate ?? null;
  const underlying = run?.underlying ?? "NIFTY";

  const payoffLegs: PayoffLegInput[] = c.legs
    .filter((l) => l.strike !== null && l.entryPrice !== null)
    .map((l) => ({
      option_type: l.optionType,
      side: l.side,
      strike_price: l.strike as number,
      entry_price: l.entryPrice as number,
      lot_size: Math.max(1, (l.lotSize ?? 1) * (l.ratio ?? 1)),
      iv_pct: l.ivPct,
      expiry_date: expiry,
    }));

  const scenarioLookup = new Map<string, { t0: number | null; expiry: number | null }>();
  for (const s of c.scenarios) {
    scenarioLookup.set(`${s.spotShockPct}|${s.ivShockPts}`, { t0: s.pnlInr, expiry: s.expiryPnlInr });
  }

  const costsPerLot =
    c.ev.chargesPerLotInr !== null || c.ev.slippagePerLotInr !== null
      ? (c.ev.chargesPerLotInr ?? 0) + (c.ev.slippagePerLotInr ?? 0)
      : null;

  const optionChainHref = `/option-chain?underlying=${encodeURIComponent(underlying)}${
    expiry ? `&expiry=${encodeURIComponent(expiry)}` : ""
  }`;
  const strategyLabHref = `/strategy-lab?underlying=${encodeURIComponent(underlying)}`;

  return (
    <div
      className="fixed inset-0 z-50 flex justify-end bg-black/50"
      role="dialog"
      aria-modal="true"
      aria-label={`Details for ${c.label}`}
      onClick={onClose}
    >
      <div
        className="flex h-full w-full max-w-3xl flex-col overflow-hidden border-l border-terminal-border-strong bg-terminal-panel shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Header */}
        <div className="flex flex-wrap items-start justify-between gap-2 border-b border-terminal-border p-4">
          <div className="min-w-0 space-y-1">
            <h2 className="text-sm font-bold text-terminal-text">
              {c.rank !== null ? `#${c.rank} · ` : ""}
              {c.label}
            </h2>
            <p className="text-data font-mono text-terminal-muted">
              {c.catalogCode} · {humanise(c.family)} · {humanise(c.direction)}
              {expiry ? ` · Exp ${expiry}${c.dte !== null ? ` (${c.dte}d)` : ""}` : ""}
              {c.score !== null ? ` · Score ${formatNumber(c.score, 1)}/100` : ""}
            </p>
            <div className="flex flex-wrap gap-1.5 pt-0.5">
              {c.actionable ? (
                <StatusPill tone="profit">Actionable</StatusPill>
              ) : (
                <StatusPill tone="warn">Not actionable</StatusPill>
              )}
              {c.pareto && <StatusPill tone="info">Pareto frontier</StatusPill>}
              {c.pop.horizonUsed && (
                <StatusPill tone="neutral">
                  Horizon: {humanise(c.pop.horizonUsed)}
                  {c.pop.holdingMinutesUsed !== null ? ` (${formatNumber(c.pop.holdingMinutesUsed, 0)}m)` : ""}
                </StatusPill>
              )}
            </div>
          </div>
          <button
            type="button"
            aria-label="Close detail drawer"
            onClick={onClose}
            className="rounded border border-terminal-border bg-terminal-bg p-1.5 text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        {/* Action & deep-link bar */}
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border bg-terminal-bg px-4 py-2.5">
          <div className="flex flex-wrap items-center gap-1.5">
            <Button
              variant="primary"
              disabled={greyed || busy("paper")}
              busy={busy("paper")}
              busyLabel="Sending…"
              onClick={() => onSendToPaper(c)}
            >
              Send to Paper
            </Button>
            <Button
              variant="outline"
              disabled={greyed || busy("shadow") || shadowWatched}
              busy={busy("shadow")}
              onClick={() => onShadowWatch(c)}
            >
              {shadowWatched ? "Shadow watching" : "Shadow Watch"}
            </Button>
            <Button
              variant="outline"
              busy={busy("save")}
              onClick={() => onToggleSave(c, !saved)}
            >
              {saved ? (
                <>
                  <BookmarkCheck className="h-3.5 w-3.5" aria-hidden="true" />
                  Saved
                </>
              ) : (
                <>
                  <Bookmark className="h-3.5 w-3.5" aria-hidden="true" />
                  Save
                </>
              )}
            </Button>
            <Button variant="outline" pressed={isCompared} onClick={() => onToggleCompare(c.candidateId)}>
              {isCompared ? "In Compare" : "Compare"}
            </Button>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-data">
            <Link href={optionChainHref} className="inline-flex items-center gap-1 text-info hover:underline">
              Option Chain
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </Link>
            <Link href={strategyLabHref} className="inline-flex items-center gap-1 text-info hover:underline">
              Strategy Lab
              <ExternalLink className="h-3 w-3" aria-hidden="true" />
            </Link>
            {proposalId && (
              <Link href="/approvals" className="inline-flex items-center gap-1 font-semibold text-profit hover:underline">
                View in Approvals
              </Link>
            )}
          </div>
        </div>

        {/* Tab strip */}
        <div role="tablist" aria-label="Candidate detail sections" className="flex border-b border-terminal-border px-4">
          {(
            [
              ["overview", "Overview & Payoff"],
              ["greeks", "Greeks & Scenarios"],
              ["adjustment", "Adjustment & Heat"],
              ["explain", "Constraints & Explain"],
            ] as Array<[DrawerTab, string]>
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={tab === id}
              onClick={() => setTab(id)}
              className={`border-b-2 px-3 py-2.5 text-xs font-semibold transition-colors ${
                tab === id
                  ? "border-info text-info"
                  : "border-transparent text-terminal-muted hover:text-terminal-text"
              }`}
            >
              {label}
            </button>
          ))}
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto p-4 space-y-4">
          {greyed && (
            <div className="rounded border border-warn-border bg-warn-bg px-3 py-2 text-data text-warn">
              <p className="font-semibold">Not actionable:</p>
              <ul className="mt-1 list-disc space-y-0.5 pl-4">
                {c.vetoReasons.length > 0 ? (
                  c.vetoReasons.map((code) => <li key={code}>{vetoLabel(code)}</li>)
                ) : (
                  <li>{vetoLabel("CAPITAL_INFEASIBLE")}</li>
                )}
              </ul>
            </div>
          )}

          {tab === "overview" && (
            <>
              <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                  <div className="text-data uppercase text-terminal-muted">POP Rank (conservative)</div>
                  <div className="text-xl font-bold tabular-nums text-terminal-text">
                    {c.pop.popRankPct !== null ? `${formatNumber(c.pop.popRankPct, 1)}%` : <Unavailable />}
                  </div>
                  <div className="text-data text-terminal-muted tabular-nums">
                    RN {c.pop.popRnPct !== null ? `${formatNumber(c.pop.popRnPct, 1)}%` : "—"} · Phys{" "}
                    {c.pop.popPhysicalPct !== null ? `${formatNumber(c.pop.popPhysicalPct, 1)}%` : "—"}
                    <br />
                    Cal {c.pop.popCalibratedPct !== null ? `${formatNumber(c.pop.popCalibratedPct, 1)}%` : "—"} · Mgd{" "}
                    {c.pop.managedPopPct !== null ? `${formatNumber(c.pop.managedPopPct, 1)}%` : "—"}
                  </div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                  <div className="text-data uppercase text-terminal-muted">EV after costs / lot</div>
                  <div
                    className={`text-xl font-bold tabular-nums ${
                      (c.ev.evPerLotInr ?? 0) > 0
                        ? "text-profit"
                        : (c.ev.evPerLotInr ?? 0) < 0
                          ? "text-loss"
                          : "text-terminal-text"
                    }`}
                  >
                    {c.ev.evPerLotInr !== null ? formatInr(c.ev.evPerLotInr, 0, { signed: true }) : <Unavailable />}
                  </div>
                  <div className="text-data text-terminal-muted tabular-nums">
                    Expiry EV {c.ev.expiryEvInr !== null ? formatInr(c.ev.expiryEvInr, 0, { signed: true }) : "—"}
                    <br />
                    Charges+Slip {costsPerLot !== null ? formatInr(costsPerLot, 0) : "—"}
                  </div>
                </div>
                <div className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1">
                  <div className="text-data uppercase text-terminal-muted">Sizing &amp; Margin</div>
                  <div className="text-xl font-bold tabular-nums text-terminal-text">
                    {c.sizing.lots !== null ? `${formatNumber(c.sizing.lots, 0)} lot(s)` : <Unavailable />}
                  </div>
                  <div className="text-data text-terminal-muted tabular-nums">
                    Max loss {c.payoff.maxLossPerLotInr !== null ? formatInr(c.payoff.maxLossPerLotInr, 0) : "—"}/lot
                    {c.sizing.minCapitalFor1LotInr !== null && (
                      <span className="block text-warn">
                        1-lot min cap {formatInr(c.sizing.minCapitalFor1LotInr, 0)}
                      </span>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-data tabular-nums">
                <span>
                  Margin:{" "}
                  <strong>
                    {c.sizing.marginEstimatePerLotInr !== null
                      ? `${formatInr(c.sizing.marginEstimatePerLotInr, 0)} / lot`
                      : "Unavailable"}
                  </strong>{" "}
                  ({c.sizing.marginIsEstimated === false ? "broker confirmed" : "estimated"})
                </span>
                <Button variant="outline" busy={busy("margin")} onClick={() => onRefreshMargin(c)}>
                  Fetch live broker margin
                </Button>
              </div>

              <dl className="grid grid-cols-2 gap-2 rounded border border-terminal-border bg-terminal-bg p-3 text-data tabular-nums sm:grid-cols-4">
                <div>
                  <dt className="text-terminal-muted">Max profit / lot</dt>
                  <dd className="font-semibold text-profit">
                    {c.payoff.maxProfitPerLotInr !== null ? formatInr(c.payoff.maxProfitPerLotInr, 0) : "—"}
                  </dd>
                </div>
                <div>
                  <dt className="text-terminal-muted">Reward : Risk</dt>
                  <dd className="font-semibold">
                    {c.payoff.rewardToRisk !== null ? `${formatNumber(c.payoff.rewardToRisk, 2)} : 1` : "—"}
                  </dd>
                </div>
                <div>
                  <dt className="text-terminal-muted">MC check</dt>
                  <dd className="font-semibold">
                    {c.pop.mcPopPct !== null ? `${formatNumber(c.pop.mcPopPct, 1)}%` : "—"}
                    {c.pop.mcAgreementPp !== null ? ` (Δ${formatNumber(c.pop.mcAgreementPp, 2)})` : ""}
                  </dd>
                </div>
                <div>
                  <dt className="text-terminal-muted">Breakevens</dt>
                  <dd className="font-semibold">
                    {c.payoff.breakevens.length > 0
                      ? c.payoff.breakevens.map((b) => formatNumber(b, 0)).join(" · ")
                      : "—"}
                  </dd>
                </div>
              </dl>

              {c.legs.length > 0 && (
                <Table caption={`Legs for ${c.label}`} className="min-w-[520px]">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Symbol</Th>
                      <Th scope="col">Side</Th>
                      <Th scope="col">Strike</Th>
                      <Th scope="col">Ratio</Th>
                      <Th scope="col">Entry</Th>
                      <Th scope="col">IV</Th>
                      <Th scope="col">Liq</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {c.legs.map((leg, i) => (
                      <Tr key={`${leg.tradingSymbol}-${i}`}>
                        <Th scope="row" className="font-mono text-data">{leg.tradingSymbol}</Th>
                        <Td>
                          <StatusPill tone={leg.side === "BUY" ? "profit" : "loss"}>{leg.side}</StatusPill>
                        </Td>
                        <Td className="tabular-nums">{leg.strike !== null ? formatNumber(leg.strike, 0) : "—"}</Td>
                        <Td className="tabular-nums">{leg.ratio ?? "—"}</Td>
                        <Td className="tabular-nums">{leg.entryPrice !== null ? formatInr(leg.entryPrice, 2) : "—"}</Td>
                        <Td className="tabular-nums">{leg.ivPct !== null ? `${formatNumber(leg.ivPct, 1)}%` : "—"}</Td>
                        <Td className="tabular-nums">{leg.liquidityScore !== null ? formatNumber(leg.liquidityScore, 0) : "—"}</Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              )}

              {payoffLegs.length > 0 && (
                <PayoffChart
                  legs={payoffLegs}
                  spotPrice={run?.chain.spotPrice ?? undefined}
                  breakevens={c.payoff.breakevens}
                  height={200}
                />
              )}
            </>
          )}

          {tab === "greeks" && (
            <>
              {c.greeks ? (
                <Table caption="Greeks per lot now versus target expiry" className="min-w-[360px]">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Greek</Th>
                      <Th scope="col">Now</Th>
                      <Th scope="col">Target ({c.greeks.targetDate ?? "expiry"})</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {(
                      [
                        ["Delta", c.greeks.now.delta, c.greeks.target.delta, 2],
                        ["Gamma", c.greeks.now.gamma, c.greeks.target.gamma, 4],
                        ["Theta / day", c.greeks.now.thetaPerDay, c.greeks.target.thetaPerDay, 2],
                        ["Vega / 1% IV", c.greeks.now.vegaPer1Pct, c.greeks.target.vegaPer1Pct, 2],
                      ] as Array<[string, number | null, number | null, number]>
                    ).map(([lbl, n, t, dec]) => (
                      <Tr key={lbl}>
                        <Th scope="row">{lbl}</Th>
                        <Td className="tabular-nums">{n !== null ? formatNumber(n, dec) : "—"}</Td>
                        <Td className="tabular-nums">{t !== null ? formatNumber(t, dec) : "—"}</Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              ) : (
                <p className="text-xs text-terminal-muted">Greeks unavailable for this candidate.</p>
              )}

              <div className="space-y-2">
                <div className="flex items-center justify-between">
                  <h3 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
                    Scenario P&amp;L Heatmap (per lot)
                  </h3>
                  <div className="flex gap-1">
                    {(["t0", "expiry"] as const).map((m) => (
                      <button
                        key={m}
                        type="button"
                        aria-pressed={scenarioMode === m}
                        onClick={() => setScenarioMode(m)}
                        className={`rounded border px-2 py-1 text-data font-medium ${
                          scenarioMode === m
                            ? "border-info-border bg-info-bg text-info"
                            : "border-terminal-border bg-terminal-bg text-terminal-secondary"
                        }`}
                      >
                        {m === "t0" ? "T+0 reprice" : "At expiry"}
                      </button>
                    ))}
                  </div>
                </div>
                {c.scenarios.length > 0 ? (
                  <Table caption="Spot and IV shock matrix" className="min-w-[420px]">
                    <TableHead>
                      <Tr>
                        <Th scope="col">Spot ↓ · IV →</Th>
                        {IV_SHOCKS.map((iv) => (
                          <Th key={iv} scope="col">IV {iv > 0 ? `+${iv}` : iv} pts</Th>
                        ))}
                      </Tr>
                    </TableHead>
                    <tbody className="divide-y divide-terminal-border">
                      {SPOT_SHOCKS.map((spotShock) => (
                        <Tr key={spotShock}>
                          <Th scope="row">Spot {spotShock > 0 ? `+${spotShock}` : spotShock}%</Th>
                          {IV_SHOCKS.map((iv) => {
                            const cell = scenarioLookup.get(`${spotShock}|${iv}`);
                            const v = scenarioMode === "t0" ? (cell?.t0 ?? null) : (cell?.expiry ?? null);
                            return (
                              <Td
                                key={iv}
                                className={`tabular-nums font-semibold ${
                                  v === null
                                    ? "text-warn"
                                    : v > 0
                                      ? "bg-profit-bg text-profit"
                                      : v < 0
                                        ? "bg-loss-bg text-loss"
                                        : "text-terminal-text"
                                }`}
                              >
                                {v === null ? "—" : formatSignedPnl(v, 0)}
                              </Td>
                            );
                          })}
                        </Tr>
                      ))}
                    </tbody>
                  </Table>
                ) : (
                  <p className="text-xs text-terminal-muted">Scenario table unavailable.</p>
                )}
              </div>
            </>
          )}

          {tab === "adjustment" && (
            <>
              {c.adjustment ? (
                <div className="space-y-3 rounded border border-terminal-border bg-terminal-bg p-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
                      Adjustment plan ({c.adjustment.testedSide ? `Tested: ${humanise(c.adjustment.testedSide)}` : "No trigger hit"})
                    </h3>
                    <StatusPill tone="info">Display only — no order is placed</StatusPill>
                  </div>
                  <dl className="grid grid-cols-2 gap-2 text-data tabular-nums sm:grid-cols-4">
                    <div>
                      <dt className="text-terminal-muted">Action</dt>
                      <dd className="font-semibold">{humanise(c.adjustment.action)}</dd>
                    </div>
                    <div>
                      <dt className="text-terminal-muted">Est. cost</dt>
                      <dd className="font-semibold">{c.adjustment.estCostInr !== null ? formatInr(c.adjustment.estCostInr, 0) : "—"}</dd>
                    </div>
                    <div>
                      <dt className="text-terminal-muted">Exit cost</dt>
                      <dd className="font-semibold">{c.adjustment.exitCostInr !== null ? formatInr(c.adjustment.exitCostInr, 0) : "—"}</dd>
                    </div>
                    <div>
                      <dt className="text-terminal-muted">New max loss / POP</dt>
                      <dd className="font-semibold">
                        {c.adjustment.newMaxLossInr !== null ? formatInr(c.adjustment.newMaxLossInr, 0) : "—"} ·{" "}
                        {c.adjustment.newPopPct !== null ? `${formatNumber(c.adjustment.newPopPct, 1)}%` : "—"}
                      </dd>
                    </div>
                  </dl>
                  {(c.adjustment.popFloorPct !== null || c.adjustment.deltaCap !== null) && (
                    <p className="text-data text-terminal-muted tabular-nums">
                      Trigger thresholds: POP floor {c.adjustment.popFloorPct !== null ? `${formatNumber(c.adjustment.popFloorPct, 1)}%` : "—"} · |Δ| cap {c.adjustment.deltaCap !== null ? formatNumber(c.adjustment.deltaCap, 1) : "—"}
                    </p>
                  )}
                  {c.adjustment.triggers.length > 0 ? (
                    <ul className="list-disc space-y-1 pl-4 text-xs text-terminal-secondary">
                      {c.adjustment.triggers.map((t, i) => (
                        <li key={i}>
                          <strong>{t.side ? humanise(t.side) : "Trigger"}:</strong>{" "}
                          {t.spot !== null ? `spot ${formatNumber(t.spot, 2)}` : "spot n/a"}
                          {t.spotShockPct !== null ? ` (${t.spotShockPct > 0 ? "+" : ""}${formatNumber(t.spotShockPct, 2)}%)` : ""}
                          {t.reason ? ` — ${humanise(t.reason)}` : ""}
                          {t.popPct !== null ? ` · POP ${formatNumber(t.popPct, 1)}%` : ""}
                          {t.netDelta !== null ? ` · net Δ ${formatNumber(t.netDelta, 2)}` : ""}
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="text-xs text-terminal-muted">No adjustment trigger inside ±3% spot range.</p>
                  )}
                  {c.adjustment.adjustmentLegs.length > 0 && (
                    <Table caption="Suggested adjustment legs" className="min-w-[400px]">
                      <TableHead>
                        <Tr>
                          <Th scope="col">Action</Th>
                          <Th scope="col">Side</Th>
                          <Th scope="col">Strike</Th>
                          <Th scope="col">Type</Th>
                          <Th scope="col">Ratio</Th>
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {c.adjustment.adjustmentLegs.map((leg, i) => (
                          <Tr key={i}>
                            <Td className="font-mono text-data">{humanise(leg.action)}</Td>
                            <Td>
                              <StatusPill tone={leg.side === "BUY" ? "profit" : "loss"}>{leg.side}</StatusPill>
                            </Td>
                            <Td className="tabular-nums">{leg.strike !== null ? formatNumber(leg.strike, 0) : "—"}</Td>
                            <Td>{leg.optionType}</Td>
                            <Td className="tabular-nums">{leg.ratio ?? 1}</Td>
                          </Tr>
                        ))}
                      </tbody>
                    </Table>
                  )}
                </div>
              ) : (
                <p className="text-xs text-terminal-muted">Adjustment plan unavailable.</p>
              )}

              {c.portfolioImpact && (
                <div className="space-y-2 rounded border border-terminal-border bg-terminal-bg p-3 text-xs">
                  <div className="flex items-center justify-between">
                    <h3 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
                      Portfolio Heat ({c.portfolioImpact.executionMode ?? "PAPER"} book)
                    </h3>
                    {c.portfolioImpact.veto && <StatusPill tone="loss">Heat cap veto</StatusPill>}
                  </div>
                  <p className="tabular-nums text-terminal-secondary">
                    Open risk heat:{" "}
                    <strong>
                      {c.portfolioImpact.heatBeforePct !== null ? `${formatNumber(c.portfolioImpact.heatBeforePct, 2)}%` : "—"} →{" "}
                      {c.portfolioImpact.heatAfterPct !== null ? `${formatNumber(c.portfolioImpact.heatAfterPct, 2)}%` : "—"}
                    </strong>{" "}
                    {c.portfolioImpact.heatCapPct !== null ? `(cap ${formatNumber(c.portfolioImpact.heatCapPct, 2)}%)` : ""}
                  </p>
                  {c.portfolioImpact.sameDirectionOpen && (
                    <p className="text-warn">
                      Concentration penalty applied ({c.portfolioImpact.scorePenalty ?? -10} pts): an open{" "}
                      {c.portfolioImpact.executionMode ?? "PAPER"} position already leans the same direction on{" "}
                      {underlying}.
                    </p>
                  )}
                </div>
              )}
            </>
          )}

          {tab === "explain" && (
            <div className="space-y-4">
              {c.constraintResults.length > 0 && (
                <Table caption="Constraint checks" className="min-w-[380px]">
                  <TableHead>
                    <Tr>
                      <Th scope="col">Constraint</Th>
                      <Th scope="col">Required</Th>
                      <Th scope="col">Actual</Th>
                      <Th scope="col">Result</Th>
                    </Tr>
                  </TableHead>
                  <tbody className="divide-y divide-terminal-border">
                    {c.constraintResults.map((r) => (
                      <Tr key={r.name}>
                        <Th scope="row">{humanise(r.name)}</Th>
                        <Td className="tabular-nums">{r.required ?? "—"}</Td>
                        <Td className="tabular-nums">{r.actual ?? "—"}</Td>
                        <Td>
                          <StatusPill tone={r.passed === null ? "warn" : r.passed ? "profit" : "loss"}>
                            {r.passed === null ? "Unknown" : r.passed ? "PASS" : "FAIL"}
                          </StatusPill>
                        </Td>
                      </Tr>
                    ))}
                  </tbody>
                </Table>
              )}

              <div className="space-y-2 rounded border border-terminal-border bg-terminal-bg p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-2">
                    <h3 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
                      Grounded Explanation
                    </h3>
                    {c.explanation?.groundingStatus && (
                      <StatusPill
                        tone={c.explanation.groundingStatus.toUpperCase().includes("SUPPRESSED") ? "warn" : "info"}
                      >
                        {humanise(c.explanation.groundingStatus)}
                      </StatusPill>
                    )}
                  </div>
                  <Button
                    variant="outline"
                    busy={busy("explain")}
                    busyLabel="Explaining…"
                    onClick={() => onExplain(c)}
                  >
                    Explain with AI
                  </Button>
                </div>
                <p className="text-xs text-terminal-secondary leading-relaxed">
                  {c.explanation?.summary ?? "Click Explain with AI for a grounded summary of this candidate."}
                </p>
                {c.explanation && c.explanation.observations.length > 0 && (
                  <ul className="list-disc space-y-1 pl-4 text-xs text-terminal-secondary">
                    {c.explanation.observations.map((o, i) => <li key={i}>{o}</li>)}
                  </ul>
                )}
                {c.explanation && c.explanation.risks.length > 0 && (
                  <ul className="list-disc space-y-1 pl-4 text-xs text-warn">
                    {c.explanation.risks.map((r, i) => <li key={i}>Risk: {r}</li>)}
                  </ul>
                )}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
