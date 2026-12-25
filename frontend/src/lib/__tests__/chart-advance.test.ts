import { describe, expect, it } from "vitest";
import {
  candleCountdownSec,
  fibLevels,
  ghostColor,
  ghostGeometry,
  heikinAshi,
  indicatorSetParam,
  logicalIndexToTime,
  mergePrefs,
  nextCandleEligible,
  priceToY,
  probabilityPercents,
  sparklinePoints,
  timeToLogicalIndex,
  yToPrice,
  DEFAULT_PREFS,
  type CleanCandle,
  type NextCandlePrediction,
} from "@/lib/chart-advance";

const c = (timeSec: number, o: number, h: number, l: number, cl: number): CleanCandle => ({
  timeSec,
  open: o,
  high: h,
  low: l,
  close: cl,
  volume: 10,
});

describe("heikinAshi", () => {
  it("transforms with HA open seeded from first bar then recursive", () => {
    const ha = heikinAshi([c(0, 100, 110, 90, 105), c(300, 105, 115, 100, 112)]);
    // bar1: close=(100+110+90+105)/4=101.25 open=(100+105)/2=102.5
    expect(ha[0].close).toBeCloseTo(101.25);
    expect(ha[0].open).toBeCloseTo(102.5);
    expect(ha[0].high).toBe(110);
    expect(ha[0].low).toBe(90);
    // bar2: close=(105+115+100+112)/4=108 open=(102.5+101.25)/2=101.875
    expect(ha[1].close).toBeCloseTo(108);
    expect(ha[1].open).toBeCloseTo(101.875);
  });
  it("extends high/low to include HA open/close and handles empty", () => {
    expect(heikinAshi([])).toEqual([]);
    const ha = heikinAshi([c(0, 100, 101, 99, 100), c(300, 100, 100.5, 99.5, 100)]);
    expect(ha[1].high).toBeGreaterThanOrEqual(Math.max(ha[1].open, ha[1].close));
    expect(ha[1].low).toBeLessThanOrEqual(Math.min(ha[1].open, ha[1].close));
  });
});

describe("mergePrefs", () => {
  it("returns defaults for garbage", () => {
    expect(mergePrefs(null)).toEqual(DEFAULT_PREFS);
    expect(mergePrefs("nope")).toEqual(DEFAULT_PREFS);
    expect(mergePrefs(42).chartType).toBe("candles");
  });
  it("merges partial prefs, clamps height, caps MAs at 4, ghost default off", () => {
    const p = mergePrefs({
      chartType: "heikin-ashi",
      height: 5000,
      panes: { macd: true },
      mas: [
        { kind: "sma", period: 20, enabled: true },
        { kind: "ema", period: 9999, enabled: false },
        { kind: "ema", period: 9, enabled: true },
        { kind: "ema", period: 9, enabled: true },
        { kind: "ema", period: 9, enabled: true },
      ],
    });
    expect(p.chartType).toBe("heikin-ashi");
    expect(p.height).toBe(900);
    expect(p.panes.macd).toBe(true);
    expect(p.panes.volume).toBe(true); // untouched default kept
    expect(p.mas).toHaveLength(4);
    expect(p.mas[0]).toEqual({ kind: "sma", period: 20, enabled: true });
    expect(p.mas[1].period).toBe(DEFAULT_PREFS.mas[1].period); // invalid period -> default
    expect(p.ghostOptIn).toBe(false);
  });
  it("rejects unknown chart type", () => {
    expect(mergePrefs({ chartType: "renko" }).chartType).toBe("candles");
  });
});

describe("indicatorSetParam", () => {
  it("builds contract set string from prefs", () => {
    const p = mergePrefs({ panes: { macd: true, rsi: true, volume: true }, showBollinger: true });
    const s = indicatorSetParam(p);
    expect(s).toContain("ema:9");
    expect(s).toContain("rsi:14");
    expect(s).toContain("macd:12:26:9");
    expect(s).toContain("bollinger:20:2");
    expect(s).toContain("vwap_bands:1:2");
    expect(s).toContain("volume_ma:20");
    expect(s).not.toContain("supertrend");
  });
});

const pred = (over: Partial<NextCandlePrediction> = {}): NextCandlePrediction => ({
  target_start: "2026-12-24T04:05:00Z",
  p_up: 0.46,
  p_flat: 0.18,
  p_down: 0.36,
  range_band: [25300, 25420],
  close_band: [25340, 25390],
  expected_range_pts: 120,
  drivers: ["VWAP above"],
  calibrated: false,
  model_version: "v1",
  ...over,
});

