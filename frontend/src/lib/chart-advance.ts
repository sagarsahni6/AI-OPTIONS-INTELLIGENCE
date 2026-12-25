/**
 * Pure logic for the advanced live chart (Phase 1–3 frontend).
 * No DOM / lightweight-charts imports here so every function is unit-testable.
 * Honesty rules baked in: predictions are probabilities, never a fake candle;
 * missing values stay null and render UNAVAILABLE upstream.
 */

export interface CleanCandle {
  timeSec: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export type ChartType = "candles" | "heikin-ashi" | "line" | "area";
export type DrawingKind = "trendline" | "hline" | "fibonacci" | "rectangle";

export interface DrawingPoint {
  time: string; // ISO
  price: number;
}
export interface ChartDrawing {
  id?: string;
  kind: DrawingKind;
  points: DrawingPoint[];
}

/* ---------------- Heikin-Ashi (display transform only) ---------------- */

/**
 * Heikin-Ashi transform. Display-only smoothing of the same OHLC — the UI
 * labels it as such; it must never feed orders/indicators.
 * HA close = (O+H+L+C)/4; HA open = (prev HA open + prev HA close)/2
 * (first bar: (O+C)/2); HA high/low extend to include HA open/close.
 */
export function heikinAshi(candles: CleanCandle[]): CleanCandle[] {
  const out: CleanCandle[] = [];
  for (const c of candles) {
    const haClose = (c.open + c.high + c.low + c.close) / 4;
    const prev = out[out.length - 1];
    const haOpen = prev ? (prev.open + prev.close) / 2 : (c.open + c.close) / 2;
    out.push({
      timeSec: c.timeSec,
      open: haOpen,
      close: haClose,
      high: Math.max(c.high, haOpen, haClose),
      low: Math.min(c.low, haOpen, haClose),
      volume: c.volume,
    });
  }
  return out;
}

/* ---------------- Chart preferences ---------------- */

export interface MaSetting {
  kind: "ema" | "sma";
  period: number;
  enabled: boolean;
}
export interface ChartPrefs {
  chartType: ChartType;
  mas: MaSetting[]; // up to 4
  showVwapBands: boolean;
  showBollinger: boolean;
  showSupertrend: boolean;
  panes: { volume: boolean; rsi: boolean; macd: boolean; pcr: boolean };
  showOverlays: boolean;
  showEventMarkers: boolean;
  ghostOptIn: boolean;
  showPastPredictions: boolean;
  height: number;
}

export const DEFAULT_PREFS: ChartPrefs = {
  chartType: "candles",
  mas: [
    { kind: "ema", period: 9, enabled: true },
    { kind: "ema", period: 20, enabled: true },
    { kind: "ema", period: 50, enabled: false },
    { kind: "sma", period: 200, enabled: false },
  ],
  showVwapBands: true,
  showBollinger: false,
  showSupertrend: false,
  panes: { volume: true, rsi: true, macd: false, pcr: false },
  showOverlays: true,
  showEventMarkers: true,
  ghostOptIn: false, // opt-in until calibrated (plan decision 4)
  showPastPredictions: false,
  height: 480,
};

const CHART_TYPES: ChartType[] = ["candles", "heikin-ashi", "line", "area"];

/** Deep-merge a partial/foreign prefs blob onto defaults; never throws. */
export function mergePrefs(raw: unknown): ChartPrefs {
  const base: ChartPrefs = JSON.parse(JSON.stringify(DEFAULT_PREFS)) as ChartPrefs;
  if (!raw || typeof raw !== "object") return base;
  const r = raw as Record<string, unknown>;
  if (typeof r.chartType === "string" && CHART_TYPES.includes(r.chartType as ChartType)) {
    base.chartType = r.chartType as ChartType;
  }
  if (Array.isArray(r.mas)) {
    base.mas = r.mas
      .slice(0, 4)
      .map((m, i) => {
        const mm = (m ?? {}) as Record<string, unknown>;
        const period = Number(mm.period);
        return {
          kind: mm.kind === "sma" ? ("sma" as const) : ("ema" as const),
          period:
            Number.isFinite(period) && period >= 2 && period <= 500
              ? Math.round(period)
              : base.mas[i]?.period ?? 9,
          enabled: typeof mm.enabled === "boolean" ? mm.enabled : true,
        };
      });
    while (base.mas.length < 4) base.mas.push({ ...DEFAULT_PREFS.mas[base.mas.length] });
  }
  for (const k of [
    "showVwapBands",
    "showBollinger",
    "showSupertrend",
    "showOverlays",
    "showEventMarkers",
    "ghostOptIn",
    "showPastPredictions",
  ] as const) {
    if (typeof r[k] === "boolean") base[k] = r[k] as boolean;
  }
  if (r.panes && typeof r.panes === "object") {
    const p = r.panes as Record<string, unknown>;
    for (const k of ["volume", "rsi", "macd", "pcr"] as const) {
      if (typeof p[k] === "boolean") base.panes[k] = p[k] as boolean;
    }
  }
  const h = Number(r.height);
  if (Number.isFinite(h)) base.height = Math.min(900, Math.max(280, Math.round(h)));
  return base;
}

/** Build the `set=` query for GET /market/indicators from prefs. */
export function indicatorSetParam(prefs: ChartPrefs): string {
  const parts: string[] = [];
  for (const ma of prefs.mas) if (ma.enabled) parts.push(`${ma.kind}:${ma.period}`);
  if (prefs.panes.rsi) parts.push("rsi:14");
  if (prefs.panes.macd) parts.push("macd:12:26:9");
  if (prefs.showSupertrend) parts.push("supertrend:10:3");
  if (prefs.showBollinger) parts.push("bollinger:20:2");
  if (prefs.showVwapBands) parts.push("vwap_bands:1:2");
  if (prefs.panes.volume) parts.push("volume_ma:20");
  return parts.join(",");
}

/* ---------------- Next-candle prediction ---------------- */

export interface NextCandlePrediction {
  target_start: string;
  p_up: number;
  p_flat: number;
  p_down: number;
  range_band: [number, number] | null; // predicted high-low interval (prices)
  close_band: [number, number] | null; // predicted close interval (prices)
  expected_range_pts: number | null;
  drivers: string[];
  calibrated: boolean;
  model_version: string | null;
}

export interface GhostGeometry {
  /** body spans the predicted close band; wick spans the range band */
  bodyTop: number;
  bodyBottom: number;
  wickTop: number;
  wickBottom: number;
  direction: "up" | "down" | "flat";
  /** 0..1 colour intensity ∝ directional edge; ~0 near 50/50 (grey) */
  intensity: number;
}

/**
 * Ghost candle geometry. Returns null when bands are missing/invalid —
 * the UI then shows the probability bar only, never an invented candle.
 * Intensity = |p_up − p_down| clamped; below 0.08 edge it is "flat"/grey.
 */
export function ghostGeometry(p: NextCandlePrediction): GhostGeometry | null {
  if (!p.close_band || !p.range_band) return null;
  const [cLo, cHi] = p.close_band;
  const [rLo, rHi] = p.range_band;
  if (![cLo, cHi, rLo, rHi].every(Number.isFinite)) return null;
  const bodyTop = Math.max(cLo, cHi);
  const bodyBottom = Math.min(cLo, cHi);
  const wickTop = Math.max(rLo, rHi, bodyTop);
  const wickBottom = Math.min(rLo, rHi, bodyBottom);
  const edge = p.p_up - p.p_down;
  const intensity = Math.min(1, Math.abs(edge));
  const direction = Math.abs(edge) < 0.08 ? "flat" : edge > 0 ? "up" : "down";
  return { bodyTop, bodyBottom, wickTop, wickBottom, direction, intensity };
}

/** RGBA fill for the ghost body: green/red scaled by intensity, grey flat. */
export function ghostColor(g: GhostGeometry): { fill: string; stroke: string } {
  const alpha = 0.08 + 0.32 * g.intensity; // always translucent
  if (g.direction === "flat") {
    return { fill: `rgba(100,116,139,${alpha.toFixed(3)})`, stroke: "rgba(100,116,139,0.85)" };
  }
  const rgb = g.direction === "up" ? "5,150,105" : "225,29,72";
  return { fill: `rgba(${rgb},${alpha.toFixed(3)})`, stroke: `rgba(${rgb},0.9)` };
}

/** Normalise probabilities to percentages summing to exactly 100. */
export function probabilityPercents(p: {
  p_up: number;
  p_flat: number;
  p_down: number;
}): { up: number; flat: number; down: number } {
  const vals = [p.p_up, p.p_flat, p.p_down].map((v) =>
    Number.isFinite(v) && v > 0 ? v : 0
  );
  const total = vals[0] + vals[1] + vals[2];
  if (total <= 0) return { up: 0, flat: 0, down: 0 };
  const raw = vals.map((v) => (v / total) * 100);
  const floored = raw.map(Math.floor);
  let remainder = 100 - (floored[0] + floored[1] + floored[2]);
  const order = raw
    .map((v, i) => ({ i, frac: v - Math.floor(v) }))
    .sort((a, b) => b.frac - a.frac);
  for (const { i } of order) {
    if (remainder <= 0) break;
    floored[i] += 1;
    remainder -= 1;
  }
  return { up: floored[0], flat: floored[1], down: floored[2] };
}

export function nextCandleEligible(
  symbol: string,
  timeframe: string
): { eligible: boolean; reason: string | null } {
  if (symbol !== "NIFTY") {
    return {
      eligible: false,
      reason: `Next-candle prediction is NIFTY-only for now (not ${symbol}) — other symbols need scored history first.`,
    };
  }
  if (timeframe === "1m" || timeframe === "3m") {
    return {
      eligible: false,
      reason: `${timeframe} next-candle direction is mostly microstructure noise (bid/ask bounce) — prediction is offered on 5m and 15m only, rather than manufacturing false precision.`,
    };
  }
  if (timeframe !== "5m" && timeframe !== "15m") {
    return {
      eligible: false,
      reason: `Next-candle prediction runs on 5m and 15m only (not ${timeframe}).`,
    };
  }
  return { eligible: true, reason: null };
}

/* ---------------- Drawing coordinate conversion ---------------- */

/**
 * Map a timestamp to a fractional logical (bar) index by interpolation
 * over sorted candle times. Extrapolates past both ends using the median
 * step so drawings/ghost in the next slot still resolve.
 */
export function timeToLogicalIndex(timesSec: number[], tSec: number): number | null {
  if (timesSec.length === 0 || !Number.isFinite(tSec)) return null;
  if (timesSec.length === 1) return tSec === timesSec[0] ? 0 : null;
  const step = medianStep(timesSec);
  if (tSec <= timesSec[0]) return step ? (tSec - timesSec[0]) / step : 0;
  const last = timesSec[timesSec.length - 1];
  if (tSec >= last) return step ? timesSec.length - 1 + (tSec - last) / step : timesSec.length - 1;
  let lo = 0;
  let hi = timesSec.length - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (timesSec[mid] <= tSec) lo = mid;
    else hi = mid;
  }
  const span = timesSec[hi] - timesSec[lo];
  return span > 0 ? lo + (tSec - timesSec[lo]) / span : lo;
}

