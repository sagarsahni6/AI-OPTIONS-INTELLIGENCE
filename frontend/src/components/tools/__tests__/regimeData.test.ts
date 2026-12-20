import { describe, expect, it } from "vitest";
import {
  normalizeRegimeCurrent,
  normalizeRegimeHistory,
  normalizeSuitability,
} from "../regimeData";

describe("normalizeRegimeCurrent", () => {
  it("maps probabilities, drivers and inputs with numeric strings", () => {
    const current = normalizeRegimeCurrent({
      underlying: "NIFTY",
      timeframe: "5m",
      status: "OK",
      lab_regime: "TREND_UP",
      platform_regime: "BULLISH_TREND",
      base_regime: "BULLISH_TREND",
      bias: "BULLISH",
      directional_lean: "TREND_UP",
      probabilities: { TREND_UP: "0.72", TREND_DOWN: 0.05, RANGE: 0.1, HIGH_VOL: 0.08, EVENT: 0.05 },
      scores: { TREND_UP: 83, TREND_DOWN: 3, RANGE: 0, HIGH_VOL: 0, EVENT: 0 },
      drivers: [
        { input: "adx_14", value: 32, effect: "+TREND_UP 14.2", note: "ADX confirms" },
      ],
      unavailable_inputs: ["atr_pctile"],
      inputs: {
        base_regime: "BULLISH_TREND",
        trend_strength: "78",
        adx_14: 32,
        plus_di: 34,
        minus_di: 12,
        atr_pctile: null,
        atr_pctile_status: "INSUFFICIENT_HISTORY",
        breadth_score: 55,
        breadth_provenance: "LIVE",
        days_until_event: 0,
        event_risk_active: true,
        event_titles: ["RBI MPC decision"],
      },
      model_version: "regime-lab-v1",
      calibrated: false,
      snapshot_ts: "2026-12-19T04:00:00Z",
    });
    expect(current.labRegime).toBe("TREND_UP");
    expect(current.probabilities.TREND_UP).toBe(0.72);
    expect(current.probabilities.EVENT).toBe(0.05);
    expect(current.calibrated).toBe(false);
    expect(current.drivers).toEqual([
      { input: "adx_14", value: "32", effect: "+TREND_UP 14.2", note: "ADX confirms" },
    ]);
    const atrRow = current.inputRows.find((r) => r.key === "atr_pctile");
    expect(atrRow?.display).toBeNull();
    expect(atrRow?.detail).toContain("Insufficient snapshot history");
    const eventRow = current.inputRows.find((r) => r.key === "events");
    expect(eventRow?.display).toBe("today");
    expect(eventRow?.detail).toContain("RBI MPC decision");
  });

  it("keeps probabilities null on INSUFFICIENT_DATA instead of fabricating", () => {
    const current = normalizeRegimeCurrent({
      status: "INSUFFICIENT_DATA",
      lab_regime: "INSUFFICIENT_DATA",
      probabilities: { TREND_UP: null, TREND_DOWN: null, RANGE: null, HIGH_VOL: null, EVENT: null },
      inputs: {},
    });
    expect(current.status).toBe("INSUFFICIENT_DATA");
    expect(Object.values(current.probabilities)).toEqual([null, null, null, null, null]);
    expect(current.inputRows.every((r) => r.display === null || r.key === "base_regime")).toBe(
      true
    );
  });

  it("defaults every bucket when the backend omits probabilities", () => {
    const current = normalizeRegimeCurrent({});
    expect(Object.keys(current.probabilities)).toHaveLength(5);
    expect(current.labRegime).toBe("INSUFFICIENT_DATA");
    expect(current.calibrated).toBeNull();
  });
});

