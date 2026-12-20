import { describe, expect, it } from "vitest";
import { bandLabel, normalizeGexProfile, normalizeGexSimulation } from "../gexData";
import type { GexSimulationResponse, GexVisualizerProfileResponse } from "@/types/v2";

const rawProfile: GexVisualizerProfileResponse = {
  underlying_name: "NIFTY",
  expiry_date: "2026-12-24",
  available_expiries: ["2026-12-24", "2026-12-31"],
  spot_price: "24520.5",
  atm_strike: "24500",
  snapshot_ts_utc: "2026-12-20T04:00:00+00:00",
  provenance: "PAPER",
  total_net_gex_cr: -123.45,
  gross_gex_cr: 900.1,
  gex_at_spot_cr: -100.2,
  gamma_flip_level: "24380.25",
  flip_method: "SPOT_SWEPT_CUMULATIVE_GAMMA",
  dealer_regime: "NEGATIVE_GAMMA_ACCELERATION",
  intraday_bias_signal: "TREND_MOMENTUM",
  excluded_legs: 3,
  strike_profile: [
    {
      strike_price: "25000",
      ce_oi: 90000,
      pe_oi: 4000,
      call_gex_cr: 350.5,
      put_gex_cr: -15.6,
      net_gex_cr: 334.9,
      ce_lot_size: 65,
      pe_lot_size: 65,
    },
    {
      strike_price: "24000",
      ce_oi: 5000,
      pe_oi: 80000,
      call_gex_cr: 19.5,
      put_gex_cr: -311.9,
      net_gex_cr: -292.4,
      ce_lot_size: 65,
      pe_lot_size: 65,
    },
  ],
  cumulative_gamma_profile: [
    { spot: "24000.0", gex_cr: -200 },
    { spot: "25000.0", gex_cr: 150 },
  ],
  zero_dte_strike_inputs: {
    iron_fly_center_strike: "24500",
    recommended_short_call_strike: "25000",
    recommended_short_put_strike: "24000",
  },
  call_wall_oi: { strike_price: "25000", ce_oi: 90000 },
  put_wall_oi: { strike_price: "24000", pe_oi: 80000 },
  call_wall_gex: { strike_price: "25000", call_gex_cr: 350.5 },
  put_wall_gex: { strike_price: "24000", put_gex_cr: -311.9 },
  max_pain: {
    strike: "24500",
    scope: "FULL_CHAIN",
    units: "INR",
    curve: [
      { settle: "24000", payout_index: 5000, payout_inr: 325000 },
      { settle: "24500", payout_index: 1000, payout_inr: 65000 },
    ],
  },
  gex_units: "INR_CRORE_PER_1PCT_MOVE",
  may_gate_trades: false,
};

describe("normalizeGexProfile", () => {
  it("converts string numerics and sorts bars by strike", () => {
    const p = normalizeGexProfile(rawProfile);
    expect(p.spot).toBe(24520.5);
    expect(p.atmStrike).toBe(24500);
    expect(p.gammaFlipLevel).toBe(24380.25);
    expect(p.bars.map((b) => b.strike)).toEqual([24000, 25000]);
    expect(p.bars[0].putGexCr).toBe(-311.9);
    expect(p.cumulative).toEqual([
      { spot: 24000, gexCr: -200 },
      { spot: 25000, gexCr: 150 },
    ]);
    expect(p.snapshotMs).toBe(Date.parse("2026-12-20T04:00:00+00:00"));
  });

  it("maps walls with their values", () => {
    const p = normalizeGexProfile(rawProfile);
    expect(p.callWallOi).toEqual({ strike: 25000, value: 90000 });
    expect(p.putWallOi).toEqual({ strike: 24000, value: 80000 });
    expect(p.callWallGex).toEqual({ strike: 25000, value: 350.5 });
    expect(p.putWallGex).toEqual({ strike: 24000, value: -311.9 });
  });

  it("keeps missing values null instead of fabricating defaults", () => {
    const p = normalizeGexProfile({
      ...rawProfile,
      gamma_flip_level: null,
      gex_at_spot_cr: null,
      call_wall_oi: null,
      max_pain: { strike: null, scope: null, units: "INDEX", curve: [] },
    });
    expect(p.gammaFlipLevel).toBeNull();
    expect(p.gexAtSpotCr).toBeNull();
    expect(p.callWallOi).toBeNull();
    expect(p.maxPain.strike).toBeNull();
    expect(p.maxPain.units).toBe("INDEX");
  });

  it("survives a null/empty payload with empty collections", () => {
    const p = normalizeGexProfile(null);
    expect(p.bars).toEqual([]);
    expect(p.cumulative).toEqual([]);
    expect(p.spot).toBeNull();
    expect(p.availableExpiries).toEqual([]);
    expect(p.maxPain.curve).toEqual([]);
  });

  it("drops strike rows with unparseable strikes", () => {
    const p = normalizeGexProfile({
      ...rawProfile,
      strike_profile: [
        { strike_price: "oops", ce_oi: 1, pe_oi: 1, call_gex_cr: 1, put_gex_cr: -1, net_gex_cr: 0 },
        ...rawProfile.strike_profile,
      ],
    });
    expect(p.bars).toHaveLength(2);
  });
});