export function logicalIndexToTime(timesSec: number[], logical: number): number | null {
  if (timesSec.length === 0 || !Number.isFinite(logical)) return null;
  if (timesSec.length === 1) return timesSec[0];
  const step = medianStep(timesSec);
  if (logical <= 0) return step ? timesSec[0] + logical * step : timesSec[0];
  const lastIdx = timesSec.length - 1;
  if (logical >= lastIdx) return step ? timesSec[lastIdx] + (logical - lastIdx) * step : timesSec[lastIdx];
  const lo = Math.floor(logical);
  const frac = logical - lo;
  return timesSec[lo] + frac * (timesSec[lo + 1] - timesSec[lo]);
}

function medianStep(timesSec: number[]): number | null {
  if (timesSec.length < 2) return null;
  const diffs: number[] = [];
  for (let i = 1; i < timesSec.length; i++) {
    const d = timesSec[i] - timesSec[i - 1];
    if (d > 0) diffs.push(d);
  }
  if (diffs.length === 0) return null;
  diffs.sort((a, b) => a - b);
  return diffs[Math.floor(diffs.length / 2)];
}

/** Linear price↔y mapping given two anchor points (from series.priceToCoordinate). */
export function priceToY(price: number, aPrice: number, aY: number, bPrice: number, bY: number): number | null {
  if (aPrice === bPrice) return null;
  return aY + ((price - aPrice) * (bY - aY)) / (bPrice - aPrice);
}
export function yToPrice(y: number, aPrice: number, aY: number, bPrice: number, bY: number): number | null {
  if (aY === bY) return null;
  return aPrice + ((y - aY) * (bPrice - aPrice)) / (bY - aY);
}

