"use client";

import React from "react";
import { AlertCircle, Loader2, RefreshCw } from "lucide-react";
import { formatInr, formatIstTime } from "@/lib/format";
import { useNow } from "@/lib/polling";

/**
 * Shared UI primitives (UI/UX audit H30).
 *
 * Semantic tones map to the CSS tokens in globals.css (--profit/--loss/
 * --warn/--live/--paper/--info), never to ad-hoc palette classes, so light
 * and dark themes stay consistent. Money values use tabular-nums; missing
 * values render "Unavailable" — never a fabricated default.
 */

export type ButtonVariant = "primary" | "danger" | "live" | "ghost" | "outline";

const BUTTON_STYLES: Record<ButtonVariant, string> = {
  primary:
    "bg-sky-700 text-white border border-sky-700 hover:bg-sky-800 disabled:bg-sky-700/60",
  danger:
    "bg-rose-700 text-white border border-rose-700 hover:bg-rose-800 disabled:bg-rose-700/60",
  live:
    "bg-rose-700 text-white border border-rose-800 ring-1 ring-rose-300 hover:bg-rose-800 disabled:bg-rose-700/60 dark:ring-rose-700/60",
  ghost:
    "bg-transparent text-terminal-secondary border border-transparent hover:bg-terminal-surface hover:text-terminal-text",
  outline:
    "bg-terminal-panel text-terminal-text border border-terminal-border-strong hover:bg-terminal-surface",
};

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  /** Shows a spinner, sets aria-busy and disables the button. */
  busy?: boolean;
  /** Text shown next to the spinner while busy. Defaults to "Working…". */
  busyLabel?: string;
}

/**
 * Standard action button. Minimum height 40px (44px for danger/live) so
 * destructive and live-money actions meet touch-target guidance (H34).
 */
export function Button({
  variant = "primary",
  busy = false,
  busyLabel = "Working…",
  disabled,
  className = "",
  children,
  type = "button",
  ...rest
}: ButtonProps) {
  const tall = variant === "danger" || variant === "live";
  return (
    <button
      type={type}
      disabled={disabled || busy}
      aria-busy={busy || undefined}
      className={`inline-flex items-center justify-center gap-1.5 rounded-md px-3.5 py-2 text-xs font-semibold shadow-panel transition-colors motion-reduce:transition-none disabled:cursor-not-allowed disabled:opacity-60 ${
        tall ? "min-h-[44px]" : "min-h-[40px]"
      } ${BUTTON_STYLES[variant]} ${className}`}
      {...rest}
    >
      {busy ? (
        <>
          <Loader2 className="w-3.5 h-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" />
          <span>{busyLabel}</span>
        </>
      ) : (
        children
      )}
    </button>
  );
}

export type PillTone = "profit" | "loss" | "warn" | "info" | "neutral" | "live" | "paper";

const PILL_STYLES: Record<PillTone, string> = {
  profit: "bg-profit-bg text-profit border-profit-border",
  loss: "bg-loss-bg text-loss border-loss-border",
  warn: "bg-warn-bg text-warn border-warn-border",
  info: "bg-info-bg text-info border-info-border",
  neutral: "bg-terminal-surface text-terminal-secondary border-terminal-border",
  live: "bg-live-bg text-live border-live-border font-bold",
  paper: "bg-paper-bg text-paper border-paper-border",
};

