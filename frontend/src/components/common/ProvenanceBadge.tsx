import type { DataProvenance, TradingMode } from "@/types/trading";

const PROVENANCE_STYLES: Record<DataProvenance, string> = {
  LIVE: "bg-emerald-50 text-emerald-800 border-emerald-200",
  PAPER: "bg-sky-50 text-sky-800 border-sky-200",
  BACKTEST: "bg-violet-50 text-violet-800 border-violet-200",
  DELAYED: "bg-amber-50 text-amber-800 border-amber-200",
  ESTIMATED: "bg-orange-50 text-orange-800 border-orange-200",
  STALE: "bg-rose-50 text-rose-800 border-rose-200",
};

const MODE_STYLES: Record<TradingMode, string> = {
  OFFLINE: "bg-slate-100 text-slate-700 border-slate-300",
  BACKTEST: "bg-violet-50 text-violet-800 border-violet-200",
  PAPER: "bg-sky-50 text-sky-800 border-sky-200",
  LIVE_APPROVAL_REQUIRED: "bg-rose-50 text-rose-800 border-rose-300",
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
      className={`inline-flex items-center px-1.5 py-0.5 text-[10px] font-mono font-semibold tracking-wider uppercase rounded border ${PROVENANCE_STYLES[label]} ${className}`}
    >
      {label}
    </span>
  );
}

export function ModeBadge({
  mode,
  className = "",
}: {
  mode: TradingMode;
  className?: string;
}) {
  return (
    <span
      className={`inline-flex items-center px-2 py-0.5 text-[11px] font-mono font-semibold tracking-wider uppercase rounded border ${MODE_STYLES[mode]} ${className}`}
    >
      MODE: {mode}
    </span>
  );
}