export const FIB_LEVELS = [0, 0.236, 0.382, 0.5, 0.618, 0.786, 1] as const;
export function fibLevels(p1: number, p2: number): Array<{ level: number; price: number }> {
  return FIB_LEVELS.map((level) => ({ level, price: p1 + (p2 - p1) * level }));
}

/* ---------------- Misc helpers ---------------- */

export const TF_STEP_SEC: Record<string, number> = {
  "1m": 60,
  "3m": 180,
  "5m": 300,
  "15m": 900,
  "30m": 1800,
  "60m": 3600,
  "1D": 86400,
};

/** Seconds until the current candle closes (null for 1D / unknown). */
export function candleCountdownSec(
  lastCandleStartSec: number | null,
  timeframe: string,
  nowSec: number
): number | null {
  const step = TF_STEP_SEC[timeframe];
  if (!step || timeframe === "1D" || lastCandleStartSec === null) return null;
  const closesAt = lastCandleStartSec + step;
  return Math.max(0, Math.round(closesAt - nowSec));
}

export function formatCountdown(sec: number | null): string {
  if (sec === null) return "—";
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

/** SVG polyline points for a sparkline; empty string when <2 finite points. */
export function sparklinePoints(values: number[], width = 64, height = 20): string {
  const vals = values.filter(Number.isFinite);
  if (vals.length < 2) return "";
  const min = Math.min(...vals);
  const max = Math.max(...vals);
  const span = max - min || 1;
  return vals
    .map((v, i) => {
      const x = (i / (vals.length - 1)) * width;
      const y = height - 1 - ((v - min) / span) * (height - 2);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    })
    .join(" ");
}

/** Coerce contract numbers that may arrive as strings/null. */
export function num(v: unknown): number | null {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}
