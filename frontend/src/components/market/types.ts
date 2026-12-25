/**
 * API contract types for the advanced chart (Track A backend, /api/v1/market).
 * Everything is nullable-tolerant: nulls render UNAVAILABLE/stale, never faked.
 * Numeric fields may arrive as strings (existing platform convention).
 */
import { num, type NextCandlePrediction } from "@/lib/chart-advance";

export interface SeriesPoint {
  time: string;
  value: number;
}

/** GET /market/indicators → {as_of, series:{...}}; object-of-arrays for
 *  macd/bollinger/supertrend/vwap_bands, plain arrays otherwise.
 *  Series keys assumed: ema:<n>/sma:<n> may echo as "ema_9" or "ema:9" —
 *  lookup is tolerant (see seriesFor). */
export interface IndicatorsResponse {
  as_of?: string | null;
  series?: Record<string, unknown> | null;
}

export function asPoints(raw: unknown): SeriesPoint[] {
  if (!Array.isArray(raw)) return [];
  const out: SeriesPoint[] = [];
  for (const p of raw) {
    if (!p || typeof p !== "object") continue;
    const r = p as Record<string, unknown>;
    const value = num(r.value ?? r.oi_pcr);
    const time = typeof r.time === "string" ? r.time : null;
    if (time && value !== null) out.push({ time, value });
  }
  return out;
}

/** Tolerant series lookup: tries "ema:9", "ema_9", "ema9". */
export function seriesFor(
  series: Record<string, unknown> | null | undefined,
  kind: string,
  period?: number
): unknown {
  if (!series) return undefined;
  const candidates =
    period !== undefined
      ? [`${kind}:${period}`, `${kind}_${period}`, `${kind}${period}`]
      : [kind];
  for (const key of candidates) if (key in series) return series[key];
  return undefined;
}

export function subSeries(raw: unknown, ...names: string[]): SeriesPoint[] {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return [];
  const r = raw as Record<string, unknown>;
  for (const n of names) if (n in r) return asPoints(r[n]);
  return [];
}

/** Supertrend points may carry direction per point. */
export interface SupertrendPoint extends SeriesPoint {
  direction: "up" | "down" | null;
}
export function supertrendPoints(raw: unknown): SupertrendPoint[] {
  const arr = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object"
      ? ((raw as Record<string, unknown>).value ??
        (raw as Record<string, unknown>).line ??
        (raw as Record<string, unknown>).supertrend)
      : null;
  if (!Array.isArray(arr)) return [];
  const out: SupertrendPoint[] = [];
  for (const p of arr) {
    if (!p || typeof p !== "object") continue;
    const r = p as Record<string, unknown>;
    const value = num(r.value ?? r.oi_pcr);
    if (typeof r.time !== "string" || value === null) continue;
    const d = String(r.direction ?? "").toLowerCase();
    out.push({
      time: r.time,
      value,
      direction: d.includes("up") || d === "1" || d === "bullish" ? "up" : d.includes("down") || d === "-1" || d === "bearish" ? "down" : null,
    });
  }
  return out;
}

/* ---------------- Overlays ---------------- */

export interface OiWall {
  strike: number;
  side?: string | null; // CE/PE
  oi?: number | null;
}
export interface PositionMarker {
  label?: string | null;
  entry?: number | null;
  stop_loss?: number | null;
  target?: number | null;
  time?: string | null;
  kind?: string | null; // position | proposal
}
export interface EventMarker {
  time: string;
  label: string;
}
export interface ChartOverlays {
  as_of: string | null;
  stale_seconds: number | null;
  oi_walls: OiWall[];
  max_pain: number | null;
  gamma_flip: number | null;
  pcr_series: SeriesPoint[];
  ivp: number | null;
  expiry: {
    is_expiry_day: boolean;
    expected_move_band: [number, number] | null;
    pin_zone: [number, number] | null;
    cutoff_markers: EventMarker[];
  } | null;
  position_markers: PositionMarker[];
  event_markers: EventMarker[];
}

function band(raw: unknown): [number, number] | null {
  if (Array.isArray(raw) && raw.length >= 2) {
    const a = num(raw[0]);
    const b = num(raw[1]);
    return a !== null && b !== null ? [Math.min(a, b), Math.max(a, b)] : null;
  }
  if (raw && typeof raw === "object") {
    const r = raw as Record<string, unknown>;
    const a = num(r.low ?? r.lower);
    const b = num(r.high ?? r.upper);
    return a !== null && b !== null ? [Math.min(a, b), Math.max(a, b)] : null;
  }
  return null;
}

