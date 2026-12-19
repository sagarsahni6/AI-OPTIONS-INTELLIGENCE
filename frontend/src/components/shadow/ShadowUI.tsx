"use client";

/**
 * Shared shadow-evidence UI pieces (Phase C: C1/C2/C8).
 *
 * Meaning is never colour-only: signed values carry ▲/▼ arrows plus words
 * (profit/loss, veto saved/missed), gates carry Met/Not yet pills, and
 * missing values render "Unavailable" instead of a fabricated default.
 * Semantic tokens only (text-profit, bg-warn-bg, …) — no raw palette.
 */

import React from "react";
import { StatusPill, type PillTone } from "@/components/common/ui";
import { formatInr, formatNumber, formatSignedPnl } from "@/lib/format";
import type { GateProgress, ShadowCandidate } from "./shadowData";

/* ------------------------------------------------------------ signed values */

/** R-multiple with direction arrow + word, e.g. "▲ +0.42R (profit)". */
export function SignedR({
  value,
  decimals = 2,
  showWord = true,
}: {
  value: number | null | undefined;
  decimals?: number;
  showWord?: boolean;
}) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="text-warn font-semibold">Unavailable</span>;
  }
  const tone = value > 0 ? "text-profit" : value < 0 ? "text-loss" : "text-terminal-text";
  const arrow = value > 0 ? "▲ " : value < 0 ? "▼ " : "";
  const signed = `${value > 0 ? "+" : ""}${formatNumber(value, decimals)}R`;
  const word = value > 0 ? "profit" : value < 0 ? "loss" : "flat";
  return (
    <span className={`font-semibold tabular-nums ${tone}`}>
      {arrow}
      {signed}
      {showWord && <span className="font-normal"> ({word})</span>}
    </span>
  );
}

/** INR P&L with direction arrow + word, e.g. "▲ +₹1,250 (profit)". */
export function SignedInr({
  value,
  decimals = 0,
}: {
  value: number | null | undefined;
  decimals?: number;
}) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="text-warn font-semibold">Unavailable</span>;
  }
  const tone = value > 0 ? "text-profit" : value < 0 ? "text-loss" : "text-terminal-text";
  const word = value > 0 ? "profit" : value < 0 ? "loss" : "flat";
  return (
    <span className={`font-semibold tabular-nums ${tone}`}>
      {formatSignedPnl(value, decimals)} <span className="font-normal">({word})</span>
    </span>
  );
}

/** Plain INR amount, or honest "Unavailable". */
export function InrOrUnavailable({
  value,
  decimals = 0,
}: {
  value: number | null | undefined;
  decimals?: number;
}) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="text-warn font-semibold">Unavailable</span>;
  }
  return <span className="tabular-nums">{formatInr(value, decimals)}</span>;
}

/** 0–1 fraction as a percent, or honest "Unavailable". */
export function PctOrUnavailable({
  value,
  decimals = 1,
}: {
  value: number | null | undefined;
  decimals?: number;
}) {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return <span className="text-warn font-semibold">Unavailable</span>;
  }
  return <span className="tabular-nums">{formatNumber(value * 100, decimals)}%</span>;
}

/* ------------------------------------------------------------------- pills */

export function decisionTone(decision: string): PillTone {
  switch (decision.toUpperCase()) {
    case "TAKEN":
      return "info";
    case "VETOED":
      return "warn";
    case "CAPITAL_INFEASIBLE":
      return "loss";
    case "WAIT":
      return "neutral";
    default:
      return "neutral";
  }
}

export function DecisionPill({ decision }: { decision: string }) {
  const label = decision.replaceAll("_", " ");
  return <StatusPill tone={decisionTone(decision)}>{label}</StatusPill>;
}

export function CandidateStatusPill({ status }: { status: string }) {
  const tone: PillTone =
    status === "SETTLED" ? "profit" : status === "OPEN" ? "info" : "neutral";
  return <StatusPill tone={tone}>{status.replaceAll("_", " ")}</StatusPill>;
}

export function GateMetPill({ met }: { met: boolean | null }) {
  if (met === null) return <StatusPill tone="warn">Unavailable</StatusPill>;
  return met ? (
    <StatusPill tone="profit">✓ Met</StatusPill>
  ) : (
    <StatusPill tone="warn">Not yet</StatusPill>
  );
}

/* ------------------------------------------------------------------ meters */

function meterBarClass(met: boolean | null, pct: number | null): string {
  if (pct === null) return "bg-terminal-border";
  if (met === true) return "bg-profit";
  if (met === false) return "bg-warn";
  return "bg-info";
}

