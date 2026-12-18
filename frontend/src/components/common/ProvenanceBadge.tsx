import type { DataProvenance, TradingMode } from "@/types/trading";
import { StaleChip } from "@/components/common/ui";

/**
 * Mode vs provenance are separate concepts (C14):
 * - ModeBadge = the terminal's execution mode (PAPER / LIVE / …).
 * - ProvenanceBadge = where a specific panel's data came from.
 * - SourceBadge = per-panel "Source + as-of" (origin + freshness).
 * Provenance must never be derived from mode; unknown renders amber.
 */

const PROVENANCE_STYLES: Record<DataProvenance, string> = {
  LIVE: "bg-live-bg text-live border-live-border",
  PAPER: "bg-paper-bg text-paper border-paper-border",
  BACKTEST: "bg-violet-50 text-violet-800 border-violet-200 dark:bg-violet-950/55 dark:text-violet-200 dark:border-violet-700/70",
  DELAYED: "bg-warn-bg text-warn border-warn-border",
  ESTIMATED: "bg-warn-bg text-warn border-warn-border",
  STALE: "bg-loss-bg text-loss border-loss-border",
  SHADOW:
    "prov-shadow bg-violet-50 text-violet-900 border-violet-400 dark:bg-violet-950/55 dark:text-violet-100 dark:border-violet-500",
  UNKNOWN: "bg-warn-bg text-warn border-warn-border",
};

const PROVENANCE_LABELS: Record<DataProvenance, string> = {
  LIVE: "LIVE",
  PAPER: "PAPER",
  BACKTEST: "BACKTEST",
  DELAYED: "DELAYED",
  ESTIMATED: "ESTIMATED",
  STALE: "STALE",
  SHADOW: "SHADOW",
  UNKNOWN: "PROVENANCE UNKNOWN",
};

export function ProvenanceBadge({
  label,
  className = "",
}: {
  label: DataProvenance;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center px-1.5 py-0.5 text-[11px] font-mono font-semibold tracking-wider uppercase rounded border ${PROVENANCE_STYLES[label]} ${className}`}
      title={
        label === "UNKNOWN"
          ? "The data source for this panel was not reported — treat values with caution"
          : label === "SHADOW"
            ? "Shadow mode: computed like live, never executed"
            : undefined
      }
    >
      {PROVENANCE_LABELS[label]}
    </span>
  );
}

const MODE_STYLES: Record<TradingMode | "UNKNOWN", string> = {
  OFFLINE: "bg-terminal-surface text-terminal-secondary border-terminal-border-strong",
  BACKTEST: "bg-violet-50 text-violet-800 border-violet-200 dark:bg-violet-950/55 dark:text-violet-200 dark:border-violet-700/70",
  PAPER: "bg-paper-bg text-paper border-paper-border",
  LIVE_APPROVAL_REQUIRED: "bg-live-bg text-live border-live-border",
  UNKNOWN: "bg-warn-bg text-warn border-warn-border",
};

const MODE_LABELS: Record<TradingMode | "UNKNOWN", string> = {
  OFFLINE: "OFFLINE",
  BACKTEST: "BACKTEST",
  PAPER: "PAPER",
  LIVE_APPROVAL_REQUIRED: "LIVE",
  UNKNOWN: "UNKNOWN",
};

/**
 * Execution-mode pill. Must stay visible at every viewport (C12). When the
 * health payload has not arrived, pass "UNKNOWN" — never default to PAPER.
 */
export function ModeBadge({
  mode,
  className = "",
}: {
  mode: TradingMode | "UNKNOWN";
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center px-2 py-0.5 text-[11px] font-mono font-bold tracking-wider uppercase rounded border ${MODE_STYLES[mode]} ${className}`}
      title={
        mode === "UNKNOWN"
          ? "Trading mode could not be confirmed from the server yet"
          : mode === "LIVE_APPROVAL_REQUIRED"
            ? "Live mode: approved trades place real broker orders"
            : mode === "PAPER"
              ? "Paper mode: simulated orders only, no real money"
              : undefined
      }
    >
      MODE: {MODE_LABELS[mode]}
    </span>
  );
}

/**
 * Per-panel data origin + freshness (C14/H22): e.g. "Angel One · Updated
 * 14:32:05 IST · 3s ago". Use beside panel titles instead of a page-level
 * provenance guess.
 */
export function SourceBadge({
  source,
  updatedAt,
  staleAfterMs,
  warnAfterMs,
  className = "",
}: {
  source: string;
  updatedAt: number | null | undefined;
  staleAfterMs?: number;
  warnAfterMs?: number;
  className?: string;
}) {
  return (
    <span className={`inline-flex flex-wrap items-center gap-1.5 ${className}`}>
      <span className="text-[11px] font-mono font-semibold text-terminal-secondary">
        Source: {source}
      </span>
      <StaleChip updatedAt={updatedAt} staleAfterMs={staleAfterMs} warnAfterMs={warnAfterMs} />
    </span>
  );
}