describe("normalizeRegimeHistory", () => {
  it("extracts the top probability for the recorded lab regime", () => {
    const history = normalizeRegimeHistory({
      underlying: "NIFTY",
      days: 7,
      count: 1,
      note: null,
      snapshots: [
        {
          id: "abc",
          snapshot_ts: "2026-12-19T04:00:00Z",
          timeframe: "5m",
          lab_regime: "RANGE",
          platform_regime: "SIDEWAYS_RANGE",
          bias: "NEUTRAL",
          probabilities: { TREND_UP: 0.1, TREND_DOWN: 0.08, RANGE: 0.6, HIGH_VOL: 0.12, EVENT: 0.1 },
          source: "SCAN",
          model_version: "regime-lab-v1",
        },
      ],
    });
    expect(history.count).toBe(1);
    expect(history.snapshots[0].topProbability).toBe(0.6);
    expect(history.snapshots[0].source).toBe("SCAN");
  });

  it("passes the empty-history note through", () => {
    const history = normalizeRegimeHistory({
      snapshots: [],
      note: "No recorded snapshots yet — snapshots accrue from scans and Regime Lab visits.",
    });
    expect(history.count).toBe(0);
    expect(history.note).toContain("No recorded snapshots yet");
  });
});

describe("normalizeSuitability", () => {
  it("maps cells, keeps INSUFFICIENT_DATA flags and orders by evidence", () => {
    const matrix = normalizeSuitability({
      buckets: ["TREND_UP", "TREND_DOWN", "RANGE", "HIGH_VOL", "EVENT"],
      min_cell_n: 30,
      mapping_note: "note",
      excluded_unknown_regime: 2,
      shadow_settled_total: 40,
      backtest_trades_total: 3,
      backtest_synthetic_trades: 2,
      strategies: [
        {
          strategy_code: "LONG_PUT_MOMENTUM",
          cells: {},
          backtest_cells: {},
        },
        {
          strategy_code: "LONG_CALL_MOMENTUM",
          cells: {
            TREND_UP: {
              n: 30,
              n_with_r: 30,
              n_with_pnl: 30,
              n_synthetic: 0,
              expectancy_r: "0.5",
              expectancy_inr: 50,
              win_rate: 0.6667,
              profit_factor_r: 4,
              data_status: "OK",
            },
            RANGE: {
              n: 5,
              n_with_r: 5,
              expectancy_r: 0.2,
              expectancy_inr: 10,
              win_rate: 1,
              profit_factor_r: null,
              data_status: "INSUFFICIENT_DATA",
            },
          },
          backtest_cells: {
            TREND_UP: {
              n: 2,
              n_with_r: 0,
              n_synthetic: 2,
              expectancy_r: null,
              expectancy_inr: 25,
              win_rate: 0.5,
              profit_factor_r: null,
              data_status: "INSUFFICIENT_DATA",
            },
          },
        },
      ],
    });
    expect(matrix.minCellN).toBe(30);
    expect(matrix.excludedUnknownRegime).toBe(2);
    // Evidence-first ordering: LONG_CALL_MOMENTUM (35 settled) leads.
    expect(matrix.strategies[0].strategyCode).toBe("LONG_CALL_MOMENTUM");
    const up = matrix.strategies[0].cells.TREND_UP;
    expect(up.expectancyR).toBe(0.5);
    expect(up.dataStatus).toBe("OK");
    const range = matrix.strategies[0].cells.RANGE;
    expect(range.dataStatus).toBe("INSUFFICIENT_DATA");
    expect(range.profitFactorR).toBeNull();
    const bt = matrix.strategies[0].backtestCells.TREND_UP;
    expect(bt.expectancyR).toBeNull();
    expect(bt.nSynthetic).toBe(2);
    // Missing buckets default to honest empty cells.
    expect(matrix.strategies[0].cells.HIGH_VOL.n).toBeNull();
    expect(matrix.strategies[0].cells.HIGH_VOL.dataStatus).toBe("INSUFFICIENT_DATA");
  });

  it("defaults min_cell_n to 30 when omitted", () => {
    const matrix = normalizeSuitability({ strategies: [] });
    expect(matrix.minCellN).toBe(30);
    expect(matrix.strategies).toEqual([]);
  });
});
