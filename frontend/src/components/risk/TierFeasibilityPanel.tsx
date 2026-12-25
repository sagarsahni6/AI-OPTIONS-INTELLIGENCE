"use client";

import React from "react";
import { Table, TableHead, Tr, Th, Td } from "@/components/common/Table";
import { EmptyState, PanelError, SectionHeader, SkeletonRows, StatusPill } from "@/components/common/TerminalUI";
import { formatInr } from "@/lib/format";

/**
 * Tier feasibility preview (Phase C9).
 *
 * Consumes GET /api/v1/risk/feasibility (backend landing in parallel):
 *   { capital_inr, profile_tier, risk_budget_inr, max_risk_per_trade_pct,
 *     items: [{ strategy_code, display_name, min_lot_max_loss_inr,
 *               feasible_lots, feasible, reason }] }
 *
 * Purpose: explain zero-lot sizing BEFORE candidates are generated — at a
 * given capital/tier, which structures fit the per-trade risk budget and
 * which size to 0 lots, with the reason in words (never colour-only).
 * All fields are read defensively (string|number); anything missing
 * renders "Unavailable", never an invented figure.
 */

export interface FeasibilityItem {
  strategy_code?: string | null;
  display_name?: string | null;
  min_lot_max_loss_inr?: string | number | null;
  feasible_lots?: number | string | null;
  feasible?: boolean | null;
  reason?: string | null;
  estimate_basis?: string | null;
  sleeve_budget_inr?: string | number | null;
  sleeve_risk_pct?: string | number | null;
  sleeve_label?: string | null;
}

export interface FeasibilityResponse {
  capital_inr?: string | number | null;
  profile_tier?: string | null;
  risk_budget_inr?: string | number | null;
  max_risk_per_trade_pct?: string | number | null;
  risk_per_trade_pct?: string | number | null;
  reference_underlying?: string | null;
  reference_lot_size?: number | string | null;
  budget_basis?: string | null;
  items?: FeasibilityItem[] | null;
}

function n(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const num = Number(v);
  return Number.isFinite(num) ? num : null;
}

function tierLabel(tier: string | null | undefined): string {
  switch ((tier ?? "").toUpperCase()) {
    case "SMALL_ACCOUNT":
      return "Small account";
    case "STANDARD":
      return "Standard";
    default:
      return tier ? tier.replaceAll("_", " ") : "Unavailable";
  }
}

type VerdictKind = "feasible" | "zero-lots" | "unknown";

function itemVerdict(item: FeasibilityItem): { lots: number | null; kind: VerdictKind } {
  const lots = n(item.feasible_lots);
  // Backend fails closed with feasible_lots=null when no honest 1-lot
  // estimate exists — that is "unknown", not a zero-lot verdict.
  if (lots === null) return { lots, kind: "unknown" };
  const feasible = item.feasible === true || (item.feasible !== false && lots > 0);
  return { lots, kind: feasible ? "feasible" : "zero-lots" };
}

function estimateBasisLabel(basis: string | null | undefined): string {
  switch ((basis ?? "").toLowerCase()) {
    case "observed_engine_max_loss":
      return "observed engine max loss";
    case "width_upper_bound_estimate":
      return "width upper-bound estimate";
    case "bsm_atm_premium_estimate":
      return "BSM ATM premium estimate";
    default:
      return basis ? basis.replaceAll("_", " ") : "no estimate basis reported";
  }
}

function itemReason(item: FeasibilityItem, budget: number | null): string {
  if (item.reason && item.reason.trim()) return item.reason.trim();
  const { lots, kind } = itemVerdict(item);
  const minLot = n(item.min_lot_max_loss_inr);
  if (kind === "feasible" && lots !== null) {
    return `1-lot max loss fits the per-trade budget — up to ${lots} lot(s) allowed by risk sizing.`;
  }
  if (kind === "unknown") {
    return "Feasibility unknown — the API could not estimate a 1-lot max loss for this strategy, so sizing fails closed.";
  }
  if (minLot !== null && budget !== null && budget > 0) {
    const excess = Math.abs(minLot) - budget;
    if (excess > 0) {
      return `1-lot max loss ${formatInr(Math.abs(minLot), 0)} exceeds the ${formatInr(budget, 0)} per-trade budget by ${formatInr(excess, 0)} — sizes to 0 lots. Raise capital, switch tier, or use a narrower structure.`;
    }
    return "Sizes to 0 lots at the current budget (reason not detailed by the API).";
  }
  return "Reason unavailable from the API.";
}

