"use client";

import React from "react";
import { StatusPill, type PillTone } from "@/components/common/ui";

/**
 * Agents scorecard v2 (Phase C3).
 *
 * Renders the calibration evidence the backend learning scoreboard now
 * returns per agent (backend/app/ai/learning.py): Brier score/skill vs the
 * base-rate forecast, rolling-200 Brier skill, reliability bins, grounding
 * failure rate, shadow-counterfactual veto precision, and the
 * killed / advisory-only / status-tier verdicts.
 *
 * Honesty rules (binding): missing numbers render "Unavailable", never a
 * fabricated default; meaning is never colour-only (every tone is paired
 * with words/arrows); a killed agent states its reason in text.
 */

export interface ReliabilityBin {
  bin?: string;
  count?: number | null;
  avg_confidence_pct?: number | null;
  hit_rate_pct?: number | null;
  brier_score?: number | null;
  // Defensive alternates in case the payload naming drifts.
  predicted_pct?: number | null;
  observed_pct?: number | null;
  n?: number | null;
}

export interface AgentScorecardStats {
  hit_rate_pct?: number | null;
  directional_calls?: number | null;
  settled_observations?: number | null;
  brier_score?: number | null;
  base_rate_pct?: number | null;
  brier_skill?: number | null;
  rolling_200_brier_skill?: number | null;
  reliability_bins?: ReliabilityBin[] | null;
  grounding_failure_rate?: number | null;
  numeric_claims?: number | null;
  ungrounded_numbers?: number | null;
  vetoes_issued?: number | null;
  veto_saves?: number | null;
  veto_evaluated?: number | null;
  veto_precision_pct?: number | null;
  veto_precision_status?: string | null;
  adaptive_weight_multiplier?: number | null;
  advisory_only?: boolean | null;
  killed?: boolean | null;
  status_tier?: string | null;
  min_observations_required?: number | null;
}

function n(v: number | string | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const num = Number(v);
  return Number.isFinite(num) ? num : null;
}

/** Backend kill rule: rolling-200 Brier skill <= 0 over >=200 settled calls. */
export function isKilledAgent(
  stats: AgentScorecardStats | null | undefined,
  killedAgents?: string[] | null,
  agentKey?: string
): boolean {
  if (!stats && !agentKey) return false;
  if (stats?.killed === true) return true;
  if ((stats?.status_tier ?? "").toUpperCase() === "KILLED") return true;
  if (agentKey && killedAgents && killedAgents.includes(agentKey)) return true;
  return false;
}

export function statusTierLabel(tier: string | null | undefined): string {
  switch ((tier ?? "").toUpperCase()) {
    case "KILLED":
      return "Killed";
    case "ADVISORY_ONLY":
      return "Advisory only";
    case "ACTIVE":
      return "Active";
    case "INSUFFICIENT_SAMPLE":
      return "Insufficient sample";
    case "CALIBRATING":
      return "Calibrating";
    default:
      return tier ? tier.replaceAll("_", " ") : "Unavailable";
  }
}

export function statusTierTone(tier: string | null | undefined): PillTone {
  switch ((tier ?? "").toUpperCase()) {
    case "KILLED":
      return "loss";
    case "ADVISORY_ONLY":
      return "warn";
    case "ACTIVE":
      return "profit";
    case "INSUFFICIENT_SAMPLE":
    case "CALIBRATING":
      return "info";
    default:
      return "neutral";
  }
}

/** Signed skill with a words-first verdict: "+0.123 (▲ better than base rate)". */
export function formatSkill(skill: number | string | null | undefined): string {
  const s = n(skill as number | null | undefined);
  if (s === null) return "Unavailable";
  const signed = `${s > 0 ? "+" : ""}${s.toFixed(3)}`;
  if (s > 0) return `${signed} (▲ better than base-rate forecast)`;
  if (s < 0) return `${signed} (▼ worse than base-rate forecast)`;
  return `${signed} (= base-rate forecast)`;
}

export function skillTone(skill: number | string | null | undefined): string {
  const s = n(skill as number | null | undefined);
  if (s === null) return "text-warn";
  if (s > 0) return "text-profit";
  if (s < 0) return "text-loss";
  return "text-terminal-text";
}

/**
 * Veto precision is measured from shadow counterfactuals only. The backend
 * reports AVAILABLE / NO_VETOES / UNAVAILABLE — each renders honestly.
 */
