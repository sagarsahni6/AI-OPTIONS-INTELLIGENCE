import { describe, expect, it } from "vitest";
import { niceTicks, payoffAt, rightTailSlope, type PayoffLegInput } from "@/components/charts/PayoffChart";

const longCall: PayoffLegInput[] = [
  { option_type: "CE", side: "BUY", strike_price: 25000, entry_price: 120, lot_size: 65 },
];

const ironCondor: PayoffLegInput[] = [
  { option_type: "PE", side: "BUY", strike_price: 24000, entry_price: 40, lot_size: 65 },
  { option_type: "PE", side: "SELL", strike_price: 24500, entry_price: 90, lot_size: 65 },
  { option_type: "CE", side: "SELL", strike_price: 25500, entry_price: 95, lot_size: 65 },
  { option_type: "CE", side: "BUY", strike_price: 26000, entry_price: 45, lot_size: 65 },
];

describe("payoffAt (expiry payoff math)", () => {
  it("long call: max loss is the premium debit at/below strike", () => {
    expect(payoffAt(longCall, 24000)).toBe(-120 * 65);
    expect(payoffAt(longCall, 25000)).toBe(-120 * 65);
  });

  it("long call: breakeven at strike + premium, gains above", () => {
    expect(payoffAt(longCall, 25120)).toBe(0);
    expect(payoffAt(longCall, 25300)).toBe((300 - 120) * 65);
  });

  it("short put: keeps premium above strike, loses below", () => {
    const shortPut: PayoffLegInput[] = [
      { option_type: "PE", side: "SELL", strike_price: 24500, entry_price: 90, lot_size: 65 },
    ];
    expect(payoffAt(shortPut, 25000)).toBe(90 * 65);
    expect(payoffAt(shortPut, 24000)).toBe((90 - 500) * 65);
  });

  it("iron condor: max gain is the net credit between the short strikes", () => {
    const netCredit = (-40 + 90 + 95 - 45) * 65;
    expect(payoffAt(ironCondor, 25000)).toBe(netCredit);
  });

  it("iron condor: max loss is wing width minus credit, capped on both tails", () => {
    const netCredit = (-40 + 90 + 95 - 45) * 65;
    const maxLoss = netCredit - 500 * 65;
    expect(payoffAt(ironCondor, 20000)).toBe(maxLoss);
    expect(payoffAt(ironCondor, 30000)).toBe(maxLoss);
    expect(payoffAt(ironCondor, 24000)).toBe(maxLoss);
    expect(payoffAt(ironCondor, 26000)).toBe(maxLoss);
  });

  it("skips legs with non-finite strike/premium instead of poisoning the curve", () => {
    const legs: PayoffLegInput[] = [
      ...longCall,
      { option_type: "CE", side: "BUY", strike_price: "oops", entry_price: 10, lot_size: 65 },
    ];
    expect(payoffAt(legs, 25300)).toBe((300 - 120) * 65);
  });
});

describe("rightTailSlope", () => {
  it("is positive for net long calls (uncapped gain), zero for a condor", () => {
    expect(rightTailSlope(longCall)).toBe(65);
    expect(rightTailSlope(ironCondor)).toBe(0);
  });

  it("is negative for a naked short call (uncapped loss)", () => {
    expect(
      rightTailSlope([{ option_type: "CE", side: "SELL", strike_price: 25000, entry_price: 100, lot_size: 65 }])
    ).toBe(-65);
  });
});

describe("niceTicks", () => {
  it("produces round-step ticks inside the range", () => {
    const ticks = niceTicks(-2632.5, 6500, 5);
    expect(ticks.length).toBeGreaterThan(0);
    for (const t of ticks) {
      expect(t).toBeGreaterThanOrEqual(-2632.5);
      expect(t).toBeLessThanOrEqual(6500);
    }
  });

  it("degenerates safely for empty ranges", () => {
    expect(niceTicks(5, 5, 4)).toEqual([5, 5]);
    expect(niceTicks(Number.NaN, 10, 4)).toEqual([Number.NaN, 10]);
  });
});