export function TierFeasibilityPanel({
  feasibility,
  error,
  loading,
  onRetry,
  unsavedTierChange,
}: {
  feasibility: FeasibilityResponse | null;
  error: string | null;
  loading: boolean;
  onRetry: () => void;
  /** True when the tier selector holds an unsaved change. */
  unsavedTierChange?: boolean;
}) {
  const capital = n(feasibility?.capital_inr);
  const budget = n(feasibility?.risk_budget_inr);
  const riskPct = n(feasibility?.risk_per_trade_pct);
  const maxPct = n(feasibility?.max_risk_per_trade_pct);
  // Backend budget = capital × min(risk_per_trade_pct, max_risk_per_trade_pct).
  const effPct =
    riskPct !== null && maxPct !== null ? Math.min(riskPct, maxPct) : riskPct ?? maxPct;
  const items = Array.isArray(feasibility?.items) ? feasibility.items : [];
  const feasibleCount = items.filter((i) => itemVerdict(i).kind === "feasible").length;
  const zeroLotCount = items.filter((i) => itemVerdict(i).kind === "zero-lots").length;
  const unknownCount = items.filter((i) => itemVerdict(i).kind === "unknown").length;
  const refLot = n(feasibility?.reference_lot_size);

  const headerLine = feasibility
    ? `At ${capital !== null ? formatInr(capital, 0) : "Unavailable"} capital (${tierLabel(
        feasibility.profile_tier
      )}, budget ${budget !== null ? `${formatInr(budget, 0)}/trade` : "Unavailable"}${
        effPct !== null ? ` at ${effPct}% effective risk/trade` : ""
      })`
    : "Feasibility preview loading…";

  return (
    <section aria-label="Tier feasibility preview" className="terminal-card p-4 space-y-3">
      <SectionHeader
        title="Tier Feasibility Preview"
        actions={
          feasibility ? (
            <StatusPill tone={zeroLotCount > 0 ? "warn" : "profit"}>
              {feasibleCount} of {items.length} strategies feasible
            </StatusPill>
          ) : undefined
        }
      />
      <p className="text-xs text-terminal-secondary">
        <span className="font-semibold text-terminal-text">{headerLine}</span> — strategies that
        size to 0 lots are explained here, before candidate generation produces empty results.
        {feasibility?.budget_basis === "sleeve_capped_excl_ivp_halving" && (
          <>
            {" "}
            Lots use each strategy&apos;s sleeve-capped budget (premium/short-vol and 0DTE caps
            below the headline budget), excluding IV-percentile halving.
          </>
        )}
        {feasibility?.reference_underlying && (
          <>
            {" "}
            1-lot estimates use the {feasibility.reference_underlying} reference
            {refLot !== null ? ` (lot size ${refLot})` : ""}; each row labels its estimate basis.
          </>
        )}
      </p>
      {unsavedTierChange && (
        <p className="text-data font-semibold text-warn" role="status">
          You have an unsaved tier change above — this preview reflects the server-reported tier
          in the header line. Save the limits to preview the new tier.
        </p>
      )}

      {loading && !feasibility && !error && <SkeletonRows rows={4} />}

      {error && !feasibility && (
        <PanelError message={`Tier feasibility unavailable: ${error}`} onRetry={onRetry} />
      )}

      {error && feasibility && (
        <div role="alert" className="text-xs text-loss">
          Refresh failed: {error} (showing previous values)
        </div>
      )}

      {feasibility && items.length === 0 && !loading && (
        <EmptyState
          title="No strategies evaluated"
          description="The feasibility endpoint returned no strategy rows for the current capital and tier. Nothing can be sized until strategies are evaluated."
        />
      )}

      {feasibility && items.length > 0 && (
        <>
          {zeroLotCount > 0 && (
            <p className="rounded-md border border-warn-border bg-warn-bg px-3 py-2 text-xs text-warn">
              {zeroLotCount} strateg{zeroLotCount === 1 ? "y" : "ies"} below size to{" "}
              <strong>0 lots</strong> at the current budget — candidate generation will return
              nothing for them until capital or the tier budget changes.
            </p>
          )}
          {unknownCount > 0 && (
            <p className="rounded-md border border-terminal-border bg-terminal-surface px-3 py-2 text-xs text-terminal-secondary">
              {unknownCount} strateg{unknownCount === 1 ? "y has" : "ies have"} no honest 1-lot
              estimate yet — feasibility is <strong>unknown</strong> (not zero lots) and sizing
              fails closed until an estimate exists.
            </p>
          )}
          <div
            className="overflow-x-auto rounded border border-terminal-border"
            tabIndex={0}
            role="region"
            aria-label="Per-strategy sizing feasibility table (scrollable)"
          >
            <Table
              caption="Per-strategy sizing feasibility at the current capital, tier and per-trade risk budget, with reasons for zero-lot outcomes."
              className="min-w-[640px]"
            >
              <TableHead>
                <Tr>
                  <Th scope="col" className="">Strategy</Th>
                  <Th scope="col" className="">1-lot max loss</Th>
                  <Th scope="col" className="">Lots feasible</Th>
                  <Th scope="col" className="">Verdict</Th>
                  <Th scope="col" className="">Reason</Th>
                </Tr>
              </TableHead>
              <tbody className="divide-y divide-terminal-border">
                {items.map((item, idx) => {
                  const { lots, kind } = itemVerdict(item);
                  const feasible = kind === "feasible";
                  const minLot = n(item.min_lot_max_loss_inr);
                  const name = item.display_name || item.strategy_code || `Strategy ${idx + 1}`;
                  return (
                    <Tr key={`${item.strategy_code ?? name}-${idx}`} className={feasible ? "" : "text-terminal-muted"}>
                      <Th scope="row" className="text-left font-semibold text-terminal-text">
                        {name}
                        {item.display_name && item.strategy_code && (
                          <span className="block text-data font-normal text-terminal-muted">
                            {item.strategy_code}
                          </span>
                        )}
                      </Th>
                      <Td className="">
                        {minLot !== null ? (
                          <span className={feasible ? "text-terminal-text" : "text-loss font-semibold"}>
                            {formatInr(Math.abs(minLot), 0)}
                          </span>
                        ) : (
                          <span className="font-semibold text-warn">Unavailable</span>
                        )}
                        <span className="block text-data font-normal text-terminal-muted">
                          {estimateBasisLabel(item.estimate_basis)}
                        </span>
                      </Td>
                      <Td className="">
                        {lots !== null ? (
                          <span className={feasible ? "font-semibold text-profit" : "font-semibold text-loss"}>
                            {lots}
                          </span>
                        ) : (
                          <span className="font-semibold text-warn">Unknown</span>
                        )}
                      </Td>
                      <Td className="">
                        {kind === "feasible" ? (
                          <StatusPill tone="profit">
                            Feasible — {lots !== null ? `${lots} lot${lots === 1 ? "" : "s"}` : "lots available"}
                          </StatusPill>
                        ) : kind === "zero-lots" ? (
                          <StatusPill tone="loss">0 lots — does not fit budget</StatusPill>
                        ) : (
                          <StatusPill tone="warn">Unknown — estimate unavailable</StatusPill>
                        )}
                      </Td>
                      <Td className="font-sans text-terminal-secondary">
                        {itemReason(item, budget)}
                      </Td>
                    </Tr>
                  );
                })}
              </tbody>
            </Table>
          </div>
          <p className="text-data text-terminal-muted">
            Lots feasible is the risk-budget cap for a 1-lot structure (per-trade budget ÷ 1-lot
            max loss, floored) as reported by the server; margin and liquidity gates can still
            reduce actual sizing.
          </p>
        </>
      )}
    </section>
  );
}
