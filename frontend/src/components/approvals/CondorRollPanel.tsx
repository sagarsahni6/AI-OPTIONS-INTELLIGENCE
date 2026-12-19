"use client";

import React from "react";
import { PayoffChart, type PayoffLegInput } from "@/components/charts/PayoffChart";
import { StatusPill } from "@/components/common/ui";
import { formatInr } from "@/lib/format";

/**
 * Condor roll approval card (Phase C4).
 *
 * A proposal is a condor roll when its `adjustment` block carries
 * rule === "ROLL_TESTED_SIDE". The backend is adding that structured block
 * in parallel; until it lands, staged rolls carry
 * analysis_snapshot.adjustment_rule / source_basket_id instead, so both
 * shapes are read defensively and every missing numeric field renders
 * "Unavailable" — never invented.
 *
 * Before/after payoff mini-charts render ONLY when the payload carries
 * complete leg sets for BOTH states (adjustment.before_legs /
 * adjustment.after_legs). The proposal's own legs_payload holds just the
 * two roll legs (close tested short, open new short), which is not the
 * full post-roll position — drawing a position curve from it would
 * misrepresent the trade, so it is never used as a payoff state.
 */

export interface RollLegLike {
  trading_symbol?: string;
  option_type?: string;
  side?: string;
  strike_price?: string | number | null;
  strike?: string | number | null;
  entry_price?: string | number | null;
  price?: string | number | null;
  premium?: string | number | null;
  quantity?: number | string | null;
  lot_size?: number | string | null;
}

export interface ProposalAdjustment {
  rule?: string | null;
  tested_strike?: string | number | null;
  tested_option_type?: string | null;
  tested_symbol?: string | null;
  tested_short_symbol?: string | null;
  tested_trading_symbol?: string | null;
  short_delta?: string | number | null;
  roll_credit_inr?: string | number | null;
  original_credit_inr?: string | number | null;
  max_loss_before_inr?: string | number | null;
  max_loss_after_inr?: string | number | null;
  rolls_used?: number | string | null;
  max_rolls?: number | string | null;
  basket_id?: string | null;
  trigger_reason?: string | null;
  new_strikes?: Array<string | number | null> | string | null;
  new_trading_symbols?: Array<string | null> | null;
  before_legs?: RollLegLike[] | null;
  after_legs?: RollLegLike[] | null;
  legs_before?: RollLegLike[] | null;
  legs_after?: RollLegLike[] | null;
}

export interface RollProposalLike {
  adjustment?: ProposalAdjustment | null;
  legs_payload?: RollLegLike[] | null;
  analysis_snapshot?: {
    adjustment?: ProposalAdjustment | null;
    adjustment_rule?: string | null;
    source_basket_id?: string | null;
    trigger_reason?: string | null;
  } | null;
}

export interface RollAdjustmentView {
  isRoll: boolean;
  adjustment: ProposalAdjustment;
}

function n(v: string | number | null | undefined): number | null {
  if (v === null || v === undefined || v === "") return null;
  const num = Number(v);
  return Number.isFinite(num) ? num : null;
}

function isRollRule(rule: string | null | undefined): boolean {
  return (rule ?? "").toUpperCase() === "ROLL_TESTED_SIDE";
}

/** Normalise the roll adjustment from whichever payload shape carried it. */
export function getRollAdjustment(proposal: RollProposalLike): RollAdjustmentView {
  const snap = proposal.analysis_snapshot ?? {};
  const fromTop = proposal.adjustment ?? null;
  const fromSnap = snap.adjustment ?? null;
  const base: ProposalAdjustment = { ...(fromSnap ?? {}), ...(fromTop ?? {}) };
  const rule = base.rule ?? snap.adjustment_rule ?? null;
  const adjustment: ProposalAdjustment = {
    ...base,
    rule,
    basket_id: base.basket_id ?? snap.source_basket_id ?? null,
    trigger_reason: base.trigger_reason ?? snap.trigger_reason ?? null,
  };
  return { isRoll: isRollRule(rule), adjustment };
}

function testedStrikeLabel(adj: ProposalAdjustment): string {
  const strike = n(adj.tested_strike);
  const type = (adj.tested_option_type ?? "").toUpperCase();
  const symbol =
    adj.tested_trading_symbol ?? adj.tested_symbol ?? adj.tested_short_symbol ?? null;
  if (strike !== null) {
    return `${strike.toLocaleString("en-IN")}${type ? ` ${type}` : ""}${symbol ? ` (${symbol})` : ""}`;
  }
  if (symbol) return symbol;
  return "Unavailable";
}

function rollCreditLabel(adj: ProposalAdjustment): string {
  const roll = n(adj.roll_credit_inr);
  const original = n(adj.original_credit_inr);
  if (roll === null) return "Unavailable";
  const kind = roll < 0 ? "net debit" : "net credit";
  const base = `${formatInr(roll, 0, { signed: true })} (${kind})`;
  if (original === null) return `${base} · original credit Unavailable`;
  if (original === 0) return `${base} · original credit ${formatInr(0, 0)}`;
  const pct = (roll / Math.abs(original)) * 100;
  return `${base} = ${pct.toFixed(1)}% of original credit ${formatInr(original, 0)}`;
}

