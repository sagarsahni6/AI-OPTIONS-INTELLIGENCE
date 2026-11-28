import type { DataProvenance, TradingMode } from "@/types/trading";

const PROVENANCE_STYLES: Record<DataProvenance, string> = {
  LIVE: "bg-emerald-500/15 text-emerald-300 border-emerald-500/40",
  PAPER: "bg-sky-500/15 text-sky-300 border-sky-500/40",
  BACKTEST: "bg-violet-500/15 text-violet-300 border-violet-500/40",
  DELAYED: "bg-amber-500/15 text-amber-300 border-amber-500/40",
  ESTIMATED: "bg-orange-500/15 text-orange-300 border-orange-500/40",
  STALE: "bg-rose-500/20 text-rose-300 border-rose-500/50",
};

const MODE_STYLES: Record<TradingMode, string> = {
  OFFLINE: "bg-slate-700/40 text-slate-300 border-slate-600",
  BACKTEST: "bg-violet-500/15 text-violet-300 border-violet-500/40",
  PAPER: "bg-sky-500/15 text-sky-300 border-sky-500/40",
  LIVE_APPROVAL_REQUIRED: "bg-rose-500/20 text-rose-200 border-rose-500/50",
};

export function ProvenanceBadge({ label }: { label: DataProvenance }) {
  return (
    <span
      className={`inline-flex items-center px-1.5 py-0.5 text-[10px] font-mono font-semibold tracking-wider uppercase rounded border ${PROVENANCE_STYLES[label]}`}
    >
      {label}
    </span>
  );
}

export function ModeBadge({ mode }: { mode: TradingMode }) {
  return (
    <span
      className={`inline-flex items-center px-2 py-0.5 text-[11px] font-mono font-semibold tracking-wider uppercase rounded border ${MODE_STYLES[mode]}`}
    >
      MODE: {mode}
    </span>
  );
}
