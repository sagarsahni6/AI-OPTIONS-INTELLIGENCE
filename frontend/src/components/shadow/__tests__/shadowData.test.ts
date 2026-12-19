import { describe, expect, it } from "vitest";
import { normalizeSummary } from "../shadowData";

describe("normalizeSummary scalp gate", () => {
  it("maps scalp_gate rows with numeric strings", () => {
    const summary = normalizeSummary({
      total_candidates: 40,
      scalp_gate: [
        {
          strategy_code: "VWAP_BREAKOUT_SCALP",
          settled_samples: 12,
          required_samples: 30,
          net_expectancy_per_lot_inr: "84.50",
          proven: false,
        },
        {
          strategy_code: "EXPIRY_ZERO_DTE_DECAY",
          settled_samples: 31,
          required_samples: 30,
          net_expectancy_per_lot_inr: 120,
          proven: true,
        },
      ],
    });
    expect(summary.scalpGate).toHaveLength(2);
    expect(summary.scalpGate[0]).toEqual({
      strategyCode: "VWAP_BREAKOUT_SCALP",
      settledSamples: 12,
      requiredSamples: 30,
      netExpectancyPerLotInr: 84.5,
      proven: false,
    });
    expect(summary.scalpGate[1].proven).toBe(true);
  });

  it("defaults to an empty list when the backend omits scalp_gate", () => {
    const summary = normalizeSummary({ total_candidates: 0 });
    expect(summary.scalpGate).toEqual([]);
  });

  it("keeps missing expectancy null instead of fabricating a value", () => {
    const summary = normalizeSummary({
      scalp_gate: [{ strategy_code: "ORB_GAMMA_SCALP", settled_samples: 0 }],
    });
    expect(summary.scalpGate[0].netExpectancyPerLotInr).toBeNull();
    expect(summary.scalpGate[0].requiredSamples).toBe(30);
    expect(summary.scalpGate[0].proven).toBeNull();
  });
});