describe("ghostGeometry / ghostColor", () => {
  it("body = close band, wick = range band, intensity from edge", () => {
    const g = ghostGeometry(pred())!;
    expect(g.bodyTop).toBe(25390);
    expect(g.bodyBottom).toBe(25340);
    expect(g.wickTop).toBe(25420);
    expect(g.wickBottom).toBe(25300);
    expect(g.direction).toBe("up");
    expect(g.intensity).toBeCloseTo(0.1);
  });
  it("near 50/50 is flat/grey; strong edge is saturated but translucent", () => {
    const flat = ghostGeometry(pred({ p_up: 0.41, p_down: 0.4, p_flat: 0.19 }))!;
    expect(flat.direction).toBe("flat");
    expect(ghostColor(flat).fill).toContain("100,116,139");
    const strong = ghostGeometry(pred({ p_up: 0.9, p_down: 0.05, p_flat: 0.05 }))!;
    expect(strong.direction).toBe("up");
    expect(strong.intensity).toBeCloseTo(0.85);
    const alpha = Number(ghostColor(strong).fill.match(/,([\d.]+)\)$/)![1]);
    expect(alpha).toBeLessThan(0.5); // never a solid real candle
    const down = ghostGeometry(pred({ p_up: 0.2, p_down: 0.6 }))!;
    expect(down.direction).toBe("down");
    expect(ghostColor(down).fill).toContain("225,29,72");
  });
  it("returns null on missing/invalid bands (no invented candle)", () => {
    expect(ghostGeometry(pred({ close_band: null }))).toBeNull();
    expect(ghostGeometry(pred({ range_band: null }))).toBeNull();
    expect(ghostGeometry(pred({ close_band: [NaN, 1] }))).toBeNull();
  });
  it("normalises reversed bands and extends wick over body", () => {
    const g = ghostGeometry(pred({ close_band: [25400, 25350], range_band: [25380, 25360] }))!;
    expect(g.bodyTop).toBe(25400);
    expect(g.wickTop).toBe(25400);
    expect(g.wickBottom).toBe(25350);
  });
});

describe("probabilityPercents", () => {
  it("sums to exactly 100", () => {
    expect(probabilityPercents({ p_up: 0.46, p_flat: 0.18, p_down: 0.36 })).toEqual({
      up: 46,
      flat: 18,
      down: 36,
    });
    const t = probabilityPercents({ p_up: 1 / 3, p_flat: 1 / 3, p_down: 1 / 3 });
    expect(t.up + t.flat + t.down).toBe(100);
    expect(probabilityPercents({ p_up: 0, p_flat: 0, p_down: 0 })).toEqual({ up: 0, flat: 0, down: 0 });
  });
});

describe("nextCandleEligible", () => {
  it("NIFTY 5m/15m only, with 1m noise explanation", () => {
    expect(nextCandleEligible("NIFTY", "5m").eligible).toBe(true);
    expect(nextCandleEligible("NIFTY", "15m").eligible).toBe(true);
    expect(nextCandleEligible("NIFTY", "1m").reason).toMatch(/noise/);
    expect(nextCandleEligible("BANKNIFTY", "5m").eligible).toBe(false);
    expect(nextCandleEligible("NIFTY", "1D").eligible).toBe(false);
  });
});

describe("drawing coordinate conversion", () => {
  const times = [0, 300, 600, 900];
  it("time <-> logical round-trips, including next slot extrapolation", () => {
    expect(timeToLogicalIndex(times, 600)).toBe(2);
    expect(timeToLogicalIndex(times, 450)).toBeCloseTo(1.5);
    expect(timeToLogicalIndex(times, 1200)).toBeCloseTo(4); // ghost slot
    expect(logicalIndexToTime(times, 4)).toBeCloseTo(1200);
    expect(logicalIndexToTime(times, timeToLogicalIndex(times, 750)!)).toBeCloseTo(750);
    expect(timeToLogicalIndex([], 0)).toBeNull();
  });
  it("price <-> y round-trips", () => {
    const y = priceToY(105, 100, 200, 110, 100)!;
    expect(y).toBeCloseTo(150);
    expect(yToPrice(y, 100, 200, 110, 100)).toBeCloseTo(105);
    expect(priceToY(105, 100, 200, 100, 100)).toBeNull();
  });
  it("fib levels span the two anchor prices", () => {
    const lv = fibLevels(100, 200);
    expect(lv[0]).toEqual({ level: 0, price: 100 });
    expect(lv[lv.length - 1]).toEqual({ level: 1, price: 200 });
    expect(lv.find((l) => l.level === 0.5)!.price).toBe(150);
  });
});

describe("misc", () => {
  it("countdown to candle close", () => {
    expect(candleCountdownSec(1000, "5m", 1120)).toBe(180);
    expect(candleCountdownSec(1000, "5m", 2000)).toBe(0);
    expect(candleCountdownSec(1000, "1D", 1120)).toBeNull();
    expect(candleCountdownSec(null, "5m", 1120)).toBeNull();
  });
  it("sparkline points", () => {
    expect(sparklinePoints([1])).toBe("");
    expect(sparklinePoints([1, 2, 3], 20, 10).split(" ")).toHaveLength(3);
    expect(sparklinePoints([5, 5, 5])).not.toBe(""); // flat series still draws
  });
});