export function normalizeOverlays(raw: unknown): ChartOverlays | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const walls: OiWall[] = [];
  if (Array.isArray(r.oi_walls)) {
    for (const w of r.oi_walls) {
      if (!w || typeof w !== "object") continue;
      const wr = w as Record<string, unknown>;
      const strike = num(wr.strike ?? wr.price ?? wr.level);
      if (strike !== null)
        walls.push({ strike, side: typeof wr.side === "string" ? wr.side : null, oi: num(wr.oi) });
    }
  }
  const markers = (v: unknown): EventMarker[] =>
    Array.isArray(v)
      ? v.flatMap((m) => {
          if (!m || typeof m !== "object") return [];
          const mr = m as Record<string, unknown>;
          const time = typeof mr.time === "string" ? mr.time : typeof mr.at === "string" ? mr.at : null;
          return time ? [{ time, label: String(mr.label ?? mr.name ?? "Event") }] : [];
        })
      : [];
  const expiryRaw = r.expiry && typeof r.expiry === "object" ? (r.expiry as Record<string, unknown>) : null;
  const positions: PositionMarker[] = Array.isArray(r.position_markers)
    ? r.position_markers.flatMap((m) => {
        if (!m || typeof m !== "object") return [];
        const mr = m as Record<string, unknown>;
        const kindPrice = num(mr.price);
        const kind = typeof mr.kind === "string" ? mr.kind : null;
        return [
          {
            label: typeof mr.label === "string" ? mr.label : typeof mr.symbol === "string" ? mr.symbol : null,
            entry: num(mr.entry ?? mr.entry_price) ?? (kind === "entry" ? kindPrice : null),
            stop_loss: num(mr.stop_loss ?? mr.sl) ?? (kind === "sl" ? kindPrice : null),
            target: num(mr.target ?? mr.target_price) ?? (kind === "target" ? kindPrice : null),
            time: typeof mr.time === "string" ? mr.time : null,
            kind: typeof mr.kind === "string" ? mr.kind : null,
          },
        ];
      })
    : [];
  return {
    as_of: typeof r.as_of === "string" ? r.as_of : null,
    stale_seconds: num(r.stale_seconds),
    oi_walls: walls,
    max_pain: num(r.max_pain),
    gamma_flip: num(r.gamma_flip),
    pcr_series: asPoints(r.pcr_series),
    ivp: num(r.ivp),
    expiry: expiryRaw
      ? {
          is_expiry_day: Boolean(expiryRaw.is_expiry_day),
          expected_move_band: band(expiryRaw.expected_move_band),
          pin_zone: band(expiryRaw.pin_zone),
          cutoff_markers: markers(expiryRaw.cutoff_markers),
        }
      : null,
    position_markers: positions,
    event_markers: markers(r.event_markers),
  };
}

/* ---------------- Panels ---------------- */

export interface BreadthData {
  as_of: string | null;
  stale_seconds: number | null;
  advances: number | null;
  declines: number | null;
  unchanged: number | null;
  tiles: Array<{ symbol: string; change_pct: number | null }>;
}
export function normalizeBreadth(raw: unknown): BreadthData | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const tilesRaw = (r.tiles ?? r.constituents ?? r.symbols) as unknown;
  const tiles = Array.isArray(tilesRaw)
    ? tilesRaw.flatMap((t) => {
        if (!t || typeof t !== "object") return [];
        const tr = t as Record<string, unknown>;
        const symbol = String(tr.symbol ?? tr.trading_symbol ?? "");
        return symbol ? [{ symbol, change_pct: num(tr.change_pct) }] : [];
      })
    : [];
  return {
    as_of: typeof r.as_of === "string" ? r.as_of : null,
    stale_seconds: num(r.stale_seconds),
    advances: num(r.advances ?? r.advancers),
    declines: num(r.declines ?? r.decliners),
    unchanged: num(r.unchanged),
    tiles,
  };
}

export interface Mover {
  symbol: string;
  change_pct: number | null;
  ltp: number | null;
  sparkline: number[];
  kind: string | null;
}
export function normalizeMovers(raw: unknown): { as_of: string | null; movers: Mover[] } | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const lists: Array<[string, unknown]> = [
    ["gainer", r.gainers],
    ["loser", r.losers],
    ["volume", r.volume_shockers ?? r.volume],
    ["mover", r.movers ?? r.items],
  ];
  const movers: Mover[] = [];
  for (const [kind, list] of lists) {
    if (!Array.isArray(list)) continue;
    for (const m of list) {
      if (!m || typeof m !== "object") continue;
      const mr = m as Record<string, unknown>;
      const symbol = String(mr.symbol ?? mr.trading_symbol ?? "");
      if (!symbol) continue;
      const spark = Array.isArray(mr.sparkline)
        ? mr.sparkline.map((v) => num(v)).filter((v): v is number => v !== null)
        : Array.isArray(mr.series)
          ? asPoints(mr.series).map((p) => p.value)
          : [];
      movers.push({ symbol, change_pct: num(mr.change_pct), ltp: num(mr.ltp), sparkline: spark, kind });
    }
  }
  return { as_of: typeof r.as_of === "string" ? r.as_of : null, movers };
}