/** Small status label. Tone carries meaning; always pair with readable text. */
export function StatusPill({
  tone = "neutral",
  className = "",
  children,
}: {
  tone?: PillTone;
  className?: string;
  children: React.ReactNode;
}) {
  return (
    <span
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[11px] font-mono font-semibold tracking-wide ${PILL_STYLES[tone]} ${className}`}
    >
      {children}
    </span>
  );
}

export type StatTone = "profit" | "loss" | "warn" | "neutral";

const STAT_VALUE_STYLES: Record<StatTone, string> = {
  profit: "text-profit",
  loss: "text-loss",
  warn: "text-warn",
  neutral: "text-terminal-text",
};

/** Label/value/sub card for headline metrics. Value uses tabular numerals. */
export function StatCard({
  label,
  value,
  sub,
  tone = "neutral",
  className = "",
}: {
  label: string;
  value: React.ReactNode;
  sub?: React.ReactNode;
  tone?: StatTone;
  className?: string;
}) {
  return (
    <div className={`terminal-card px-3.5 py-3 min-w-0 ${className}`}>
      <div className="text-[11px] font-medium text-terminal-muted">{label}</div>
      <div
        className={`mt-0.5 text-base font-semibold tabular-nums break-words ${STAT_VALUE_STYLES[tone]}`}
      >
        {value}
      </div>
      {sub !== undefined && sub !== null && (
        <div className="mt-0.5 text-[11px] text-terminal-muted tabular-nums">{sub}</div>
      )}
    </div>
  );
}

function formatAge(ageMs: number): string {
  const secs = Math.max(0, Math.floor(ageMs / 1000));
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ${String(secs % 60).padStart(2, "0")}s ago`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ${String(mins % 60).padStart(2, "0")}m ago`;
}

/**
 * Freshness chip (H22): "Updated HH:MM:SS IST · Xs ago". Amber past
 * `warnAfterMs` (default 5s), rose "STALE" past `staleAfterMs` (default
 * 15s). A null timestamp renders "No data yet" — never a fake fresh state.
 * Ticks via the isolated useNow clock so only this leaf re-renders.
 */
export function StaleChip({
  updatedAt,
  staleAfterMs = 15000,
  warnAfterMs = 5000,
  className = "",
}: {
  updatedAt: number | null | undefined;
  staleAfterMs?: number;
  warnAfterMs?: number;
  className?: string;
}) {
  const now = useNow(1000);
  if (updatedAt === null || updatedAt === undefined || !Number.isFinite(updatedAt)) {
    return (
      <span
        className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[11px] font-mono font-semibold bg-warn-bg text-warn border-warn-border ${className}`}
      >
        No data yet
      </span>
    );
  }
  const ageMs = Math.max(0, now - updatedAt);
  const isStale = ageMs > staleAfterMs;
  const isWarn = !isStale && ageMs > warnAfterMs;
  const toneClass = isStale
    ? "bg-loss-bg text-loss border-loss-border"
    : isWarn
      ? "bg-warn-bg text-warn border-warn-border"
      : "bg-terminal-surface text-terminal-secondary border-terminal-border";
  return (
    <span
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[11px] font-mono font-semibold tabular-nums ${toneClass} ${className}`}
      title={isStale ? "Data is stale — do not trade on it until it refreshes" : undefined}
    >
      <span>
        Updated {formatIstTime(updatedAt)} · {formatAge(ageMs)}
      </span>
      {isStale && <span className="font-bold">STALE</span>}
    </span>
  );
}

/** Accessible loading placeholder rows (H18): skeleton ≠ empty ≠ error. */
export function SkeletonRows({
  rows = 3,
  className = "",
}: {
  rows?: number;
  className?: string;
}) {
  const count = Math.max(1, Math.min(rows, 12));
  return (
    <div aria-busy="true" className={`space-y-2 ${className}`}>
      <span className="sr-only" role="status">
        Loading
      </span>
      {Array.from({ length: count }).map((_, i) => (
        <div
          key={i}
          aria-hidden="true"
          className="h-9 rounded-md border border-terminal-border bg-terminal-surface animate-pulse motion-reduce:animate-none"
        />
      ))}
    </div>
  );
}

/** Panel-level error with an explicit Retry action (C13/H18). */
export function PanelError({
  message,
  onRetry,
  className = "",
}: {
  message: string;
  onRetry?: () => void;
  className?: string;
}) {
  return (
    <div
      role="alert"
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-xs bg-loss-bg text-loss border-loss-border ${className}`}
    >
      <div className="flex items-center gap-2 min-w-0">
        <AlertCircle className="w-4 h-4 shrink-0" aria-hidden="true" />
        <span className="font-medium">{message}</span>
      </div>
      {onRetry && (
        <Button variant="outline" onClick={onRetry} className="shrink-0">
          <RefreshCw className="w-3.5 h-3.5" aria-hidden="true" />
          Retry
        </Button>
      )}
    </div>
  );
}