/** Max-loss magnitudes: payloads may sign them either way; compare sizes. */
function maxLossLabel(adj: ProposalAdjustment): {
  text: string;
  deltaText: string | null;
  deltaTone: string;
} {
  const before = n(adj.max_loss_before_inr);
  const after = n(adj.max_loss_after_inr);
  if (before === null || after === null) {
    return {
      text: `Before ${before === null ? "Unavailable" : formatInr(Math.abs(before), 0)} → After ${
        after === null ? "Unavailable" : formatInr(Math.abs(after), 0)
      }`,
      deltaText: null,
      deltaTone: "text-terminal-text",
    };
  }
  const b = Math.abs(before);
  const a = Math.abs(after);
  const delta = a - b;
  const deltaText =
    delta > 0
      ? `▲ +${formatInr(delta, 0)} more max risk after the roll`
      : delta < 0
        ? `▼ −${formatInr(Math.abs(delta), 0)} less max risk after the roll`
        : "— max risk unchanged by the roll";
  return {
    text: `${formatInr(b, 0)} → ${formatInr(a, 0)}`,
    deltaText,
    deltaTone: delta > 0 ? "text-loss" : delta < 0 ? "text-profit" : "text-terminal-text",
  };
}

function rollsUsedLabel(adj: ProposalAdjustment): string {
  const used = n(adj.rolls_used);
  const max = n(adj.max_rolls);
  if (used === null) return "Unavailable";
  if (max === null) return `${used} used (max rolls Unavailable)`;
  return used >= max
    ? `${used} of ${max} — no further rolls allowed`
    : `${used} of ${max} — ${max - used} roll(s) remaining`;
}

function toPayoffLegs(legs: RollLegLike[] | null | undefined): PayoffLegInput[] | null {
  if (!Array.isArray(legs) || legs.length < 2) return null;
  const out: PayoffLegInput[] = [];
  for (const leg of legs) {
    const sym = (leg.trading_symbol ?? "").toUpperCase();
    let opt = (leg.option_type ?? "").toUpperCase();
    if (opt !== "CE" && opt !== "PE") {
      if (sym.endsWith("CE")) opt = "CE";
      else if (sym.endsWith("PE")) opt = "PE";
      else return null; // incomplete state — never draw a partial curve
    }
    const strike = n(leg.strike_price ?? leg.strike);
    const premium = n(leg.entry_price ?? leg.price ?? leg.premium);
    const side = (leg.side ?? "").toUpperCase();
    if (strike === null || strike <= 0 || premium === null || (side !== "BUY" && side !== "SELL")) {
      return null;
    }
    const qty = n(leg.quantity ?? leg.lot_size) ?? 1;
    out.push({
      option_type: opt,
      side,
      strike_price: strike,
      entry_price: premium,
      lot_size: qty > 0 ? qty : 1,
    });
  }
  return out.length >= 2 ? out : null;
}

function Unavailable() {
  return <span className="font-semibold text-warn">Unavailable</span>;
}

function FactRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5">
      <dt className="text-terminal-muted">{label}</dt>
      <dd className="font-semibold text-terminal-text text-right">{children}</dd>
    </div>
  );
}

