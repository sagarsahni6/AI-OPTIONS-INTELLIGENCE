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

export type ButtonVariant = "primary" | "danger" | "live" | "ghost" | "outline" | "tab" | "toggle" | "danger-outline" | "ai" | "success" | "card";

const BUTTON_STYLES: Record<ButtonVariant, string> = {
  primary:
    "bg-info-solid text-white border border-info-solid hover:bg-info-solid-hover disabled:bg-info/60",
  danger:
    "bg-loss-solid text-white border border-loss-solid hover:bg-loss-solid-hover disabled:bg-loss/60",
  live:
    "bg-loss-solid text-white border border-loss-solid ring-1 ring-loss-border hover:bg-loss-solid-hover disabled:bg-loss/60 ring-loss/60",
  ghost:
    "bg-transparent text-terminal-secondary border border-transparent hover:bg-terminal-surface hover:text-terminal-text",
  outline:
    "bg-terminal-panel text-terminal-text border border-terminal-border-strong hover:bg-terminal-surface",
  tab: "bg-transparent text-terminal-secondary border border-transparent hover:bg-terminal-surface hover:text-terminal-text",
  toggle:
    "bg-terminal-surface text-terminal-secondary border border-terminal-border hover:bg-terminal-surface hover:text-terminal-text",
  "danger-outline": "bg-loss-bg text-loss border border-loss-border hover:bg-loss/25",
  ai: "bg-violet-solid text-white border border-violet-solid hover:bg-violet-solid-hover disabled:bg-violet/60",
  success:
    "bg-profit-solid text-white border border-profit-solid hover:bg-profit-solid-hover disabled:bg-profit/60",
  card: "bg-terminal-panel text-terminal-text border border-terminal-border-strong hover:bg-terminal-surface",
};

const TAB_ACTIVE = "bg-info-bg text-info border-info-border hover:bg-info-bg hover:text-info";
const TOGGLE_ACTIVE = "bg-profit-bg text-profit border-profit-border hover:bg-profit-bg hover:text-profit";

export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: ButtonVariant;
  /** Toggle state for variant="tab" (renders aria-pressed + active styling). */
  pressed?: boolean;
  /** "sm" tightens horizontal padding for dense rows; height stays ≥40px. */
  size?: "md" | "sm";
  /** Shows a spinner, sets aria-busy and disables the button. */
  busy?: boolean;
  /** Text shown next to the spinner while busy. Defaults to "Working…". */
  busyLabel?: string;
}

/**
 * Standard action button. Minimum height 40px (44px for danger/live) so
 * destructive and live-money actions meet touch-target guidance (H34).
 */
export const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  {
    variant = "primary",
    pressed,
    size = "md",
    busy = false,
    busyLabel = "Working…",
    disabled,
    className = "",
    children,
    type = "button",
    ...rest
  },
  ref,
) {
  const tall = variant === "danger" || variant === "live";
  const tabActive =
    pressed ?? (rest["aria-selected"] === true || rest["aria-checked"] === true);
  return (
    <button
      ref={ref}
      type={type}
      disabled={disabled || busy}
      aria-busy={busy || undefined}
      aria-pressed={(variant === "tab" || variant === "toggle") && pressed !== undefined ? pressed : undefined}
      className={`rounded-md text-xs font-semibold shadow-panel transition-colors motion-reduce:transition-none disabled:cursor-not-allowed disabled:opacity-60 ${
        variant === "card"
          ? "flex flex-col items-start justify-start gap-1 text-left h-auto"
          : "inline-flex items-center justify-center gap-1.5"
      } ${
        size === "sm" ? "px-2 py-1" : "px-3.5 py-2"
      } ${tall ? "min-h-[44px]" : "min-h-[40px]"} ${
        variant === "tab" && tabActive ? TAB_ACTIVE : BUTTON_STYLES[variant]
      } ${className}`}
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
});

/**
 * Live value with tick-flash (polish B6): pulses profit/loss tint when the
 * numeric value changes. The value itself is the signal; the flash only
 * directs the eye. The global prefers-reduced-motion rule neutralises the
 * animation. `invert` flips the tint (e.g. loss magnitude growing is bad).
 */
export function TickValue({
  value,
  invert = false,
  className = "",
  children,
}: {
  value: number;
  invert?: boolean;
  className?: string;
  children: React.ReactNode;
}) {
  const prevRef = React.useRef<number>(value);
  const [flash, setFlash] = React.useState<"up" | "down" | null>(null);
  React.useEffect(() => {
    const prev = prevRef.current;
    if (Number.isFinite(value) && Number.isFinite(prev) && value !== prev) {
      const up = invert ? value < prev : value > prev;
      setFlash(up ? "up" : "down");
      const t = window.setTimeout(() => setFlash(null), 650);
      prevRef.current = value;
      return () => window.clearTimeout(t);
    }
    prevRef.current = value;
  }, [value, invert]);
  return (
    <span className={`rounded px-0.5 ${flash === "up" ? "tick-flash-up" : flash === "down" ? "tick-flash-down" : ""} ${className}`}>
      {children}
    </span>
  );
}

export type PillTone = "profit" | "loss" | "warn" | "info" | "neutral" | "live" | "paper";

/**
 * Icon-only button (polish B4): fixed 40px touch target, aria-label required.
 * Use for header toggles, dismiss/close, and row icon actions.
 */
export const IconButton = React.forwardRef<
  HTMLButtonElement,
  { label: string; variant?: "ghost" | "outline" } & React.ButtonHTMLAttributes<HTMLButtonElement>
>(function IconButton({ label, variant = "ghost", className = "", children, type = "button", ...rest }, ref) {
  return (
    <button
      ref={ref}
      type={type}
      aria-label={label}
      title={label}
      className={`inline-flex h-10 w-10 shrink-0 items-center justify-center rounded-md transition-colors motion-reduce:transition-none disabled:cursor-not-allowed disabled:opacity-60 ${
        variant === "outline"
          ? "border border-terminal-border-strong bg-terminal-panel text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
          : "text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text"
      } ${className}`}
      {...rest}
    >
      {children}
    </button>
  );
});

/**
 * Full-screen scrim behind drawers/panels (polish B4): a real button so
 * click-to-dismiss stays keyboard/AT reachable where labelled; pass
 * aria-hidden + tabIndex={-1} for purely decorative scrims whose panel
 * provides its own close control.
 */
export function Backdrop({
  label,
  className = "",
  ...rest
}: { label?: string } & React.ButtonHTMLAttributes<HTMLButtonElement>) {
  return (
    <button
      type="button"
      aria-label={label}
      className={`inset-0 bg-scrim/50 backdrop-blur-[1px] cursor-default ${className}`}
      {...rest}
    />
  );
}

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
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-data font-mono font-semibold tracking-wide ${PILL_STYLES[tone]} ${className}`}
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
      <div className="text-data font-medium text-terminal-muted">{label}</div>
      <div
        className={`mt-0.5 text-base font-semibold tabular-nums break-words ${STAT_VALUE_STYLES[tone]}`}
      >
        {value}
      </div>
      {sub !== undefined && sub !== null && (
        <div className="mt-0.5 text-data text-terminal-muted tabular-nums">{sub}</div>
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
        className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-data font-mono font-semibold bg-warn-bg text-warn border-warn-border ${className}`}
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
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-data font-mono font-semibold tabular-nums ${toneClass} ${className}`}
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
        <div className="mt-1.5 flex flex-wrap items-center gap-x-4 gap-y-1 text-data tabular-nums">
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