export function vetoPrecisionLabel(stats: AgentScorecardStats): {
  text: string;
  tone: PillTone;
} {
  const status = (stats.veto_precision_status ?? "").toUpperCase();
  const pct = n(stats.veto_precision_pct);
  const evaluated = n(stats.veto_evaluated);
  const saves = n(stats.veto_saves);
  const issued = n(stats.vetoes_issued);
  if (status === "NO_VETOES" || (issued !== null && issued === 0 && pct === null)) {
    return { text: "Veto precision: no vetoes issued yet", tone: "neutral" };
  }
  if (status === "AVAILABLE" || (status === "" && pct !== null)) {
    if (pct === null) {
      return { text: "Veto precision: Unavailable (no settled counterfactuals)", tone: "warn" };
    }
    const detail =
      evaluated !== null && evaluated > 0
        ? ` (${saves ?? 0}/${evaluated} evaluated vetoes would have lost)`
        : issued !== null
          ? ` (n=${issued} vetoes issued)`
          : "";
    return { text: `Veto precision: ${pct.toFixed(1)}%${detail}`, tone: "info" };
  }
  // UNAVAILABLE or unknown status: never invent a percentage.
  return {
    text: "Veto precision: Unavailable (shadow counterfactuals not settled yet)",
    tone: "warn",
  };
}

export function groundingLabel(stats: AgentScorecardStats): {
  text: string;
  toneClass: string;
} {
  const rate = n(stats.grounding_failure_rate);
  const claims = n(stats.numeric_claims);
  const ungrounded = n(stats.ungrounded_numbers);
  if (claims !== null && claims === 0) {
    return { text: "Grounding: no numeric claims recorded yet", toneClass: "text-terminal-muted" };
  }
  if (rate === null) {
    return { text: "Grounding failure rate: Unavailable", toneClass: "text-warn" };
  }
  const pct = rate * 100;
  const counts =
    claims !== null && ungrounded !== null ? ` (${ungrounded}/${claims} numeric claims ungrounded)` : "";
  // Backend demotes to advisory-only above a 25% grounding failure rate.
  const verdict =
    pct > 25 ? " — above the 25% advisory threshold" : pct > 10 ? " — elevated" : "";
  return {
    text: `Grounding failures: ${pct.toFixed(1)}%${counts}${verdict}`,
    toneClass: pct > 25 ? "text-loss" : pct > 10 ? "text-warn" : "text-terminal-secondary",
  };
}

function ReliabilityMiniBars({ bins }: { bins: ReliabilityBin[] }) {
  const rows = bins.map((b, i) => ({
    label: b.bin ?? `bin ${i + 1}`,
    count: n(b.count ?? b.n) ?? 0,
    predicted: n(b.avg_confidence_pct ?? b.predicted_pct),
    observed: n(b.hit_rate_pct ?? b.observed_pct),
  }));
  const anyData = rows.some((r) => r.count > 0);
  return (
    <div className="space-y-1.5">
      <div className="text-data font-mono font-semibold text-terminal-muted">
        Reliability — predicted confidence vs observed hit rate
      </div>
      {!anyData ? (
        <p className="text-data text-terminal-muted">
          No settled calls in any reliability bin yet — calibration cannot be judged.
        </p>
      ) : (
        <>
          <div className="space-y-1" aria-hidden="true">
            {rows.map((r) => {
              const gap =
                r.predicted !== null && r.observed !== null ? r.observed - r.predicted : null;
              const obsTone =
                gap === null
                  ? "bg-terminal-muted"
                  : Math.abs(gap) <= 10
                    ? "bg-profit"
                    : Math.abs(gap) <= 20
                      ? "bg-warn"
                      : "bg-loss";
              return (
                <div key={r.label} className="flex items-center gap-2 text-data font-mono tabular-nums">
                  <span className="w-12 shrink-0 text-terminal-muted">{r.label}</span>
                  <span className="flex-1 space-y-0.5">
                    <span className="block h-1.5 rounded bg-terminal-surface border border-terminal-border overflow-hidden">
                      <span
                        className="block h-full bg-terminal-muted"
                        style={{ width: `${Math.max(0, Math.min(100, r.predicted ?? 0))}%` }}
                      />
                    </span>
                    <span className="block h-1.5 rounded bg-terminal-surface border border-terminal-border overflow-hidden">
                      <span
                        className={`block h-full ${obsTone}`}
                        style={{ width: `${Math.max(0, Math.min(100, r.observed ?? 0))}%` }}
                      />
                    </span>
                  </span>
                  <span className="w-44 shrink-0 text-terminal-secondary">
                    {r.count > 0 && r.predicted !== null && r.observed !== null
                      ? `pred ${r.predicted.toFixed(0)}% · obs ${r.observed.toFixed(0)}% (n=${r.count})`
                      : `n=${r.count} — no settled calls`}
                  </span>
                </div>
              );
            })}
          </div>
          <p className="text-data text-terminal-muted">
            Top bar = predicted confidence, bottom bar = observed hit rate (green ≤10 pts gap,
            amber ≤20, red &gt;20). Text values are authoritative.
          </p>
          <span className="sr-only">
            {rows
              .filter((r) => r.count > 0 && r.predicted !== null && r.observed !== null)
              .map(
                (r) =>
                  `Confidence bin ${r.label}: predicted ${r.predicted?.toFixed(0)} percent, observed ${r.observed?.toFixed(0)} percent, ${r.count} settled calls.`
              )
              .join(" ")}
          </span>
        </>
      )}
    </div>
  );
}