/**
 * One validation gate: label, current/required value, progress bar and a
 * Met / Not yet / Unavailable pill. `pct` is the bar fill (0–100); pass
 * null when the underlying value is unknown so the bar stays empty and
 * the pill says Unavailable rather than implying progress.
 */
export function GateMeter({
  label,
  valueText,
  detail,
  pct,
  met,
  compact = false,
}: {
  label: string;
  valueText: string;
  detail: string;
  pct: number | null;
  met: boolean | null;
  compact?: boolean;
}) {
  const clamped = pct === null ? null : Math.min(100, Math.max(0, pct));
  return (
    <div
      className={`rounded-lg border border-terminal-border bg-terminal-panel ${
        compact ? "px-3 py-2.5" : "px-3.5 py-3"
      } space-y-1.5 min-w-0`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-data font-medium text-terminal-muted">{label}</span>
        <GateMetPill met={met} />
      </div>
      <div className={`${compact ? "text-sm" : "text-base"} font-semibold text-terminal-text tabular-nums break-words`}>
        {valueText}
      </div>
      <div
        role="progressbar"
        aria-label={label}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={clamped === null ? undefined : Math.round(clamped)}
        aria-valuetext={`${valueText}. ${detail}${met === null ? " Gate state unavailable." : met ? " Gate met." : " Gate not yet met."}`}
        className="h-2.5 w-full rounded-full bg-terminal-surface overflow-hidden"
      >
        <div
          className={`h-full rounded-full ${meterBarClass(met, clamped)}`}
          style={{ width: `${clamped === null ? 0 : Math.max(2, clamped)}%` }}
        />
      </div>
      <div className="text-data text-terminal-muted">{detail}</div>
    </div>
  );
}

/** Progress gate (days/42, trades/50, calibration n/200). */
export function ProgressGateMeter({
  label,
  gate,
  unit,
  compact = false,
}: {
  label: string;
  gate: GateProgress;
  unit: string;
  compact?: boolean;
}) {
  const pct =
    gate.current === null || gate.required <= 0
      ? null
      : (gate.current / gate.required) * 100;
  const valueText =
    gate.current === null
      ? "Unavailable"
      : `${formatNumber(gate.current, 0)} / ${formatNumber(gate.required, 0)} ${unit}`;
  const detail =
    gate.current === null
      ? `Requirement: ${formatNumber(gate.required, 0)} ${unit} — current value unavailable`
      : gate.met
        ? `Requirement reached (${formatNumber(gate.required, 0)} ${unit})`
        : `${formatNumber(Math.max(0, gate.required - gate.current), 0)} ${unit} to go`;
  return (
    <GateMeter label={label} valueText={valueText} detail={detail} pct={pct} met={gate.met} compact={compact} />
  );
}

/* ------------------------------------------------------------ veto reasons */

export function ReasonList({ reasons, emptyText }: { reasons: string[]; emptyText: string }) {
  if (reasons.length === 0) {
    return <span className="text-terminal-muted">{emptyText}</span>;
  }
  return (
    <ul className="space-y-0.5">
      {reasons.map((reason, i) => (
        <li key={`${reason}-${i}`} className="leading-snug">
          {reason}
        </li>
      ))}
    </ul>
  );
}

/* --------------------------------------------------------- outcome labelling */

export interface CandidateOutcome {
  /** Short label, e.g. "Veto saved", "Veto missed a winner", "Taken — loss". */
  label: string;
  tone: PillTone;
  isVetoSave: boolean;
}

/**
 * Counterfactual outcome label for a settled candidate. A veto "save" is a
 * vetoed candidate whose counterfactual R < 0 (it would have lost).
 */
export function candidateOutcome(candidate: ShadowCandidate): CandidateOutcome | null {
  if (candidate.status !== "SETTLED" || candidate.rMultiple === null) return null;
  const r = candidate.rMultiple;
  const decision = candidate.decision.toUpperCase();
  if (decision === "VETOED") {
    if (r < 0) return { label: "Veto saved", tone: "profit", isVetoSave: true };
    if (r > 0) return { label: "Veto missed a winner", tone: "warn", isVetoSave: false };
    return { label: "Vetoed — flat", tone: "neutral", isVetoSave: false };
  }
  if (decision === "TAKEN") {
    if (r > 0) return { label: "Taken — profit", tone: "profit", isVetoSave: false };
    if (r < 0) return { label: "Taken — loss", tone: "loss", isVetoSave: false };
    return { label: "Taken — flat", tone: "neutral", isVetoSave: false };
  }
  if (r > 0) return { label: "Would have profited", tone: "info", isVetoSave: false };
  if (r < 0) return { label: "Would have lost", tone: "neutral", isVetoSave: false };
  return { label: "Would have been flat", tone: "neutral", isVetoSave: false };
}