export interface VixData {
  as_of: string | null;
  level: number | null;
  change_pct: number | null;
  ivp: number | null;
  regime: string | null;
}
export function normalizeVix(raw: unknown): VixData | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  return {
    as_of: typeof r.as_of === "string" ? r.as_of : null,
    level: num(r.level ?? r.vix ?? r.ltp),
    change_pct: num(r.change_pct),
    ivp: num(r.ivp),
    regime: typeof r.regime_line === "string" ? r.regime_line : typeof r.regime === "string" ? r.regime : typeof r.interpretation === "string" ? r.interpretation : null,
  };
}

export interface FiiDiiData {
  as_of: string | null; // end-of-day date
  fii_net: number | null;
  dii_net: number | null;
  rows: Array<{ label: string; value: number | null }>;
}
export function normalizeFiiDii(raw: unknown): FiiDiiData | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const rows: FiiDiiData["rows"] = [];
  const push = (label: string, v: unknown) => {
    const n = num(v);
    if (n !== null) rows.push({ label, value: n });
  };
  push("FII cash net (₹ cr)", r.fii_cash_net ?? r.fii_net ?? r.fii_net_cash_cr);
  push("DII cash net (₹ cr)", r.dii_cash_net ?? r.dii_net ?? r.dii_net_cash_cr);
  push("FII index futures net (₹ cr)", r.fii_index_futures_net_oi ?? r.fii_index_fut_net_cr);
  push("FII index options net (₹ cr)", r.fii_index_options_net_oi ?? r.fii_index_opt_net_cr);
  if (Array.isArray(r.rows)) {
    for (const row of r.rows) {
      if (!row || typeof row !== "object") continue;
      const rr = row as Record<string, unknown>;
      push(String(rr.label ?? rr.participant ?? "Row"), rr.value ?? rr.net);
    }
  }
  return {
    as_of: typeof r.as_of === "string" ? r.as_of : typeof r.as_of_date === "string" ? r.as_of_date : typeof r.date === "string" ? r.date : null,
    fii_net: num(r.fii_cash_net ?? r.fii_net ?? r.fii_net_cash_cr),
    dii_net: num(r.dii_cash_net ?? r.dii_net ?? r.dii_net_cash_cr),
    rows,
  };
}

export interface UpcomingEvent {
  label: string;
  at: string;
  kind: string | null;
}
export function normalizeEvents(raw: unknown): UpcomingEvent[] {
  const list = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object" && Array.isArray((raw as Record<string, unknown>).events)
      ? ((raw as Record<string, unknown>).events as unknown[])
      : [];
  return list.flatMap((e) => {
    if (!e || typeof e !== "object") return [];
    const er = e as Record<string, unknown>;
    const at = typeof er.at === "string" ? er.at : typeof er.time === "string" ? er.time : typeof er.date === "string" ? er.date : null;
    if (!at) return [];
    return [{ label: String(er.label ?? er.name ?? er.title ?? "Event"), at, kind: typeof er.kind === "string" ? er.kind : null }];
  });
}

/* ---------------- Strike ladder / strike candles ---------------- */

export interface StrikeRow {
  strike: number;
  ce: { oi: number | null; oi_change: number | null; ltp: number | null };
  pe: { oi: number | null; oi_change: number | null; ltp: number | null };
}
export interface StrikeLadder {
  as_of: string | null;
  stale_seconds: number | null;
  spot: number | null;
  expiry: string | null;
  expiries: string[];
  rows: StrikeRow[];
}
export function normalizeLadder(raw: unknown): StrikeLadder | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const side = (v: unknown) => {
    const s = v && typeof v === "object" ? (v as Record<string, unknown>) : {};
    return { oi: num(s.oi), oi_change: num(s.oi_change ?? s.delta_oi ?? s.oi_delta), ltp: num(s.ltp) };
  };
  const rowsRaw = (r.rows ?? r.strikes ?? r.ladder) as unknown;
  const rows = Array.isArray(rowsRaw)
    ? rowsRaw.flatMap((row) => {
        if (!row || typeof row !== "object") return [];
        const rr = row as Record<string, unknown>;
        const strike = num(rr.strike);
        if (strike === null) return [];
        return [{ strike, ce: side(rr.ce ?? rr.call), pe: side(rr.pe ?? rr.put) }];
      })
    : [];
  rows.sort((a, b) => a.strike - b.strike);
  return {
    as_of: typeof r.as_of === "string" ? r.as_of : null,
    stale_seconds: num(r.stale_seconds),
    spot: num(r.spot ?? r.spot_price),
    expiry: typeof r.expiry === "string" ? r.expiry : null,
    expiries: Array.isArray(r.expiries) ? r.expiries.filter((e): e is string => typeof e === "string") : [],
    rows,
  };
}

