import Link from "next/link";
import { AlertTriangle, Zap } from "lucide-react";
import type { GammaBlastSignal } from "@/types/v2";

const ACCEL_LABELS: Record<string, string> = {
  NEGATIVE_GEX_OR_FLIP: "Neg GEX / Flip",
  OI_WALL_SHORT_COVERING: "OI Short-Covering",
  COIL_EXPANSION: "CPR / BB Coil",
};

function radarStyle(status: string): string {
  if (status === "ACTIVE") {
    return "border-violet-300 bg-violet-50 text-violet-900";
  }
  if (status === "WATCHING") {
    return "border-amber-200 bg-amber-50 text-amber-900";
  }
  return "border-terminal-border bg-terminal-surface text-terminal-muted";
}

export function GammaBlastBadge({
  signal,
  compact = false,
}: {
  signal?: GammaBlastSignal | null;
  compact?: boolean;
}) {
  if (!signal || (compact && signal.status === "INACTIVE")) {
    return null;
  }

  const label =
    signal.status === "ACTIVE"
      ? `GAMMA BLAST ${signal.direction}`
      : signal.status === "WATCHING"
        ? `BLAST WATCH (${signal.accelerators_count}/3)`
        : `${signal.dte}DTE INACTIVE`;

  return (
    <span
      title={signal.trigger_reason}
      aria-label={`Gamma Blast ${signal.status.toLowerCase()}: high-risk expiry strategy. ${signal.trigger_reason}`}
      className={`inline-flex items-center gap-1 px-1.5 py-0.5 rounded border text-[11px] font-mono font-semibold uppercase tracking-wide ${radarStyle(
        signal.status,
      )}`}
    >
      <Zap className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{label}</span>
      {!compact && <span>· {signal.score}/100</span>}
    </span>
  );
}

export function GammaBlastRadarPanel({ signal }: { signal?: GammaBlastSignal | null }) {
  if (!signal) {
    return null;
  }

  const accs = signal.accelerators_met ?? [];
  const structLabel =
    signal.use_debit_spread_upgrade || signal.structure_mode.startsWith("DEBIT")
      ? "Debit Spread Auto-Hedge (IV>=75%)"
      : "Single-Leg 0.44Δ Buy (25% SL / 2.2x Tgt)";

  return (
    <div
      className={`terminal-card px-3.5 py-2.5 space-y-2 text-xs tabular-nums ${
        signal.status === "ACTIVE" ? "border-violet-300 bg-violet-50/40 dark:border-violet-700/70 dark:bg-violet-950/40" : ""
      }`}
    >
      {/* Plain-English risk warning first — the Greek shorthand below is
          supporting detail, not the decision surface (M25). */}
      <div className="flex flex-wrap items-center gap-2 text-warn">
        <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
        <span className="font-semibold">
          High-risk expiry strategy — fast gamma moves near expiry can wipe the premium quickly.
        </span>
        <span className="text-terminal-secondary">
          Defined-risk structure ({structLabel}); confirm max loss in the order ticket before staging.
        </span>
        <Link href="/risk" className="font-semibold text-sky-700 dark:text-sky-400 hover:underline">
          View risk limits
        </Link>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 font-mono">
      <div className="flex flex-wrap items-center gap-2.5">
        <GammaBlastBadge signal={signal} />
        <span className="text-terminal-secondary font-semibold">
          {signal.dte}-DTE · {signal.window_label.replaceAll("_", " ")}
        </span>
        <span className="text-terminal-muted">{signal.trigger_reason}</span>
        {accs.length > 0 && (
          <div className="flex flex-wrap items-center gap-1">
            {accs.map((acc) => (
              <span
                key={acc}
                className="px-1.5 py-0.5 rounded border border-violet-200 bg-white text-violet-800 text-[10px] font-semibold"
              >
                {ACCEL_LABELS[acc] ?? acc}
              </span>
            ))}
          </div>
        )}
      </div>
      <div className="flex flex-wrap items-center gap-3 text-[11px] text-terminal-muted">
        {signal.accuracy_tier && signal.dte_eligible && (
          <span className="px-1.5 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-900 font-semibold text-[10px]">
            {signal.accuracy_tier.replaceAll("_", " ")} ({signal.confirmations_passed ?? 0})
          </span>
        )}
        {signal.convexity_efficiency !== null && signal.convexity_efficiency !== undefined && (
          <span>Γ/θ: {signal.convexity_efficiency.toFixed(2)}</span>
        )}
        {signal.rolling_oi_velocity_ok === true && (
          <span className="text-emerald-700 font-semibold">Roll ΔOI✓</span>
        )}
        {signal.next_wall_clear === false && (
          <span className="text-rose-700 font-semibold">Wall Blocked</span>
        )}
        <span>Peak Γ: {signal.peak_atm_gamma.toFixed(5)}</span>
        <span className="text-terminal-secondary font-medium">{structLabel}</span>
      </div>
      </div>
    </div>
  );
}