/**
 * Scorecard v2 block for one agent card: Brier skill (overall + rolling-200),
 * grounding, veto precision and reliability. Hit rate stays on the card
 * itself (existing display is preserved by the page).
 */
export function AgentScorecardV2({ stats }: { stats: AgentScorecardStats }) {
  const skill = n(stats.brier_skill);
  const rolling = n(stats.rolling_200_brier_skill);
  const brier = n(stats.brier_score);
  const baseRate = n(stats.base_rate_pct);
  const settled = n(stats.settled_observations);
  const veto = vetoPrecisionLabel(stats);
  const grounding = groundingLabel(stats);
  const bins = Array.isArray(stats.reliability_bins) ? stats.reliability_bins : null;

  return (
    <div className="rounded-md border border-terminal-border bg-terminal-bg p-2.5 space-y-2 text-data font-mono tabular-nums">
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="font-semibold text-terminal-muted">SCORECARD V2</span>
        {stats.status_tier && (
          <StatusPill tone={statusTierTone(stats.status_tier)}>
            Tier: {statusTierLabel(stats.status_tier)}
          </StatusPill>
        )}
        {stats.advisory_only === true && !isKilledAgent(stats) && (
          <StatusPill tone="warn">Advisory only</StatusPill>
        )}
      </div>

      <dl className="space-y-1 text-terminal-secondary">
        <div>
          <dt className="inline text-terminal-muted">Brier skill (vs base rate): </dt>
          <dd className={`inline font-semibold ${skillTone(skill)}`}>{formatSkill(skill)}</dd>
          {brier !== null && (
            <span className="text-terminal-muted">
              {" "}
              · Brier {brier.toFixed(3)}
              {baseRate !== null ? ` · base rate ${baseRate.toFixed(1)}%` : ""}
            </span>
          )}
        </div>
        <div>
          <dt className="inline text-terminal-muted">Rolling-200 Brier skill: </dt>
          <dd className={`inline font-semibold ${skillTone(rolling)}`}>
            {rolling !== null
              ? formatSkill(rolling)
              : `Unavailable (needs 200 settled calls${settled !== null ? `; n=${settled}` : ""})`}
          </dd>
        </div>
        <div className={grounding.toneClass}>{grounding.text}</div>
        <div>
          <StatusPill tone={veto.tone}>{veto.text}</StatusPill>
        </div>
      </dl>

      {bins !== null ? (
        <ReliabilityMiniBars bins={bins} />
      ) : (
        <p className="text-terminal-muted">
          Reliability bins: Unavailable from the scoreboard payload.
        </p>
      )}
    </div>
  );
}

/** Full-opacity banner shown above a killed agent's muted card body. */
export function KilledAgentBanner({ stats }: { stats: AgentScorecardStats }) {
  const rolling = n(stats.rolling_200_brier_skill);
  const settled = n(stats.settled_observations);
  return (
    <div
      role="alert"
      className="rounded-md border border-loss-border bg-loss-bg px-2.5 py-2 text-data font-mono"
    >
      <span className="font-bold text-loss">KILLED — Brier skill ≤ 0</span>
      <span className="text-terminal-secondary">
        {" "}
        Rolling-200 Brier skill{" "}
        {rolling !== null ? `${rolling > 0 ? "+" : ""}${rolling.toFixed(3)}` : "≤ 0 (value unavailable)"}
        {settled !== null ? ` over the last 200 of ${settled} settled calls` : " over the last 200 settled calls"}
        . Weight ×0 — this agent does not vote in consensus until its skill recovers.
      </span>
    </div>
  );
}