export interface PayoffShock {
  label: string;
  pnlInr: number;
}

/**
 * Payoff/risk summary strip (H5): max loss/gain, breakevens, margin and
 * spot-shock P&L. Missing values render "Unavailable" — never fabricated.
 */
export function PayoffRiskStrip({
  maxLossInr,
  maxGainInr,
  breakevens,
  marginInr,
  spot,
  shocks,
  className = "",
}: {
  maxLossInr?: number | null;
  maxGainInr?: number | null;
  breakevens?: number[];
  marginInr?: number | null;
  spot?: number | null;
  shocks?: PayoffShock[];
  className?: string;
}) {
  const money = (v: number | null | undefined, signed = false) =>
    v === null || v === undefined || !Number.isFinite(v)
      ? "Unavailable"
      : formatInr(v, 0, { signed });
  const lossKnown = maxLossInr !== null && maxLossInr !== undefined && Number.isFinite(maxLossInr);
  const gainKnown = maxGainInr !== null && maxGainInr !== undefined && Number.isFinite(maxGainInr);

  return (
    <div
      className={`rounded-lg border border-terminal-border bg-terminal-surface/60 px-3.5 py-2.5 ${className}`}
      aria-label="Payoff and risk summary"
    >
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-xs tabular-nums">
        <span>
          <span className="text-terminal-muted">Max loss </span>
          <span className={`font-semibold ${lossKnown ? "text-loss" : "text-warn"}`}>
            {lossKnown ? formatInr(-Math.abs(maxLossInr as number), 0, { signed: true }) : "Unavailable"}
          </span>
        </span>
        <span>
          <span className="text-terminal-muted">Max gain </span>
          <span className={`font-semibold ${gainKnown ? "text-profit" : "text-warn"}`}>
            {gainKnown ? formatInr(maxGainInr as number, 0, { signed: true }) : "Unavailable"}
          </span>
        </span>
        <span>
          <span className="text-terminal-muted">Breakeven </span>
          <span className="font-semibold text-terminal-text">
            {breakevens && breakevens.length > 0
              ? breakevens.map((b) => formatInr(b, 0)).join(" · ")
              : "Unavailable"}
          </span>
        </span>
        <span>
          <span className="text-terminal-muted">Margin </span>
          <span className="font-semibold text-terminal-text">{money(marginInr)}</span>
        </span>
        {spot !== null && spot !== undefined && Number.isFinite(spot) && (
          <span>
            <span className="text-terminal-muted">Spot </span>
            <span className="font-semibold text-terminal-text">{formatInr(spot, 2)}</span>
          </span>
        )}
      </div>
      {shocks && shocks.length > 0 && (
        <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] tabular-nums">
          <span className="text-terminal-muted">Spot shock P&amp;L:</span>
          {shocks.map((s) => (
            <span key={s.label}>
              <span className="text-terminal-muted">{s.label} </span>
              <span
                className={`font-semibold ${s.pnlInr > 0 ? "text-profit" : s.pnlInr < 0 ? "text-loss" : "text-terminal-text"}`}
              >
                {formatInr(s.pnlInr, 0, { signed: true })}
              </span>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

/** Section heading with optional right-aligned actions. */
export function SectionHeader({
  title,
  actions,
  className = "",
}: {
  title: React.ReactNode;
  actions?: React.ReactNode;
  className?: string;
}) {
  return (
    <div className={`flex flex-wrap items-center justify-between gap-2 ${className}`}>
      <h2 className="text-sm font-semibold text-terminal-text">{title}</h2>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}