/** Dedicated roll panel rendered inside the proposal card for roll proposals. */
export function CondorRollPanel({ proposal }: { proposal: RollProposalLike }) {
  const { isRoll, adjustment: adj } = getRollAdjustment(proposal);
  if (!isRoll) return null;

  const delta = n(adj.short_delta);
  const maxLoss = maxLossLabel(adj);
  const beforeLegs = toPayoffLegs(adj.before_legs ?? adj.legs_before);
  const afterLegs = toPayoffLegs(adj.after_legs ?? adj.legs_after);
  const showCharts = beforeLegs !== null && afterLegs !== null;

  const newStrikeList = Array.isArray(adj.new_strikes)
    ? adj.new_strikes.filter((s) => s !== null && s !== "").map((s) => String(s))
    : typeof adj.new_strikes === "string" && adj.new_strikes
      ? [adj.new_strikes]
      : [];
  const newSymbolList = Array.isArray(adj.new_trading_symbols)
    ? adj.new_trading_symbols.filter((s): s is string => Boolean(s))
    : [];
  const newStrikes =
    newStrikeList.length > 0 || newSymbolList.length > 0
      ? [
          newStrikeList.length > 0 ? newStrikeList.join(", ") : null,
          newSymbolList.length > 0 ? `(${newSymbolList.join(", ")})` : null,
        ]
          .filter(Boolean)
          .join(" ")
      : null;
  const legs = Array.isArray(proposal.legs_payload) ? proposal.legs_payload : [];
  const closingLegs = legs.filter((l) => (l.side ?? "").toUpperCase() === "BUY");
  const openingLegs = legs.filter((l) => (l.side ?? "").toUpperCase() === "SELL");

  return (
    <section
      aria-label="Condor roll details"
      className="rounded-md border border-warn-border bg-warn-bg/40 p-3 space-y-2.5 text-xs font-mono tabular-nums"
    >
      <div className="flex flex-wrap items-center gap-1.5">
        <StatusPill tone="warn">CONDOR ROLL — ROLL_TESTED_SIDE</StatusPill>
        {adj.basket_id && <StatusPill tone="neutral">Basket {adj.basket_id}</StatusPill>}
        {adj.trigger_reason && <StatusPill tone="info">Trigger: {adj.trigger_reason}</StatusPill>}
      </div>
      <p className="font-sans text-terminal-secondary">
        This proposal rolls the tested short side of an open condor further out. Approving it
        closes the tested short leg and opens a new short leg — review exactly what changes
        below before deciding.
      </p>

      <dl className="space-y-1">
        <FactRow label="Tested strike">
          {testedStrikeLabel(adj) === "Unavailable" ? <Unavailable /> : testedStrikeLabel(adj)}
        </FactRow>
        <FactRow label="Short-leg delta">
          {delta === null ? <Unavailable /> : delta.toFixed(2)}
        </FactRow>
        <FactRow label="Roll credit vs original">
          {rollCreditLabel(adj) === "Unavailable" ? <Unavailable /> : rollCreditLabel(adj)}
        </FactRow>
        <FactRow label="Max loss before → after">
          <span>
            {maxLoss.text}
            {maxLoss.deltaText && (
              <span className={`block font-semibold ${maxLoss.deltaTone}`}>{maxLoss.deltaText}</span>
            )}
          </span>
        </FactRow>
        <FactRow label="Rolls used">
          {rollsUsedLabel(adj) === "Unavailable" ? <Unavailable /> : rollsUsedLabel(adj)}
        </FactRow>
        <FactRow label="New short strike(s)">
          {newStrikes ? (
            newStrikes
          ) : openingLegs.length > 0 ? (
            openingLegs.map((l) => l.trading_symbol ?? "Unavailable").join(", ")
          ) : (
            <Unavailable />
          )}
        </FactRow>
        {closingLegs.length > 0 && (
          <FactRow label="Closing leg(s)">
            {closingLegs.map((l) => l.trading_symbol ?? "Unavailable").join(", ")}
          </FactRow>
        )}
      </dl>

      {showCharts ? (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <div className="space-y-1">
            <div className="text-data font-semibold text-terminal-muted">
              PAYOFF BEFORE ROLL (expiry, payload legs)
            </div>
            <PayoffChart legs={beforeLegs} height={110} />
          </div>
          <div className="space-y-1">
            <div className="text-data font-semibold text-terminal-muted">
              PAYOFF AFTER ROLL (expiry, payload legs)
            </div>
            <PayoffChart legs={afterLegs} height={110} />
          </div>
        </div>
      ) : (
        <p className="font-sans text-data text-terminal-muted">
          Before/after payoff curves: Unavailable — this payload does not carry complete leg
          sets for both states, so no curve is drawn. Use the numeric max-loss comparison above.
        </p>
      )}
    </section>
  );
}

/**
 * Roll facts restated inside ConfirmAction dialogs (approve-only, live and
 * reject) so the decision is made on the same numbers shown on the card.
 * Returns null for non-roll proposals.
 */
export function RollConfirmFacts({ proposal }: { proposal: RollProposalLike }) {
  const { isRoll, adjustment: adj } = getRollAdjustment(proposal);
  if (!isRoll) return null;
  const maxLoss = maxLossLabel(adj);
  const delta = n(adj.short_delta);
  return (
    <div className="rounded-md border border-warn-border bg-warn-bg/40 px-3 py-2 space-y-1.5">
      <div className="font-semibold text-warn">
        Condor roll (ROLL_TESTED_SIDE) — facts restated
      </div>
      <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 font-mono tabular-nums">
        <dt className="text-terminal-muted">Tested strike</dt>
        <dd className="font-semibold text-terminal-text text-right">{testedStrikeLabel(adj)}</dd>
        <dt className="text-terminal-muted">Short-leg delta</dt>
        <dd className="text-right">{delta === null ? "Unavailable" : delta.toFixed(2)}</dd>
        <dt className="text-terminal-muted">Roll credit</dt>
        <dd className="text-right">{rollCreditLabel(adj)}</dd>
        <dt className="text-terminal-muted">Max loss before → after</dt>
        <dd className="text-right">
          {maxLoss.text}
          {maxLoss.deltaText && (
            <span className={`block font-semibold ${maxLoss.deltaTone}`}>{maxLoss.deltaText}</span>
          )}
        </dd>
        <dt className="text-terminal-muted">Rolls used</dt>
        <dd className="text-right">{rollsUsedLabel(adj)}</dd>
        {adj.basket_id && (
          <>
            <dt className="text-terminal-muted">Basket</dt>
            <dd className="text-right">{adj.basket_id}</dd>
          </>
        )}
      </dl>
    </div>
  );
}
