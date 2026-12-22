"use client";

import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { LogIn, RefreshCw, Target } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { EmptyState, NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import {
  Button,
  PanelError,
  SectionHeader,
  SkeletonRows,
  StatCard,
  StatusPill,
} from "@/components/common/ui";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { PayoffChart, type PayoffLegInput } from "@/components/charts/PayoffChart";
import {
  GENERATOR_UNDERLYINGS,
  PRESETS,
  applyPreset,
  explainCandidate,
  fetchCalibration,
  generateStrategies,
  paretoScale,
  popBadgeText,
  runBacktest,
  saveCandidate,
  sendCandidateToPaper,
  shadowWatchCandidate,
  trainCalibration,
  validateGeneratorForm,
  vetoLabel,
  type CalibrationModel,
  type GeneratorBacktest,
  type GeneratorCandidate,
  type GeneratorFormErrors,
  type GeneratorFormState,
  type GeneratorRun,
  type ParetoPointModel,
} from "@/components/tools/generatorData";
import { ApiError, describeApiError, getStoredAccessToken } from "@/lib/api";
import {
  formatInr,
  formatIstDateTime,
  formatNumber,
  formatSignedPnl,
} from "@/lib/format";

/* ------------------------------------------------------------------ helpers */

function Unavailable() {
  return <span className="font-semibold text-warn">Unavailable</span>;
}

function pctText(value: number | null, decimals = 1): React.ReactNode {
  if (value === null) return <Unavailable />;
  return `${formatNumber(value, decimals)}%`;
}

function moneyText(value: number | null, signed = false): React.ReactNode {
  if (value === null) return <Unavailable />;
  return formatInr(value, 0, { signed });
}

function humanise(code: string | null): string {
  if (!code) return "Unavailable";
  return code.replaceAll("_", " ").toLowerCase().replace(/\b\w/g, (c) => c.toUpperCase());
}

/* ------------------------------------------------------------ Pareto scatter */

function ParetoScatter({
  points,
  candidates,
}: {
  points: ParetoPointModel[];
  candidates: GeneratorCandidate[];
}) {
  const wrapRef = useRef<HTMLDivElement>(null);
  const [wrapWidth, setWrapWidth] = useState(560);

  useEffect(() => {
    const el = wrapRef.current;
    if (!el || typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver((entries) => {
      const wdt = entries[0]?.contentRect.width;
      if (wdt && wdt > 0) setWrapWidth(wdt);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  const scale = useMemo(() => paretoScale(points), [points]);
  const byId = useMemo(
    () => new Map(candidates.map((c) => [c.candidateId, c])),
    [candidates]
  );

  const w = 560;
  const h = 320;
  const padL = 56;
  const padR = 16;
  const padT = 18;
  const padB = 44;
  const plotW = w - padL - padR;
  const plotH = h - padT - padB;
  const toX = (plotX: number) => padL + plotX * plotW;
  const toY = (plotY: number) => padT + plotY * plotH;
  const zeroY = toY(1 - (0 - scale.yMin) / Math.max(1e-9, scale.yMax - scale.yMin));

  // Keep effective axis text ≥10px at the rendered width.
  const renderScale = wrapWidth / w;
  const axisFont = Math.min(17, Math.max(10, 10.5 / Math.max(renderScale, 0.25)));

  const actionableCount = points.filter((p) => p.actionable).length;

  return (
    <div ref={wrapRef} className="space-y-2">
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-data text-terminal-secondary">
        <span className="inline-flex items-center gap-1.5">
          <span className="inline-block h-2.5 w-2.5 rounded-full bg-profit-solid" aria-hidden="true" />
          Actionable (filled circle) — {actionableCount}
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span
            className="inline-flex h-2.5 w-2.5 items-center justify-center rounded-full border border-terminal-muted text-terminal-muted"
            aria-hidden="true"
          >
            ×
          </span>
          Not actionable (crossed circle) — {points.length - actionableCount}
        </span>
        <span>Each point is labelled with its candidate rank; hover or focus a point for values.</span>
      </div>
      <svg
        role="img"
        aria-label={`Pareto scatter of ${points.length} candidates: probability of profit rank percent on the horizontal axis, expected value ratio on the vertical axis. ${actionableCount} are actionable.`}
        viewBox={`0 0 ${w} ${h}`}
        className="w-full select-none rounded-md border border-terminal-border bg-terminal-bg"
        style={{ height: "auto", minHeight: 220 }}
      >
        <desc>
          Scatter plot. Horizontal axis: POP rank percent. Vertical axis: EV ratio (expected
          value divided by max loss). Filled circles are actionable candidates; crossed circles
          are not actionable. The same values appear in the candidate cards below.
        </desc>
        {scale.yTicks.map((t) => {
          const y = toY(1 - (t - scale.yMin) / Math.max(1e-9, scale.yMax - scale.yMin));
          return (
            <g key={`y-${t}`}>
              <line x1={padL} y1={y} x2={w - padR} y2={y} className="stroke-terminal-border" strokeWidth={0.75} />
              <text x={padL - 5} y={y + 3} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
                {formatNumber(t, 2)}
              </text>
            </g>
          );
        })}
        {scale.xTicks.map((t) => {
          const x = toX((t - scale.xMin) / Math.max(1e-9, scale.xMax - scale.xMin));
          return (
            <g key={`x-${t}`}>
              <line x1={x} y1={padT} x2={x} y2={padT + plotH} className="stroke-terminal-border" strokeWidth={0.5} />
              <text x={x} y={padT + plotH + axisFont + 4} textAnchor="middle" fontSize={axisFont} className="fill-terminal-muted font-mono">
                {formatNumber(t, 0)}%
              </text>
            </g>
          );
        })}
        <line x1={padL} y1={zeroY} x2={w - padR} y2={zeroY} className="stroke-terminal-muted" strokeWidth={1.25} />
        <text x={w - padR} y={zeroY - 4} textAnchor="end" fontSize={axisFont} className="fill-terminal-muted font-mono">
          EV ratio 0
        </text>
        <text
          x={padL + plotW / 2}
          y={h - 4}
          textAnchor="middle"
          fontSize={axisFont}
          className="fill-terminal-text font-mono font-semibold"
        >
          POP rank %
        </text>
        <text
          x={14}
          y={padT + plotH / 2}
          textAnchor="middle"
          fontSize={axisFont}
          className="fill-terminal-text font-mono font-semibold"
          transform={`rotate(-90 14 ${padT + plotH / 2})`}
        >
          EV ratio
        </text>
        {points.map((p) => {
          const plot = scale.toPlot(p);
          const cx = toX(plot.x);
          const cy = toY(plot.y);
          const cand = byId.get(p.candidateId);
          const rankLabel = cand?.rank !== null && cand?.rank !== undefined ? `#${cand.rank}` : "";
          const title = `${cand ? cand.label : "Candidate"}${rankLabel ? ` (${rankLabel})` : ""}: POP rank ${formatNumber(p.popRankPct, 1)}%, EV ratio ${formatNumber(p.evRatio, 3)}, ${p.actionable ? "actionable" : "not actionable"}`;
          return (
            <g key={p.candidateId || `${p.popRankPct}-${p.evRatio}`}>
              <circle
                cx={cx}
                cy={cy}
                r={7}
                tabIndex={0}
                role="img"
                aria-label={title}
                className={
                  p.actionable
                    ? "fill-profit stroke-terminal-panel focus:outline-none"
                    : "fill-terminal-surface stroke-terminal-muted focus:outline-none"
                }
                strokeWidth={1.5}
              >
                <title>{title}</title>
              </circle>
              {!p.actionable && (
                <g aria-hidden="true" className="stroke-terminal-muted" strokeWidth={1.5}>
                  <line x1={cx - 4} y1={cy - 4} x2={cx + 4} y2={cy + 4} />
                  <line x1={cx - 4} y1={cy + 4} x2={cx + 4} y2={cy - 4} />
                </g>
              )}
              {rankLabel && (
                <text
                  x={cx + 10}
                  y={cy + 3}
                  fontSize={axisFont}
                  className="fill-terminal-text font-mono font-semibold"
                  aria-hidden="true"
                >
                  {rankLabel}
                </text>
              )}
            </g>
          );
        })}
      </svg>
    </div>
  );
}

/* --------------------------------------------------------- candidate card */

const SPOT_SHOCKS = [-3, -2, -1, 0, 1, 2, 3];
const IV_SHOCKS = [-3, 0, 3];

function deterministicSummary(c: GeneratorCandidate): string {
  const parts: string[] = [`${c.label} (${humanise(c.family)}, ${humanise(c.direction)}).`];
  if (c.pop.popRankPct !== null) {
    parts.push(`Rank POP ${formatNumber(c.pop.popRankPct, 1)}%.`);
  }
  if (c.ev.evPerLotInr !== null) {
    parts.push(`Expected value ${formatInr(c.ev.evPerLotInr, 0, { signed: true })} per lot after charges and slippage.`);
  }
  if (c.sizing.maxLossTotalInr !== null) {
    parts.push(`Maximum loss ${formatInr(c.sizing.maxLossTotalInr, 0)} total.`);
  }
  if (!c.actionable && c.vetoReasons.length > 0) {
    parts.push(`Not actionable: ${c.vetoReasons.map(vetoLabel).join("; ")}.`);
  }
  return parts.join(" ");
}

interface CandidateActions {
  onSendToPaper: (c: GeneratorCandidate) => void;
  onSave: (c: GeneratorCandidate) => void;
  onShadowWatch: (c: GeneratorCandidate) => void;
  onExplain: (c: GeneratorCandidate) => void;
  busyKey: string | null;
  proposalByCandidate: Record<string, string | null>;
  savedIds: Record<string, boolean>;
  shadowIds: Record<string, boolean>;
}

function CandidateCard({
  candidate: c,
  run,
  actions,
  isNearest,
}: {
  candidate: GeneratorCandidate;
  run: GeneratorRun;
  actions: CandidateActions;
  isNearest: boolean;
}) {
  const greyed = !c.actionable;
  const sendReasonId = `send-reason-${c.candidateId}`;
  const payoffLegs: PayoffLegInput[] = c.legs
    .filter((l) => l.strike !== null && l.entryPrice !== null)
    .map((l) => ({
      option_type: l.optionType,
      side: l.side,
      strike_price: l.strike as number,
      entry_price: l.entryPrice as number,
      lot_size: Math.max(1, (l.lotSize ?? 1) * (l.ratio ?? 1)),
      iv_pct: l.ivPct,
      expiry_date: run.expiryDate,
    }));

  const evTotal =
    c.ev.evPerLotInr !== null && c.sizing.lots !== null
      ? c.ev.evPerLotInr * c.sizing.lots
      : null;
  const costsPerLot =
    c.ev.chargesPerLotInr !== null || c.ev.slippagePerLotInr !== null
      ? (c.ev.chargesPerLotInr ?? 0) + (c.ev.slippagePerLotInr ?? 0)
      : null;
  const marginTotal =
    c.sizing.marginEstimatePerLotInr !== null && c.sizing.lots !== null
      ? c.sizing.marginEstimatePerLotInr * c.sizing.lots
      : null;

  const scenarioLookup = new Map<string, number | null>();
  for (const s of c.scenarios) {
    scenarioLookup.set(`${s.spotShockPct}|${s.ivShockPts}`, s.pnlInr);
  }

  const explanationSummary = c.explanation?.summary ?? deterministicSummary(c);
  const grounding =
    c.explanation?.groundingStatus ?? c.explanation?.status ?? null;

  const busy = (kind: string) => actions.busyKey === `${c.candidateId}:${kind}`;

  return (
    <article
      aria-label={`Candidate ${c.rank !== null ? `#${c.rank} ` : ""}${c.label}`}
      className={`terminal-card p-4 space-y-3 ${greyed ? "opacity-75" : ""}`}
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h3 className="text-sm font-semibold text-terminal-text">
            {c.rank !== null ? `#${c.rank} · ` : ""}
            {c.label}
          </h3>
          <p className="text-data font-mono text-terminal-muted">
            {c.catalogCode} · {humanise(c.family)} · {humanise(c.direction)}
            {c.score !== null ? ` · score ${formatNumber(c.score, 1)}/100` : ""}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {isNearest && <StatusPill tone="info">Nearest to your constraints</StatusPill>}
          {c.actionable ? (
            <StatusPill tone="profit">Actionable</StatusPill>
          ) : (
            <StatusPill tone="warn">Not actionable</StatusPill>
          )}
          {c.actionStatus !== "NONE" && (
            <StatusPill tone="neutral">{humanise(c.actionStatus)}</StatusPill>
          )}
        </div>
      </div>

      {greyed && (
        <div className="rounded border border-warn-border bg-warn-bg px-2.5 py-1.5 text-data text-warn">
          <span className="font-semibold">Why this is greyed out: </span>
          {c.vetoReasons.length > 0 ? (
            <ul className="mt-1 list-disc space-y-0.5 pl-4">
              {c.vetoReasons.map((code) => (
                <li key={code}>{vetoLabel(code)}</li>
              ))}
            </ul>
          ) : c.sizing.capitalFeasible === false ? (
            <span>{vetoLabel("CAPITAL_INFEASIBLE")}</span>
          ) : (
            <span>It does not meet every constraint and risk gate for this run.</span>
          )}
        </div>
      )}

      <div className="grid grid-cols-1 gap-3 lg:grid-cols-3">
        {/* POP block */}
        <section aria-label="Probability of profit" className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Probability of profit
          </h4>
          <div className="text-2xl font-bold tabular-nums text-terminal-text">
            {pctText(c.pop.popRankPct)}
            <span className="ml-2 align-middle text-data font-medium text-terminal-muted">
              rank POP (conservative)
            </span>
          </div>
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-data tabular-nums">
            <div>
              <dt className="text-terminal-muted">Risk-neutral POP</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.pop.popRnPct)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Physical POP</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.pop.popPhysicalPct)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Calibrated POP</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.pop.popCalibratedPct)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Managed-exit POP</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.pop.managedPopPct)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Monte Carlo check</dt>
              <dd className="font-semibold text-terminal-text">
                {c.pop.mcPopPct === null ? (
                  <Unavailable />
                ) : (
                  <>
                    {pctText(c.pop.mcPopPct)}
                    {c.pop.mcAgreementPp !== null
                      ? ` (Δ ${formatNumber(c.pop.mcAgreementPp, 2)} pp)`
                      : ""}
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Stability (±0.5% spot)</dt>
              <dd className="font-semibold text-terminal-text">
                {c.pop.stabilityPp === null ? (
                  <Unavailable />
                ) : (
                  `max Δ ${formatNumber(c.pop.stabilityPp, 2)} pp`
                )}
              </dd>
            </div>
            <div className="col-span-2">
              <dt className="text-terminal-muted">IV sensitivity</dt>
              <dd className="font-semibold text-terminal-text">
                IV +2 pts: {pctText(c.pop.popIvPlus2Pct)} · IV −2 pts: {pctText(c.pop.popIvMinus2Pct)}
              </dd>
            </div>
            {c.pop.densityMethod && (
              <div className="col-span-2">
                <dt className="text-terminal-muted">Density method</dt>
                <dd className="font-semibold text-terminal-text">{humanise(c.pop.densityMethod)}</dd>
              </div>
            )}
          </dl>
          {c.pop.warnings.length > 0 && (
            <ul className="list-disc space-y-0.5 pl-4 text-data text-warn">
              {c.pop.warnings.map((wcode) => (
                <li key={wcode}>{humanise(wcode)}</li>
              ))}
            </ul>
          )}
        </section>

        {/* EV block */}
        <section aria-label="Expected value" className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Expected value (after costs)
          </h4>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-lg font-bold tabular-nums text-terminal-text">
              {moneyText(c.ev.evPerLotInr, true)}
              <span className="ml-1 text-data font-medium text-terminal-muted">per lot</span>
            </span>
            {c.ev.gatePassed === null ? (
              <StatusPill tone="warn">EV gate: Unavailable</StatusPill>
            ) : c.ev.gatePassed ? (
              <StatusPill tone="profit">EV gate: PASS</StatusPill>
            ) : (
              <StatusPill tone="loss">EV gate: FAIL</StatusPill>
            )}
          </div>
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-data tabular-nums">
            <div>
              <dt className="text-terminal-muted">EV total (sized)</dt>
              <dd className="font-semibold text-terminal-text">{moneyText(evTotal, true)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">EV ratio vs required</dt>
              <dd className="font-semibold text-terminal-text">
                {c.ev.evRatio === null ? (
                  <Unavailable />
                ) : (
                  <>
                    {formatNumber(c.ev.evRatio, 3)}
                    {c.ev.evRatioRequired !== null
                      ? ` / ${formatNumber(c.ev.evRatioRequired, 3)} required`
                      : ""}
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Charges + slippage / lot</dt>
              <dd className="font-semibold text-terminal-text">
                {costsPerLot === null ? (
                  <Unavailable />
                ) : (
                  <>
                    {formatInr(costsPerLot, 0)}
                    <span className="block text-terminal-muted">
                      charges {moneyText(c.ev.chargesPerLotInr)} · slippage {moneyText(c.ev.slippagePerLotInr)}
                    </span>
                  </>
                )}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Expiry EV / lot</dt>
              <dd className="font-semibold text-terminal-text">{moneyText(c.ev.expiryEvInr, true)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Take-profit hit chance</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.ev.tpHitPct)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Stop-loss hit chance</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.ev.slHitPct)}</dd>
            </div>
          </dl>
        </section>

        {/* Payoff / sizing block */}
        <section aria-label="Payoff and sizing" className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Payoff &amp; sizing
          </h4>
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-data tabular-nums">
            <div>
              <dt className="text-terminal-muted">Max loss / lot</dt>
              <dd className="font-semibold text-loss">{moneyText(c.payoff.maxLossPerLotInr)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Max profit / lot</dt>
              <dd className="font-semibold text-profit">{moneyText(c.payoff.maxProfitPerLotInr)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Max loss total</dt>
              <dd className="font-semibold text-loss">
                {moneyText(c.sizing.maxLossTotalInr)}
                {c.sizing.lossPctOfCapital !== null
                  ? ` (${formatNumber(c.sizing.lossPctOfCapital, 2)}% of capital)`
                  : ""}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Max profit total</dt>
              <dd className="font-semibold text-profit">
                {moneyText(c.sizing.maxProfitTotalInr)}
                {c.sizing.profitPctOfCapital !== null
                  ? ` (${formatNumber(c.sizing.profitPctOfCapital, 2)}% of capital)`
                  : ""}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Lots sized</dt>
              <dd className="font-semibold text-terminal-text">
                {c.sizing.lots === null ? <Unavailable /> : formatNumber(c.sizing.lots, 0)}
                {c.sizing.capitalFeasible === false ? " (capital infeasible)" : ""}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Reward : risk</dt>
              <dd className="font-semibold text-terminal-text">
                {c.payoff.rewardToRisk === null ? (
                  <Unavailable />
                ) : (
                  `${formatNumber(c.payoff.rewardToRisk, 2)} : 1`
                )}
              </dd>
            </div>
            <div className="col-span-2">
              <dt className="text-terminal-muted">Breakevens</dt>
              <dd className="font-semibold text-terminal-text">
                {c.payoff.breakevens.length > 0
                  ? c.payoff.breakevens.map((b) => formatNumber(b, 2)).join(" · ")
                  : "Unavailable"}
              </dd>
            </div>
            <div className="col-span-2">
              <dt className="text-terminal-muted">Net premium / lot</dt>
              <dd className="font-semibold text-terminal-text">
                {c.payoff.netDebitCreditInr === null ? (
                  <Unavailable />
                ) : c.payoff.netDebitCreditInr >= 0 ? (
                  `Net debit ${formatInr(c.payoff.netDebitCreditInr, 0)}`
                ) : (
                  `Net credit ${formatInr(Math.abs(c.payoff.netDebitCreditInr), 0)}`
                )}
              </dd>
            </div>
            <div className="col-span-2">
              <dt className="text-terminal-muted">Margin</dt>
              <dd className="font-semibold text-terminal-text">
                {c.sizing.marginEstimatePerLotInr === null ? (
                  <Unavailable />
                ) : (
                  <>
                    {formatInr(c.sizing.marginEstimatePerLotInr, 0)} / lot
                    {marginTotal !== null ? ` · ${formatInr(marginTotal, 0)} total` : ""}
                    <span className="block text-terminal-muted">
                      {c.sizing.marginIsEstimated === false
                        ? "broker margin"
                        : "estimate — broker confirms at proposal"}
                    </span>
                  </>
                )}
              </dd>
            </div>
          </dl>
        </section>
      </div>

      {/* Legs */}
      <div className="space-y-1.5">
        <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">Legs</h4>
        {c.legs.length === 0 ? (
          <p className="text-xs text-terminal-muted">Leg details unavailable for this candidate.</p>
        ) : (
          <Table
            caption={`Legs for ${c.label}: symbol, side, strike, ratio, entry price and implied volatility.`}
            className="min-w-[560px]"
          >
            <TableHead>
              <Tr>
                <Th scope="col">Symbol</Th>
                <Th scope="col">Side</Th>
                <Th scope="col">Type</Th>
                <Th scope="col">Strike</Th>
                <Th scope="col">Ratio</Th>
                <Th scope="col">Entry price</Th>
                <Th scope="col">IV</Th>
              </Tr>
            </TableHead>
            <tbody className="divide-y divide-terminal-border">
              {c.legs.map((leg, i) => (
                <Tr key={`${leg.tradingSymbol}-${i}`}>
                  <Th scope="row" className="font-medium text-terminal-text">
                    {leg.tradingSymbol}
                  </Th>
                  <Td>
                    <StatusPill tone={leg.side.toUpperCase() === "BUY" ? "profit" : "loss"}>
                      {leg.side.toUpperCase()}
                    </StatusPill>
                  </Td>
                  <Td>{leg.optionType}</Td>
                  <Td className="tabular-nums">
                    {leg.strike === null ? <Unavailable /> : formatNumber(leg.strike, 0)}
                  </Td>
                  <Td className="tabular-nums">
                    {leg.ratio === null ? <Unavailable /> : formatNumber(leg.ratio, 0)}
                  </Td>
                  <Td className="tabular-nums">{moneyText(leg.entryPrice)}</Td>
                  <Td className="tabular-nums">{pctText(leg.ivPct)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </div>

      {/* Payoff chart */}
      {payoffLegs.length > 0 && (
        <PayoffChart
          legs={payoffLegs}
          spotPrice={run.chain.spotPrice ?? undefined}
          breakevens={c.payoff.breakevens}
          height={150}
        />
      )}

      <div className="grid grid-cols-1 gap-3 lg:grid-cols-2">
        {/* Scenario heatmap */}
        <section aria-label="Scenario heatmap" className="space-y-1.5">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Scenario P&amp;L per lot (T+0 reprice)
          </h4>
          {c.scenarios.length === 0 ? (
            <p className="text-xs text-terminal-muted">Scenario table unavailable for this candidate.</p>
          ) : (
            <Table
              caption={`Scenario profit and loss per lot for ${c.label} across spot shocks from minus 3 to plus 3 percent and IV shocks of minus 3, 0 and plus 3 points.`}
              className="min-w-[420px]"
            >
              <TableHead>
                <Tr>
                  <Th scope="col">Spot shock ↓ · IV shock →</Th>
                  {IV_SHOCKS.map((iv) => (
                    <Th key={iv} scope="col">
                      IV {iv > 0 ? `+${iv}` : iv} pts
                    </Th>
                  ))}
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {SPOT_SHOCKS.map((spotShock) => (
                  <Tr key={spotShock}>
                    <Th scope="row" className="font-medium text-terminal-text">
                      Spot {spotShock > 0 ? `+${spotShock}` : spotShock}%
                    </Th>
                    {IV_SHOCKS.map((iv) => {
                      const v = scenarioLookup.get(`${spotShock}|${iv}`) ?? null;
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
                          {v === null ? "Unavailable" : formatSignedPnl(v, 0)}
                        </Td>
                      );
                    })}
                  </Tr>
                ))}
              </tbody>
            </Table>
          )}
        </section>

        {/* Greeks */}
        <section aria-label="Greeks" className="space-y-1.5">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Greeks per lot — now vs target
            {c.greeks?.targetDate ? ` (${c.greeks.targetDate})` : ""}
          </h4>
          {!c.greeks ? (
            <p className="text-xs text-terminal-muted">Greeks unavailable for this candidate.</p>
          ) : (
            <Table
              caption={`Greeks for ${c.label} now and at the target date: delta, gamma, theta per day and vega per one percent IV move.`}
              className="min-w-[360px]"
            >
              <TableHead>
                <Tr>
                  <Th scope="col">Greek</Th>
                  <Th scope="col">Now</Th>
                  <Th scope="col">Target</Th>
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
                ).map(([label, now, target, decimals]) => (
                  <Tr key={label}>
                    <Th scope="row" className="font-medium text-terminal-text">
                      {label}
                    </Th>
                    <Td className="tabular-nums">
                      {now === null ? <Unavailable /> : formatNumber(now, decimals)}
                    </Td>
                    <Td className="tabular-nums">
                      {target === null ? <Unavailable /> : formatNumber(target, decimals)}
                    </Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          )}
          {c.greeks?.ivSource && (
            <p className="text-data text-terminal-muted">IV source: {humanise(c.greeks.ivSource)}</p>
          )}
        </section>
      </div>

      {/* Adjustment */}
      {c.adjustment && (
        <section
          aria-label="Adjustment plan"
          className="rounded border border-terminal-border bg-terminal-bg p-3 space-y-1.5"
        >
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Adjustment plan
          </h4>
          <p className="text-data font-semibold text-info">
            Display only — no order is placed
          </p>
          {c.adjustment.triggers.length > 0 ? (
            <ul className="list-disc space-y-0.5 pl-4 text-xs text-terminal-secondary">
              {c.adjustment.triggers.map((t, i) => (
                <li key={i}>
                  Trigger:{" "}
                  {t.spot !== null
                    ? `spot ${formatNumber(t.spot, 0)}`
                    : t.spotShockPct !== null
                      ? `spot ${t.spotShockPct > 0 ? "+" : ""}${formatNumber(t.spotShockPct, 2)}%`
                      : "spot level unavailable"}
                  {t.reason ? ` — ${humanise(t.reason)}` : ""}
                  {t.popPct !== null ? ` · POP there ${formatNumber(t.popPct, 1)}%` : ""}
                  {t.netDelta !== null ? ` · net delta ${formatNumber(t.netDelta, 1)}` : ""}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-terminal-muted">No adjustment trigger inside the scanned ±3% spot range.</p>
          )}
          <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-data tabular-nums sm:grid-cols-4">
            <div>
              <dt className="text-terminal-muted">Primary adjustment</dt>
              <dd className="font-semibold text-terminal-text">
                {c.adjustment.action ? humanise(c.adjustment.action) : <Unavailable />}
              </dd>
            </div>
            <div>
              <dt className="text-terminal-muted">Estimated cost</dt>
              <dd className="font-semibold text-terminal-text">{moneyText(c.adjustment.estCostInr)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">New max loss</dt>
              <dd className="font-semibold text-loss">{moneyText(c.adjustment.newMaxLossInr)}</dd>
            </div>
            <div>
              <dt className="text-terminal-muted">New POP</dt>
              <dd className="font-semibold text-terminal-text">{pctText(c.adjustment.newPopPct)}</dd>
            </div>
          </dl>
          {c.adjustment.note && <p className="text-data text-terminal-muted">{c.adjustment.note}</p>}
        </section>
      )}

      {/* Portfolio impact */}
      {c.portfolioImpact && (
        <p className="text-xs text-terminal-secondary">
          <span className="font-semibold text-terminal-text">Portfolio impact: </span>
          {c.portfolioImpact.heatBeforePct !== null || c.portfolioImpact.heatAfterPct !== null
            ? `open risk heat ${pctText(c.portfolioImpact.heatBeforePct)} → ${pctText(c.portfolioImpact.heatAfterPct)} of capital`
            : "heat change unavailable"}
          {c.portfolioImpact.sameDirectionOpen
            ? " · an open position already leans the same way"
            : ""}
          {c.portfolioImpact.scorePenalty !== null && c.portfolioImpact.scorePenalty !== 0
            ? ` · score penalty ${formatNumber(c.portfolioImpact.scorePenalty, 0)}`
            : ""}
          {c.portfolioImpact.note ? ` · ${c.portfolioImpact.note}` : ""}
        </p>
      )}

      {/* Constraint results */}
      {c.constraintResults.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {c.constraintResults.map((r) => (
            <StatusPill key={r.name} tone={r.passed === null ? "warn" : r.passed ? "profit" : "loss"}>
              {humanise(r.name)}: {r.passed === null ? "unknown" : r.passed ? "pass" : "fail"}
              {r.actual !== null ? ` (${r.actual}${r.required !== null ? ` vs ${r.required}` : ""})` : ""}
            </StatusPill>
          ))}
        </div>
      )}

      {/* Explanation */}
      <section aria-label="Explanation" className="space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          <h4 className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
            Explanation
          </h4>
          {grounding && (
            <StatusPill tone={grounding.toUpperCase().includes("SUPPRESSED") ? "warn" : "info"}>
              {humanise(grounding)}
            </StatusPill>
          )}
          <Button
            variant="outline"
            busy={busy("explain")}
            busyLabel="Explaining…"
            onClick={() => actions.onExplain(c)}
          >
            Explain
          </Button>
        </div>
        <p className="text-xs text-terminal-secondary">{explanationSummary}</p>
        {c.explanation && c.explanation.observations.length > 0 && (
          <ul className="list-disc space-y-0.5 pl-4 text-xs text-terminal-secondary">
            {c.explanation.observations.map((o, i) => (
              <li key={i}>{o}</li>
            ))}
          </ul>
        )}
        {c.explanation && c.explanation.risks.length > 0 && (
          <ul className="list-disc space-y-0.5 pl-4 text-xs text-warn">
            {c.explanation.risks.map((r, i) => (
              <li key={i}>Risk: {r}</li>
            ))}
          </ul>
        )}
      </section>

      {/* Actions */}
      <div className="space-y-1.5 border-t border-terminal-border pt-3">
        <div className="flex flex-wrap items-center gap-2">
          <Button
            variant="primary"
            busy={busy("paper")}
            busyLabel="Sending…"
            disabled={greyed || busy("paper")}
            aria-disabled={greyed || undefined}
            aria-describedby={greyed ? sendReasonId : undefined}
            onClick={() => actions.onSendToPaper(c)}
          >
            Send to Paper
          </Button>
          <Button
            variant="outline"
            busy={busy("save")}
            busyLabel="Saving…"
            disabled={busy("save") || actions.savedIds[c.candidateId]}
            onClick={() => actions.onSave(c)}
          >
            {actions.savedIds[c.candidateId] || c.actionStatus === "SAVED" ? "Saved" : "Save"}
          </Button>
          <Button
            variant="outline"
            busy={busy("shadow")}
            busyLabel="Queueing…"
            disabled={greyed || busy("shadow") || actions.shadowIds[c.candidateId]}
            aria-disabled={greyed || undefined}
            aria-describedby={greyed ? sendReasonId : undefined}
            onClick={() => actions.onShadowWatch(c)}
          >
            {actions.shadowIds[c.candidateId] || c.actionStatus === "SHADOW_WATCH"
              ? "Shadow watching"
              : "Shadow Watch"}
          </Button>
          {actions.proposalByCandidate[c.candidateId] && (
            <Link
              href="/approvals"
              className="inline-flex min-h-[40px] items-center rounded-md border border-terminal-border-strong bg-terminal-panel px-3 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              View proposal in Approvals
            </Link>
          )}
        </div>
        {greyed && (
          <p id={sendReasonId} className="text-data text-warn">
            Send to Paper and Shadow Watch are disabled because this candidate is not actionable
            {c.vetoReasons.length > 0
              ? `: ${c.vetoReasons.map(vetoLabel).join("; ")}`
              : " for this run"}
            . Save and Explain still work.
          </p>
        )}
      </div>
    </article>
  );
}

/* --------------------------------------------------------------------- page */

const DEFAULT_FORM: GeneratorFormState = {
  popTargetPct: 50,
  profitTargetPct: "",
  maxLossPct: "",
  capitalInr: "",
  underlying: "NIFTY",
  source: "LIVE",
  presetCode: null,
};

export default function StrategyGeneratorPage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(null);
  const authed = authenticated === true;

  const [form, setForm] = useState<GeneratorFormState>(DEFAULT_FORM);
  const [formErrors, setFormErrors] = useState<GeneratorFormErrors>({});

  const [run, setRun] = useState<GeneratorRun | null>(null);
  const [generating, setGenerating] = useState(false);
  const [runError, setRunError] = useState<string | null>(null);
  const [staleChain, setStaleChain] = useState<{ message: string; snapshotTs: string | null } | null>(null);
  const [showAll, setShowAll] = useState(false);

  const [calibration, setCalibration] = useState<CalibrationModel | null>(null);
  const [calibrationError, setCalibrationError] = useState<string | null>(null);
  const [calibrationLoading, setCalibrationLoading] = useState(false);
  const [training, setTraining] = useState(false);
  const [calibrationNotice, setCalibrationNotice] = useState<string | null>(null);

  const [btStart, setBtStart] = useState("");
  const [btEnd, setBtEnd] = useState("");
  const [btError, setBtError] = useState<string | null>(null);
  const [backtest, setBacktest] = useState<GeneratorBacktest | null>(null);
  const [backtestBusy, setBacktestBusy] = useState(false);

  const [confirmPaper, setConfirmPaper] = useState<GeneratorCandidate | null>(null);
  const [confirmShadow, setConfirmShadow] = useState<GeneratorCandidate | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [proposalByCandidate, setProposalByCandidate] = useState<Record<string, string | null>>({});
  const [savedIds, setSavedIds] = useState<Record<string, boolean>>({});
  const [shadowIds, setShadowIds] = useState<Record<string, boolean>>({});
  const [actionNotice, setActionNotice] = useState<{ tone: "success" | "error" | "info"; message: string; proposalId?: string | null } | null>(null);

  useEffect(() => {
    setAuthenticated(Boolean(getStoredAccessToken()));
  }, []);

  const loadCalibration = useCallback(async () => {
    setCalibrationLoading(true);
    try {
      const data = await fetchCalibration();
      setCalibration(data);
      setCalibrationError(null);
    } catch (e) {
      setCalibrationError(describeApiError(e, "Calibration status could not be loaded.").message);
    } finally {
      setCalibrationLoading(false);
    }
  }, []);

  useEffect(() => {
    if (authed) void loadCalibration();
  }, [authed, loadCalibration]);

  async function handleTrainCalibration() {
    setTraining(true);
    setCalibrationNotice(null);
    try {
      const data = await trainCalibration();
      setCalibration(data);
      setCalibrationNotice(
        data.trained === false || data.status.toUpperCase().includes("UNCALIBRATED")
          ? `Calibration not trained yet: ${data.message ?? "fewer than 30 settled candidates in any POP bucket, so POP stays uncalibrated rather than fitting noise."}`
          : `Calibration trained: ${popBadgeText(data)}`
      );
    } catch (e) {
      setCalibrationNotice(describeApiError(e, "Calibration training failed.").message);
    } finally {
      setTraining(false);
    }
  }

  async function handleGenerate() {
    const errors = validateGeneratorForm(form);
    setFormErrors(errors);
    if (Object.keys(errors).length > 0) return;
    setGenerating(true);
    setRunError(null);
    setStaleChain(null);
    setActionNotice(null);
    try {
      const data = await generateStrategies(form);
      setRun(data);
      setCalibration(data.calibration);
      setShowAll(false);
    } catch (e) {
      if (e instanceof ApiError && e.code === "STALE_CHAIN") {
        const isoMatch = `${e.message} ${e.details}`.match(
          /\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(\.\d+)?(Z|[+-]\d{2}:?\d{2})?/
        );
        setStaleChain({
          message: e.message,
          snapshotTs: isoMatch ? isoMatch[0] : null,
        });
      } else {
        setRunError(describeApiError(e, "Generation failed. Please try again.").message);
      }
    } finally {
      setGenerating(false);
    }
  }

  async function handleBacktest() {
    setBtError(null);
    if (!btStart || !btEnd) {
      setBtError("Choose both a start date and an end date for the backtest.");
      return;
    }
    if (btStart > btEnd) {
      setBtError("The start date must be on or before the end date.");
      return;
    }
    const errors = validateGeneratorForm(form);
    if (Object.keys(errors).length > 0) {
      setFormErrors(errors);
      setBtError("Fix the generator constraints above before running the backtest.");
      return;
    }
    setBacktestBusy(true);
    try {
      const data = await runBacktest({
        underlying: form.underlying,
        startDate: btStart,
        endDate: btEnd,
        popTargetPct: form.popTargetPct,
        profitTargetPct: form.profitTargetPct.trim() === "" ? undefined : Number(form.profitTargetPct),
        maxLossPct: form.maxLossPct.trim() === "" ? undefined : Number(form.maxLossPct),
        capitalInr: form.capitalInr.trim() === "" ? undefined : Number(form.capitalInr.replaceAll(",", "")),
      });
      setBacktest(data);
    } catch (e) {
      setBtError(describeApiError(e, "The backtest failed. Please try again.").message);
    } finally {
      setBacktestBusy(false);
    }
  }

  const candidateActions: CandidateActions = {
    busyKey,
    proposalByCandidate,
    savedIds,
    shadowIds,
    onSendToPaper: (c) => setConfirmPaper(c),
    onShadowWatch: (c) => setConfirmShadow(c),
    onSave: (c) => {
      void (async () => {
        setBusyKey(`${c.candidateId}:save`);
        try {
          await saveCandidate(c.candidateId);
          setSavedIds((prev) => ({ ...prev, [c.candidateId]: true }));
          setActionNotice({ tone: "success", message: `Saved “${c.label}” to your saved generator candidates.` });
        } catch (e) {
          setActionNotice({ tone: "error", message: describeApiError(e, "The candidate could not be saved.").message });
        } finally {
          setBusyKey(null);
        }
      })();
    },
    onExplain: (c) => {
      void (async () => {
        setBusyKey(`${c.candidateId}:explain`);
        try {
          const explanation = await explainCandidate(c.candidateId);
          setRun((prev) =>
            prev
              ? {
                  ...prev,
                  candidates: prev.candidates.map((cand) =>
                    cand.candidateId === c.candidateId ? { ...cand, explanation } : cand
                  ),
                }
              : prev
          );
          setActionNotice({ tone: "info", message: `Explanation updated for “${c.label}”.` });
        } catch (e) {
          setActionNotice({ tone: "error", message: describeApiError(e, "The explanation could not be generated.").message });
        } finally {
          setBusyKey(null);
        }
      })();
    },
  };

  async function executeSendToPaper(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:paper`);
    try {
      const res = await sendCandidateToPaper(c.candidateId);
      setProposalByCandidate((prev) => ({ ...prev, [c.candidateId]: res.proposalId }));
      setConfirmPaper(null);
      setActionNotice({
        tone: "success",
        message: `Proposal created for “${c.label}”${res.proposalId ? ` (proposal ${res.proposalId})` : ""}${res.status ? ` — status ${humanise(res.status)}` : ""}. Review and approve it in Approvals; no order is placed automatically.`,
        proposalId: res.proposalId,
      });
    } catch (e) {
      setConfirmPaper(null);
      setActionNotice({ tone: "error", message: describeApiError(e, "The candidate could not be sent to paper.").message });
    } finally {
      setBusyKey(null);
    }
  }

  async function executeShadowWatch(c: GeneratorCandidate) {
    setBusyKey(`${c.candidateId}:shadow`);
    try {
      await shadowWatchCandidate(c.candidateId);
      setShadowIds((prev) => ({ ...prev, [c.candidateId]: true }));
      setConfirmShadow(null);
      setActionNotice({
        tone: "success",
        message: `“${c.label}” is now shadow-watched: it will be tracked counterfactually for calibration evidence. No order is placed.`,
      });
    } catch (e) {
      setConfirmShadow(null);
      setActionNotice({ tone: "error", message: describeApiError(e, "Shadow watch could not be started.").message });
    } finally {
      setBusyKey(null);
    }
  }

  const visibleCandidates = useMemo(() => {
    if (!run) return [];
    return showAll ? run.candidates : run.candidates.slice(0, 5);
  }, [run, showAll]);

  const nearestCandidate = useMemo(() => {
    if (!run?.feasibility.nearestCandidateId) return null;
    return run.candidates.find((c) => c.candidateId === run.feasibility.nearestCandidateId) ?? null;
  }, [run]);

  const feasible =
    run === null
      ? null
      : run.feasibility.feasible !== null
        ? run.feasibility.feasible
        : (run.actionableCount ?? run.candidates.filter((c) => c.actionable).length) > 0;

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="POP Strategy Generator"
          subtitle="Search defined-risk structures for a probability-of-profit target — every candidate is EV-gated after charges and slippage before it can be acted on."
          badge={<StatusPill tone="paper">PAPER / PROPOSAL ONLY — no order is placed automatically</StatusPill>}
        />

        {authenticated === false && (
          <div className="terminal-card p-4 flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-terminal-secondary max-w-xl">
              Sign in to view POP Strategy Generator. No generator data is shown while signed out.
            </p>
            <Link
              href="/login?next=/strategy-generator"
              className="inline-flex min-h-[40px] items-center gap-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel px-4 py-2 text-xs font-semibold text-terminal-text hover:bg-terminal-surface transition-colors"
            >
              <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
              Sign in to view POP Strategy Generator
            </Link>
          </div>
        )}

        {authed && (
          <>
            {/* Controls */}
            <section aria-label="Generator controls" className="terminal-card p-4 space-y-4">
              <SectionHeader
                title="Constraints"
                actions={
                  <span className="flex flex-wrap gap-1.5" role="group" aria-label="Presets">
                    {PRESETS.map((preset) => (
                      <Button
                        key={preset.code}
                        variant="outline"
                        pressed={form.presetCode === preset.code}
                        title={preset.description}
                        onClick={() => {
                          setForm((prev) => applyPreset(prev, preset));
                          setFormErrors({});
                        }}
                      >
                        {preset.label}
                      </Button>
                    ))}
                  </span>
                }
              />
              {form.presetCode && (
                <p className="text-data text-terminal-muted">
                  Preset applied:{" "}
                  {PRESETS.find((p) => p.code === form.presetCode)?.description}. Edit any field
                  to override it.
                </p>
              )}

              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <div className="space-y-1.5">
                  <label htmlFor="pop-target" className="flex items-baseline justify-between text-xs font-medium text-terminal-text">
                    <span>POP target (minimum probability of profit)</span>
                    <output htmlFor="pop-target" className="text-base font-bold tabular-nums text-info">
                      {formatNumber(form.popTargetPct, 0)}%
                    </output>
                  </label>
                  <input
                    id="pop-target"
                    type="range"
                    min={5}
                    max={95}
                    step={1}
                    value={form.popTargetPct}
                    aria-describedby={formErrors.popTargetPct ? "pop-target-error" : "pop-target-hint"}
                    aria-invalid={formErrors.popTargetPct ? true : undefined}
                    onChange={(e) =>
                      setForm((prev) => ({ ...prev, popTargetPct: Number(e.target.value), presetCode: prev.presetCode }))
                    }
                    className="w-full min-h-[40px] accent-[var(--info-solid)]"
                  />
                  <p id="pop-target-hint" className="text-data text-terminal-muted">
                    Candidates must reach this rank POP (the conservative of risk-neutral and
                    physical POP) to be actionable.
                  </p>
                  {formErrors.popTargetPct && (
                    <p id="pop-target-error" role="alert" className="text-data font-semibold text-loss">
                      {formErrors.popTargetPct}
                    </p>
                  )}
                </div>

                <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
                  <div className="space-y-1">
                    <label htmlFor="profit-target" className="block text-xs font-medium text-terminal-text">
                      Profit target % <span className="text-terminal-muted">(optional)</span>
                    </label>
                    <input
                      id="profit-target"
                      type="number"
                      inputMode="decimal"
                      step="0.5"
                      min="0"
                      value={form.profitTargetPct}
                      placeholder="e.g. 8"
                      aria-describedby={formErrors.profitTargetPct ? "profit-target-error" : undefined}
                      aria-invalid={formErrors.profitTargetPct ? true : undefined}
                      onChange={(e) => setForm((prev) => ({ ...prev, profitTargetPct: e.target.value }))}
                      className="terminal-input w-full min-h-[40px]"
                    />
                    {formErrors.profitTargetPct && (
                      <p id="profit-target-error" role="alert" className="text-data font-semibold text-loss">
                        {formErrors.profitTargetPct}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="max-loss" className="block text-xs font-medium text-terminal-text">
                      Max loss % <span className="text-terminal-muted">(optional)</span>
                    </label>
                    <input
                      id="max-loss"
                      type="number"
                      inputMode="decimal"
                      step="0.5"
                      min="0"
                      max="100"
                      value={form.maxLossPct}
                      placeholder="e.g. 3"
                      aria-describedby={formErrors.maxLossPct ? "max-loss-error" : undefined}
                      aria-invalid={formErrors.maxLossPct ? true : undefined}
                      onChange={(e) => setForm((prev) => ({ ...prev, maxLossPct: e.target.value }))}
                      className="terminal-input w-full min-h-[40px]"
                    />
                    {formErrors.maxLossPct && (
                      <p id="max-loss-error" role="alert" className="text-data font-semibold text-loss">
                        {formErrors.maxLossPct}
                      </p>
                    )}
                  </div>
                  <div className="space-y-1">
                    <label htmlFor="capital" className="block text-xs font-medium text-terminal-text">
                      Capital ₹ <span className="text-terminal-muted">(optional)</span>
                    </label>
                    <input
                      id="capital"
                      type="number"
                      inputMode="numeric"
                      step="1000"
                      min="0"
                      value={form.capitalInr}
                      placeholder="Blank = profile capital"
                      aria-describedby={formErrors.capitalInr ? "capital-error" : "capital-hint"}
                      aria-invalid={formErrors.capitalInr ? true : undefined}
                      onChange={(e) => setForm((prev) => ({ ...prev, capitalInr: e.target.value }))}
                      className="terminal-input w-full min-h-[40px]"
                    />
                    <p id="capital-hint" className="text-data text-terminal-muted">
                      Leave blank to use your risk-profile capital.
                    </p>
                    {formErrors.capitalInr && (
                      <p id="capital-error" role="alert" className="text-data font-semibold text-loss">
                        {formErrors.capitalInr}
                      </p>
                    )}
                  </div>
                </div>
              </div>

              <div className="flex flex-wrap items-end gap-3">
                <div className="space-y-1">
                  <label htmlFor="underlying" className="block text-xs font-medium text-terminal-text">
                    Underlying
                  </label>
                  <select
                    id="underlying"
                    value={form.underlying}
                    aria-describedby={formErrors.underlying ? "underlying-error" : undefined}
                    aria-invalid={formErrors.underlying ? true : undefined}
                    onChange={(e) => setForm((prev) => ({ ...prev, underlying: e.target.value }))}
                    className="terminal-input min-h-[40px]"
                  >
                    {GENERATOR_UNDERLYINGS.map((u) => (
                      <option key={u} value={u}>
                        {u}
                      </option>
                    ))}
                  </select>
                  {formErrors.underlying && (
                    <p id="underlying-error" role="alert" className="text-data font-semibold text-loss">
                      {formErrors.underlying}
                    </p>
                  )}
                </div>

                <fieldset className="space-y-1">
                  <legend className="text-xs font-medium text-terminal-text">Chain source</legend>
                  <div className="flex gap-3">
                    {(["LIVE", "RECORDED"] as const).map((src) => (
                      <label key={src} className="flex min-h-[40px] cursor-pointer items-center gap-1.5 text-xs text-terminal-secondary">
                        <input
                          type="radio"
                          name="chain-source"
                          value={src}
                          checked={form.source === src}
                          onChange={() => setForm((prev) => ({ ...prev, source: src }))}
                          className="h-4 w-4"
                        />
                        {src === "LIVE" ? "Live chain" : "Recorded snapshot"}
                      </label>
                    ))}
                  </div>
                  {formErrors.source && (
                    <p role="alert" className="text-data font-semibold text-loss">
                      {formErrors.source}
                    </p>
                  )}
                </fieldset>

                <Button
                  variant="primary"
                  busy={generating}
                  busyLabel="Generating…"
                  onClick={() => void handleGenerate()}
                >
                  <Target className="w-3.5 h-3.5" aria-hidden="true" />
                  Generate strategies
                </Button>
              </div>
              <p className="text-data text-terminal-muted">
                Generation evaluates defined-risk structures only. A candidate is actionable only
                when it meets your constraints and passes the EV gate after charges and slippage —
                a high POP alone is never enough.
              </p>
            </section>

            {/* Calibration panel */}
            <section aria-label="POP calibration" className="terminal-card p-4 space-y-3">
              <SectionHeader
                title="POP calibration"
                actions={
                  <span className="flex flex-wrap gap-1.5">
                    <Button variant="outline" busy={calibrationLoading} onClick={() => void loadCalibration()}>
                      <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
                      Refresh
                    </Button>
                    <Button variant="outline" busy={training} busyLabel="Training…" onClick={() => void handleTrainCalibration()}>
                      Train calibration
                    </Button>
                  </span>
                }
              />
              {calibrationLoading && !calibration ? (
                <SkeletonRows rows={2} />
              ) : calibrationError && !calibration ? (
                <PanelError message={calibrationError} onRetry={() => void loadCalibration()} />
              ) : calibration ? (
                <div className="space-y-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <StatusPill
                      tone={
                        calibration.status.toUpperCase().includes("CALIBRATED") &&
                        !calibration.status.toUpperCase().includes("UNCALIBRATED")
                          ? "profit"
                          : "warn"
                      }
                    >
                      {popBadgeText(calibration)}
                    </StatusPill>
                    {calibration.method && (
                      <span className="text-data text-terminal-muted">
                        Method: {humanise(calibration.method)}
                        {calibration.trainedAt
                          ? ` · trained ${formatIstDateTime(calibration.trainedAt)}`
                          : ""}
                      </span>
                    )}
                  </div>
                  {calibration.buckets.some((b) => (b.n ?? 0) > 0) ? (
                    <Table
                      caption="POP calibration buckets: predicted POP range, settled count, realised win rate, mean predicted POP and Brier score."
                      className="min-w-[520px]"
                    >
                      <TableHead>
                        <Tr>
                          <Th scope="col">POP bucket</Th>
                          <Th scope="col">Settled (n)</Th>
                          <Th scope="col">Realised win rate</Th>
                          <Th scope="col">Mean predicted POP</Th>
                          <Th scope="col">Brier</Th>
                        </Tr>
                      </TableHead>
                      <tbody className="divide-y divide-terminal-border">
                        {calibration.buckets.map((b) => (
                          <Tr key={b.bucket}>
                            <Th scope="row" className="font-medium text-terminal-text">
                              {b.bucket}%
                            </Th>
                            <Td className="tabular-nums">{b.n === null ? <Unavailable /> : formatNumber(b.n, 0)}</Td>
                            <Td className="tabular-nums">{pctText(b.realizedRatePct)}</Td>
                            <Td className="tabular-nums">{pctText(b.meanPredictedPct)}</Td>
                            <Td className="tabular-nums">
                              {b.brier === null ? <Unavailable /> : formatNumber(b.brier, 3)}
                            </Td>
                          </Tr>
                        ))}
                      </tbody>
                    </Table>
                  ) : (
                    <p className="text-xs text-terminal-muted">
                      No settled generator candidates yet — calibration buckets appear once
                      shadow/paper outcomes settle (training needs at least 30 settled in a
                      bucket).
                    </p>
                  )}
                  {calibrationNotice && (
                    <NoticeBanner
                      tone={calibrationNotice.toLowerCase().includes("fail") ? "error" : "info"}
                      message={calibrationNotice}
                    />
                  )}
                </div>
              ) : null}
            </section>

            {/* Stale chain refusal */}
            {staleChain && (
              <div
                role="alert"
                className="rounded-lg border border-loss-border bg-loss-bg px-3.5 py-2.5 text-xs text-loss space-y-1.5"
              >
                <p className="font-semibold">Live chain is stale — generation refused</p>
                <p>
                  {staleChain.snapshotTs
                    ? `Last chain snapshot: ${formatIstDateTime(staleChain.snapshotTs)}. `
                    : ""}
                  No candidates were generated from stale prices. Retry once the live chain
                  refreshes, or switch the chain source to “Recorded snapshot” to evaluate
                  against the latest recorded chain instead.
                </p>
                <div className="flex flex-wrap gap-2">
                  <Button variant="outline" busy={generating} onClick={() => void handleGenerate()}>
                    Retry generation
                  </Button>
                  <Button
                    variant="outline"
                    onClick={() => {
                      setForm((prev) => ({ ...prev, source: "RECORDED" }));
                      setStaleChain(null);
                    }}
                  >
                    Use recorded snapshot
                  </Button>
                </div>
              </div>
            )}

            {runError && (
              <PanelError message={runError} onRetry={() => void handleGenerate()} />
            )}

            {actionNotice && (
              <div
                role={actionNotice.tone === "error" ? "alert" : "status"}
                className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${
                  actionNotice.tone === "success"
                    ? "border-profit-border bg-profit-bg text-profit"
                    : actionNotice.tone === "error"
                      ? "border-loss-border bg-loss-bg text-loss"
                      : "border-info-border bg-info-bg text-info"
                }`}
              >
                <span className="font-medium">{actionNotice.message}</span>
                {actionNotice.proposalId && (
                  <Link
                    href="/approvals"
                    className="inline-flex min-h-[40px] items-center rounded-md bg-info-solid px-3 py-2 text-xs font-semibold text-white hover:bg-info-solid-hover transition-colors"
                  >
                    Open Approvals
                  </Link>
                )}
              </div>
            )}

            {/* Results */}
            <section aria-label="Generator results" aria-busy={generating} className="space-y-3">
              {generating && <SkeletonRows rows={4} />}

              {!generating && !run && !staleChain && !runError && (
                <EmptyState
                  icon={Target}
                  title="No generation run yet"
                  description="Set a POP target (or pick a preset) and choose Generate strategies. Results show ranked, EV-gated candidates with their POP evidence, payoff, scenarios and adjustment plan."
                />
              )}

              {run && (
                <>
                  {feasible ? (
                    <NoticeBanner
                      tone="success"
                      message={`Feasible — ${run.actionableCount ?? run.candidates.filter((c) => c.actionable).length} actionable candidate(s) of ${run.evaluatedCount ?? run.candidates.length} evaluated meet your constraints and pass the EV gate. Greyed candidates below show exactly why they were excluded.`}
                    />
                  ) : (
                    <NoticeBanner
                      tone="warning"
                      message={`Not feasible as specified${
                        run.feasibility.bindingConstraint
                          ? ` — the binding constraint is: ${vetoLabel(run.feasibility.bindingConstraint)}`
                          : ""
                      }.${
                        run.feasibility.explanation ? ` ${run.feasibility.explanation}` : ""
                      }${
                        nearestCandidate
                          ? ` The nearest candidate is “${nearestCandidate.label}” — it is shown below with the reasons it falls short, and it cannot be sent to paper.`
                          : " No candidate came close enough to name as nearest."
                      } Loosen the binding constraint and generate again.`}
                    />
                  )}

                  <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                    <StatCard
                      label="Calibration"
                      value={<span className="text-xs">{popBadgeText(run.calibration)}</span>}
                      sub={
                        run.calibration.brierRaw !== null && run.calibration.brierCalibrated !== null
                          ? `Brier ${formatNumber(run.calibration.brierRaw, 3)} → ${formatNumber(run.calibration.brierCalibrated, 3)}`
                          : `${formatNumber(run.calibration.nSettled, 0)} settled`
                      }
                    />
                    <StatCard
                      label="Chain snapshot (IST)"
                      value={
                        run.chain.snapshotTsUtc ? (
                          <span className="text-xs">{formatIstDateTime(run.chain.snapshotTsUtc)}</span>
                        ) : (
                          <Unavailable />
                        )
                      }
                      sub={`${run.chain.provenance ? humanise(run.chain.provenance) : "provenance unavailable"}${run.source ? ` · ${humanise(run.source)}` : ""}`}
                    />
                    <StatCard
                      label={`${run.underlying} spot`}
                      value={run.chain.spotPrice === null ? <Unavailable /> : formatNumber(run.chain.spotPrice, 2)}
                      sub={
                        run.chain.atmIvPct === null
                          ? "ATM IV unavailable"
                          : `ATM IV ${formatNumber(run.chain.atmIvPct, 1)}%${run.expiryDate ? ` · expiry ${run.expiryDate}` : ""}`
                      }
                    />
                    <StatCard
                      label="Regime"
                      value={run.regime.labRegime ? humanise(run.regime.labRegime) : <Unavailable />}
                      sub={
                        run.regime.realizedVolPct === null
                          ? "realised vol unavailable — physical POP not shown"
                          : `realised vol ${formatNumber(run.regime.realizedVolPct, 1)}%`
                      }
                    />
                  </div>

                  <p className="text-data text-terminal-muted">
                    Chain freshness:{" "}
                    {run.chain.snapshotTsUtc
                      ? `snapshot ${formatIstDateTime(run.chain.snapshotTsUtc)}`
                      : "snapshot time unavailable"}
                    {" · "}
                    {run.chain.provenance ? `provenance ${humanise(run.chain.provenance)}` : "provenance unavailable"}
                    {" · "}
                    {run.chain.spotPrice !== null
                      ? `spot ${formatNumber(run.chain.spotPrice, 2)}`
                      : "spot unavailable"}
                    {" · "}
                    {run.chain.atmIvPct !== null
                      ? `ATM IV ${formatNumber(run.chain.atmIvPct, 1)}%`
                      : "ATM IV unavailable"}
                    {run.chain.densityMethod
                      ? ` · density ${humanise(run.chain.densityMethod)}`
                      : ""}
                    {run.portfolio.openPositions !== null
                      ? ` · ${formatNumber(run.portfolio.openPositions, 0)} open paper position(s) counted in portfolio heat`
                      : ""}
                  </p>

                  {run.pareto.length > 0 && (
                    <div className="terminal-card p-4 space-y-2">
                      <SectionHeader title="POP vs EV — Pareto view" />
                      <ParetoScatter points={run.pareto} candidates={run.candidates} />
                      <p className="text-data text-terminal-muted">
                        Higher and further right is better. Points below the EV ratio 0 line lose
                        money in expectation after costs and are greyed out in the cards below,
                        whatever their POP.
                      </p>
                    </div>
                  )}

                  {run.candidates.length === 0 ? (
                    <EmptyState
                      icon={Target}
                      title="No candidates evaluated"
                      description="The generator evaluated no structures for this run. Check the chain source and constraints, then generate again."
                    />
                  ) : (
                    <>
                      <SectionHeader
                        title={`Candidates (${run.candidates.length} shown of ${run.evaluatedCount ?? run.candidates.length} evaluated)`}
                        actions={
                          run.candidates.length > 5 ? (
                            <Button
                              variant="outline"
                              aria-expanded={showAll}
                              onClick={() => setShowAll((v) => !v)}
                            >
                              {showAll
                                ? "Show top 5 only"
                                : `Show all evaluated (${run.candidates.length})`}
                            </Button>
                          ) : undefined
                        }
                      />
                      <div className="space-y-3">
                        {visibleCandidates.map((c) => (
                          <CandidateCard
                            key={c.candidateId}
                            candidate={c}
                            run={run}
                            actions={candidateActions}
                            isNearest={nearestCandidate?.candidateId === c.candidateId}
                          />
                        ))}
                      </div>
                      {!showAll && run.candidates.length > 5 && (
                        <Button variant="outline" aria-expanded={showAll} onClick={() => setShowAll(true)}>
                          Show all evaluated ({run.candidates.length})
                        </Button>
                      )}
                    </>
                  )}
                </>
              )}
            </section>

            {/* Backtest mini-panel */}
            <section aria-label="Generator backtest" className="terminal-card p-4 space-y-3">
              <SectionHeader title="Backtest (recorded history)" />
              <p className="text-data text-terminal-muted">
                Replays the generator on recorded chains using the constraints above. Results are
                expiry-settled with bid/ask fills and no intraday management — read the caveats
                before trusting any number.
              </p>
              <div className="flex flex-wrap items-end gap-3">
                <div className="space-y-1">
                  <label htmlFor="bt-start" className="block text-xs font-medium text-terminal-text">
                    Start date
                  </label>
                  <input
                    id="bt-start"
                    type="date"
                    value={btStart}
                    aria-describedby={btError ? "bt-error" : undefined}
                    aria-invalid={btError ? true : undefined}
                    onChange={(e) => setBtStart(e.target.value)}
                    className="terminal-input min-h-[40px]"
                  />
                </div>
                <div className="space-y-1">
                  <label htmlFor="bt-end" className="block text-xs font-medium text-terminal-text">
                    End date
                  </label>
                  <input
                    id="bt-end"
                    type="date"
                    value={btEnd}
                    aria-describedby={btError ? "bt-error" : undefined}
                    aria-invalid={btError ? true : undefined}
                    onChange={(e) => setBtEnd(e.target.value)}
                    className="terminal-input min-h-[40px]"
                  />
                </div>
                <Button variant="primary" busy={backtestBusy} busyLabel="Running backtest…" onClick={() => void handleBacktest()}>
                  Run backtest
                </Button>
              </div>
              {btError && (
                <p id="bt-error" role="alert" className="text-data font-semibold text-loss">
                  {btError}
                </p>
              )}
              <div aria-busy={backtestBusy}>
                {backtestBusy && <SkeletonRows rows={3} />}
                {backtest && !backtestBusy && (
                  <div className="space-y-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <StatusPill tone={backtest.status.toUpperCase() === "OK" ? "profit" : "warn"}>
                        Status: {humanise(backtest.status)}
                      </StatusPill>
                      <span className="text-data text-terminal-muted">
                        {backtest.underlying ?? form.underlying}
                        {backtest.startDate && backtest.endDate
                          ? ` · ${backtest.startDate} → ${backtest.endDate}`
                          : ""}
                        {backtest.settledCount !== null
                          ? ` · ${formatNumber(backtest.settledCount, 0)} settled`
                          : ""}
                        {backtest.evaluatedCount !== null
                          ? ` · ${formatNumber(backtest.evaluatedCount, 0)} evaluated`
                          : ""}
                      </span>
                    </div>
                    {backtest.status.toUpperCase() === "INSUFFICIENT_DATA" && (
                      <NoticeBanner
                        tone="warning"
                        message={
                          backtest.message ??
                          "Insufficient recorded history for a trustworthy backtest — fewer than 30 settled evaluations. No performance claim is made."
                        }
                      />
                    )}
                    {backtest.folds.length > 0 && (
                      <Table
                        caption="Backtest folds by expiry: settled count, win rate, mean R, predicted POP versus realised win rate."
                        className="min-w-[620px]"
                      >
                        <TableHead>
                          <Tr>
                            <Th scope="col">Fold</Th>
                            <Th scope="col">Expiry</Th>
                            <Th scope="col">n</Th>
                            <Th scope="col">Win rate</Th>
                            <Th scope="col">Mean R</Th>
                            <Th scope="col">Predicted POP</Th>
                            <Th scope="col">Realised win rate</Th>
                          </Tr>
                        </TableHead>
                        <tbody className="divide-y divide-terminal-border">
                          {backtest.folds.map((f, i) => (
                            <Tr key={`${f.fold}-${i}`}>
                              <Th scope="row" className="font-medium text-terminal-text">
                                {f.fold}
                              </Th>
                              <Td className="tabular-nums">{f.expiryDate ?? "Unavailable"}</Td>
                              <Td className="tabular-nums">{f.n === null ? <Unavailable /> : formatNumber(f.n, 0)}</Td>
                              <Td className="tabular-nums">{pctText(f.winRatePct)}</Td>
                              <Td className="tabular-nums">
                                {f.meanR === null ? <Unavailable /> : formatNumber(f.meanR, 2)}
                              </Td>
                              <Td className="tabular-nums">{pctText(f.predictedPopPct)}</Td>
                              <Td className="tabular-nums">{pctText(f.realizedWinRatePct)}</Td>
                            </Tr>
                          ))}
                        </tbody>
                      </Table>
                    )}
                    {backtest.buckets.some((b) => (b.n ?? 0) > 0) && (
                      <Table
                        caption="Backtest POP buckets: predicted POP range, settled count, realised win rate and mean predicted POP."
                        className="min-w-[520px]"
                      >
                        <TableHead>
                          <Tr>
                            <Th scope="col">POP bucket</Th>
                            <Th scope="col">n</Th>
                            <Th scope="col">Realised win rate</Th>
                            <Th scope="col">Mean predicted POP</Th>
                          </Tr>
                        </TableHead>
                        <tbody className="divide-y divide-terminal-border">
                          {backtest.buckets.map((b) => (
                            <Tr key={b.bucket}>
                              <Th scope="row" className="font-medium text-terminal-text">
                                {b.bucket}%
                              </Th>
                              <Td className="tabular-nums">{b.n === null ? <Unavailable /> : formatNumber(b.n, 0)}</Td>
                              <Td className="tabular-nums">{pctText(b.realizedRatePct)}</Td>
                              <Td className="tabular-nums">{pctText(b.meanPredictedPct)}</Td>
                            </Tr>
                          ))}
                        </tbody>
                      </Table>
                    )}
                    {(backtest.evPredictedInr !== null || backtest.evRealisedInr !== null) && (
                      <p className="text-xs text-terminal-secondary">
                        Predicted EV {moneyText(backtest.evPredictedInr, true)} vs realised EV{" "}
                        {moneyText(backtest.evRealisedInr, true)}.
                      </p>
                    )}
                    {backtest.caveats.length > 0 && (
                      <div className="rounded border border-warn-border bg-warn-bg px-3 py-2 text-data text-warn">
                        <p className="font-semibold">Caveats</p>
                        <ul className="mt-1 list-disc space-y-0.5 pl-4">
                          {backtest.caveats.map((caveat, i) => (
                            <li key={i}>{caveat}</li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                )}
              </div>
            </section>
          </>
        )}

        {/* Confirmations */}
        <ConfirmAction
          open={confirmPaper !== null}
          title="Send this candidate to Paper?"
          body={
            confirmPaper ? (
              <div className="space-y-2">
                <p>
                  “{confirmPaper.label}” — maximum loss{" "}
                  <strong>
                    {confirmPaper.sizing.maxLossTotalInr === null
                      ? "Unavailable"
                      : formatInr(confirmPaper.sizing.maxLossTotalInr, 0)}
                  </strong>{" "}
                  total
                  {confirmPaper.sizing.lots !== null
                    ? ` across ${formatNumber(confirmPaper.sizing.lots, 0)} lot(s)`
                    : ""}
                  .
                </p>
                <p>
                  This creates a proposal for approval; no order is placed automatically. The
                  proposal still passes the approval and risk checks before anything can execute
                  in paper mode.
                </p>
              </div>
            ) : null
          }
          confirmLabel="Create paper proposal"
          busy={confirmPaper !== null && busyKey === `${confirmPaper.candidateId}:paper`}
          onConfirm={() => {
            if (confirmPaper) void executeSendToPaper(confirmPaper);
          }}
          onCancel={() => setConfirmPaper(null)}
        />
        <ConfirmAction
          open={confirmShadow !== null}
          title="Shadow-watch this candidate?"
          body={
            confirmShadow ? (
              <div className="space-y-2">
                <p>
                  “{confirmShadow.label}” will be tracked counterfactually in shadow mode so its
                  outcome can calibrate future POP estimates.
                </p>
                <p>No order is placed and no capital is reserved.</p>
              </div>
            ) : null
          }
          confirmLabel="Start shadow watch"
          busy={confirmShadow !== null && busyKey === `${confirmShadow.candidateId}:shadow`}
          onConfirm={() => {
            if (confirmShadow) void executeShadowWatch(confirmShadow);
          }}
          onCancel={() => setConfirmShadow(null)}
        />
      </div>
    </AppShell>
  );
}