/* ---------------- Next candle ---------------- */

export interface TrackRecord {
  scored_count: number | null;
  brier: number | null;
  base_rate_brier: number | null;
  interval_coverage_70: number | null;
  hit_rate: number | null;
  calibrated: boolean;
}
export interface NextCandleResponse {
  prediction: NextCandlePrediction | null;
  track_record: TrackRecord | null;
  unavailable_reason: string | null;
}
export function normalizeNextCandle(raw: unknown): NextCandleResponse {
  if (!raw || typeof raw !== "object")
    return { prediction: null, track_record: null, unavailable_reason: "Prediction unavailable." };
  const r = raw as Record<string, unknown>;
  const p = r.prediction && typeof r.prediction === "object" ? (r.prediction as Record<string, unknown>) : null;
  const t = r.track_record && typeof r.track_record === "object" ? (r.track_record as Record<string, unknown>) : null;
  const bandOf = (v: unknown): [number, number] | null => band(v);
  const prediction: NextCandlePrediction | null =
    p && num(p.p_up) !== null && num(p.p_down) !== null
      ? {
          target_start: String(p.target_start ?? ""),
          p_up: num(p.p_up)!,
          p_flat: num(p.p_flat) ?? 0,
          p_down: num(p.p_down)!,
          range_band: bandOf(p.range_band),
          close_band: bandOf(p.close_band),
          expected_range_pts: num(p.expected_range_pts),
          drivers: Array.isArray(p.drivers) ? p.drivers.filter((d): d is string => typeof d === "string") : [],
          calibrated: Boolean(p.calibrated),
          model_version: typeof p.model_version === "string" ? p.model_version : null,
        }
      : null;
  return {
    prediction,
    track_record: t
      ? {
          scored_count: num(t.scored_count),
          brier: num(t.brier),
          base_rate_brier: num(t.base_rate_brier),
          interval_coverage_70: num(t.interval_coverage_70),
          hit_rate: num(t.hit_rate),
          calibrated: Boolean(t.calibrated),
        }
      : null,
    unavailable_reason:
      typeof r.refusal_reason === "string" && r.refusal_reason
        ? r.refusal_reason
        : typeof r.unavailable_reason === "string"
            ? r.unavailable_reason
            : typeof r.reason === "string"
              ? r.reason
              : prediction
                ? null
                : "Prediction unavailable — no forecast returned (data may be stale).",
  };
}

export interface ScoredPrediction {
  target_start: string;
  correct: boolean | null;
  p_up: number | null;
  p_down: number | null;
}
export function normalizePredictionHistory(raw: unknown): ScoredPrediction[] {
  const list = Array.isArray(raw)
    ? raw
    : raw && typeof raw === "object" && Array.isArray((raw as Record<string, unknown>).history)
      ? ((raw as Record<string, unknown>).history as unknown[])
      : raw && typeof raw === "object" && Array.isArray((raw as Record<string, unknown>).items)
        ? ((raw as Record<string, unknown>).items as unknown[])
        : raw && typeof raw === "object" && Array.isArray((raw as Record<string, unknown>).predictions)
          ? ((raw as Record<string, unknown>).predictions as unknown[])
          : [];
  return list.flatMap((h) => {
    if (!h || typeof h !== "object") return [];
    const hr = h as Record<string, unknown>;
    const target = typeof hr.target_start === "string" ? hr.target_start : typeof hr.time === "string" ? hr.time : null;
    if (!target) return [];
    const outcome = typeof hr.outcome_class === "string" ? hr.outcome_class : null;
    const probs: Array<[string, number]> = [
      ["up", num(hr.p_up) ?? 0],
      ["flat", num(hr.p_flat) ?? 0],
      ["down", num(hr.p_down) ?? 0],
    ];
    const predicted = probs.sort((a, b) => b[1] - a[1])[0][0];
    return [
      {
        target_start: target,
        correct:
          typeof hr.correct === "boolean"
            ? hr.correct
            : typeof hr.hit === "boolean"
              ? hr.hit
              : outcome
                ? predicted === outcome
                : null,
        p_up: num(hr.p_up),
        p_down: num(hr.p_down),
      },
    ];
  });
}
