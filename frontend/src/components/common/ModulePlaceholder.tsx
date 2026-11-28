import React from "react";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import type { DataProvenance } from "@/types/trading";

export function ModulePlaceholder({
  title,
  subtitle,
  phase,
  provenance = "PAPER",
  features,
}: {
  title: string;
  subtitle: string;
  phase: string;
  provenance?: DataProvenance;
  features: string[];
}) {
  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
        <div>
          <div className="flex items-center gap-2">
            <h1 className="text-lg font-semibold text-white">{title}</h1>
            <ProvenanceBadge label={provenance} />
          </div>
          <p className="text-xs text-terminal-muted mt-0.5">{subtitle}</p>
        </div>
        <span className="text-[11px] font-mono px-2 py-1 rounded bg-terminal-surface border border-terminal-border text-sky-300">
          {phase}
        </span>
      </div>

      <div className="rounded-lg border border-terminal-border bg-terminal-panel p-4">
        <h2 className="text-xs font-mono uppercase tracking-wider text-terminal-muted mb-2">
          Module Capabilities
        </h2>
        <ul className="grid sm:grid-cols-2 gap-2 text-xs text-slate-300">
          {features.map((f) => (
            <li
              key={f}
              className="flex items-center gap-2 bg-terminal-surface/60 border border-terminal-border rounded px-3 py-2"
            >
              <span className="w-1.5 h-1.5 rounded-full bg-sky-400 shrink-0" />
              <span>{f}</span>
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