describe("normalizeGexSimulation", () => {
  const rawSim: GexSimulationResponse = {
    status: "OK",
    reason: null,
    underlying_name: "NIFTY",
    expiry_date: "2026-12-24",
    spot_price: "24520.5",
    snapshot_ts_utc: "2026-12-20T04:00:00+00:00",
    provenance: "PAPER",
    spot_shift_pct: 1.0,
    spot_shifted: 24765.7,
    legs_used: 40,
    legs_excluded: 2,
    dealer_delta_now: 12000,
    dealer_delta_shifted: 9000,
    hedge_flow_units: 3000,
    hedge_flow_inr: 73561500,
    hedge_direction: "BUY",
    gex_now_cr: -100.2,
    gex_shifted_cr: -60.5,
    per_strike: [
      {
        strike_price: "24500",
        band: "SPOT_TO_PLUS_1PCT",
        dealer_delta_now: 5000,
        dealer_delta_shifted: 4000,
        hedge_flow_units: 1000,
        gex_now_cr: -40,
        gex_shifted_cr: -25,
      },
    ],
    bands: [{ band: "SPOT_TO_PLUS_1PCT", hedge_flow_units: 1000, gex_shifted_cr: -25, strikes: 1 }],
    assumptions: ["IV held constant"],
    may_gate_trades: false,
  };

  it("maps an OK simulation with direction and flow", () => {
    const s = normalizeGexSimulation(rawSim);
    expect(s.status).toBe("OK");
    expect(s.hedgeDirection).toBe("BUY");
    expect(s.hedgeFlowUnits).toBe(3000);
    expect(s.perStrike[0].strike).toBe(24500);
    expect(s.bands[0].band).toBe("SPOT_TO_PLUS_1PCT");
    expect(s.assumptions).toEqual(["IV held constant"]);
  });

  it("keeps UNAVAILABLE honest: no flow, no direction", () => {
    const s = normalizeGexSimulation({
      status: "UNAVAILABLE",
      reason: "NO_USABLE_LEGS",
      underlying_name: "NIFTY",
      expiry_date: "2026-12-24",
      spot_price: "24520.5",
      snapshot_ts_utc: "2026-12-20T04:00:00+00:00",
      provenance: "PAPER",
      spot_shift_pct: 1.0,
      legs_used: 0,
      legs_excluded: 4,
      assumptions: ["IV held constant"],
      may_gate_trades: false,
    });
    expect(s.status).toBe("UNAVAILABLE");
    expect(s.reason).toBe("NO_USABLE_LEGS");
    expect(s.hedgeFlowUnits).toBeNull();
    expect(s.hedgeDirection).toBeNull();
    expect(s.perStrike).toEqual([]);
  });

  it("treats an unknown status as UNAVAILABLE rather than OK", () => {
    const s = normalizeGexSimulation(null);
    expect(s.status).toBe("UNAVAILABLE");
    expect(s.spotShiftPct).toBe(0);
  });
});

describe("bandLabel", () => {
  it("labels known bands and humanises unknown ones", () => {
    expect(bandLabel("BELOW_MINUS_1PCT")).toBe("Below spot −1%");
    expect(bandLabel("SPOT_TO_PLUS_1PCT")).toBe("Spot to spot +1%");
    expect(bandLabel("SOME_NEW_BAND")).toBe("SOME NEW BAND");
  });
});
