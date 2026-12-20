/**
 * GEX Visualizer data contracts + defensive normalization.
 *
 * Mirrors the shadowData.ts pattern: numeric fields may arrive as
 * numbers, numeric strings, or be absent; missing values stay `null`
 * and render as "Unavailable" — never a fabricated default. The raw
 * wire types live in `@/types/v2` (GexVisualizerProfileResponse /
 * GexSimulationResponse); this module converts them into the numeric
 * view models the chart and page consume.
 */

import { apiRequest } from "@/lib/api";
import type {
  GexSimulationResponse,
  GexV2StrikeProfileRow,
  GexVisualizerProfileResponse,
} from "@/types/v2";

/* ------------------------------------------------------------------ types */

export interface GexStrikeBar {
  strike: number;
  ceOi: number | null;
  peOi: number | null;
  /** ₹ crore per 1% move; ≥ 0 by construction (dealer long calls). */
  callGexCr: number | null;
  /** ₹ crore per 1% move; ≤ 0 by construction (dealer short puts). */
  putGexCr: number | null;
  netGexCr: number | null;
}

export interface GexWall {
  strike: number;
  /** OI (contracts) for OI walls, ₹ crore for GEX walls. */
  value: number | null;
}

export interface GexMaxPain {
  strike: number | null;
  scope: string | null;
  units: "INR" | "INDEX";
  curve: Array<{ settle: number; payoutIndex: number | null; payoutInr: number | null }>;
}

export interface GexProfile {
  underlyingName: string | null;
  expiryDate: string | null;
  availableExpiries: string[];
  spot: number | null;
  atmStrike: number | null;
  snapshotTsUtc: string | null;
  snapshotMs: number | null;
  provenance: string | null;
  totalNetGexCr: number | null;
  grossGexCr: number | null;
  gexAtSpotCr: number | null;
  gammaFlipLevel: number | null;
  flipMethod: string | null;
  dealerRegime: string | null;
  intradayBias: string | null;
  excludedLegs: number | null;
  bars: GexStrikeBar[];
  cumulative: Array<{ spot: number; gexCr: number }>;
  callWallOi: GexWall | null;
  putWallOi: GexWall | null;
  callWallGex: GexWall | null;
  putWallGex: GexWall | null;
  maxPain: GexMaxPain;
}

export interface GexSimulation {
  status: "OK" | "UNAVAILABLE";
  reason: string | null;
  spotShiftPct: number;
  spotShifted: number | null;
  snapshotMs: number | null;
  provenance: string | null;
  legsUsed: number | null;
  legsExcluded: number | null;
  dealerDeltaNow: number | null;
  dealerDeltaShifted: number | null;
  hedgeFlowUnits: number | null;
  hedgeFlowInr: number | null;
  hedgeDirection: "BUY" | "SELL" | "NEUTRAL" | null;
  gexNowCr: number | null;
  gexShiftedCr: number | null;
  perStrike: Array<{
    strike: number;
    band: string;
    hedgeFlowUnits: number | null;
    gexShiftedCr: number | null;
  }>;
  bands: Array<{ band: string; hedgeFlowUnits: number | null; strikes: number | null }>;
  assumptions: string[];
}

/* ------------------------------------------------------------ normalization */

function num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function str(value: unknown): string | null {
  return typeof value === "string" && value.length > 0 ? value : null;
}

function normalizeBar(row: GexV2StrikeProfileRow): GexStrikeBar | null {
  const strike = num(row?.strike_price);
  if (strike === null || strike <= 0) return null;
  return {
    strike,
    ceOi: num(row.ce_oi),
    peOi: num(row.pe_oi),
    callGexCr: num(row.call_gex_cr),
    putGexCr: num(row.put_gex_cr),
    netGexCr: num(row.net_gex_cr),
  };
}

function normalizeWall(
  wall: { strike_price?: unknown; ce_oi?: unknown; pe_oi?: unknown; call_gex_cr?: unknown; put_gex_cr?: unknown } | null | undefined,
  valueKey: "ce_oi" | "pe_oi" | "call_gex_cr" | "put_gex_cr"
): GexWall | null {
  if (!wall) return null;
  const strike = num(wall.strike_price);
  if (strike === null || strike <= 0) return null;
  return { strike, value: num(wall[valueKey]) };
}

export function normalizeGexProfile(raw: GexVisualizerProfileResponse | null | undefined): GexProfile {
  const r = (raw ?? {}) as Partial<GexVisualizerProfileResponse>;
  const snapshotTsUtc = str(r.snapshot_ts_utc);
  const snapshotMs = snapshotTsUtc ? Date.parse(snapshotTsUtc) : NaN;
  const bars = (Array.isArray(r.strike_profile) ? r.strike_profile : [])
    .map(normalizeBar)
    .filter((b): b is GexStrikeBar => b !== null)
    .sort((a, b) => a.strike - b.strike);
  const cumulative = (Array.isArray(r.cumulative_gamma_profile) ? r.cumulative_gamma_profile : [])
    .map((p) => ({ spot: num(p?.spot), gexCr: num(p?.gex_cr) }))
    .filter((p): p is { spot: number; gexCr: number } => p.spot !== null && p.gexCr !== null)
    .sort((a, b) => a.spot - b.spot);
  const mp = r.max_pain;
  return {
    underlyingName: str(r.underlying_name),
    expiryDate: str(r.expiry_date),
    availableExpiries: Array.isArray(r.available_expiries)
      ? r.available_expiries.filter((e): e is string => typeof e === "string")
      : [],
    spot: num(r.spot_price),
    atmStrike: num(r.atm_strike),
    snapshotTsUtc,
    snapshotMs: Number.isFinite(snapshotMs) ? snapshotMs : null,
    provenance: str(r.provenance),
    totalNetGexCr: num(r.total_net_gex_cr),
    grossGexCr: num(r.gross_gex_cr),
    gexAtSpotCr: num(r.gex_at_spot_cr),
    gammaFlipLevel: num(r.gamma_flip_level),
    flipMethod: str(r.flip_method),
    dealerRegime: str(r.dealer_regime),
    intradayBias: str(r.intraday_bias_signal),
    excludedLegs: num(r.excluded_legs),
    bars,
    cumulative,
    callWallOi: normalizeWall(r.call_wall_oi, "ce_oi"),
    putWallOi: normalizeWall(r.put_wall_oi, "pe_oi"),
    callWallGex: normalizeWall(r.call_wall_gex, "call_gex_cr"),
    putWallGex: normalizeWall(r.put_wall_gex, "put_gex_cr"),
    maxPain: {
      strike: num(mp?.strike),
      scope: str(mp?.scope),
      units: mp?.units === "INR" ? "INR" : "INDEX",
      curve: (Array.isArray(mp?.curve) ? mp.curve : [])
        .map((p) => ({
          settle: num(p?.settle),
          payoutIndex: num(p?.payout_index),
          payoutInr: num(p?.payout_inr),
        }))
        .filter(
          (p): p is { settle: number; payoutIndex: number | null; payoutInr: number | null } =>
            p.settle !== null
        ),
    },
  };
}

export function normalizeGexSimulation(raw: GexSimulationResponse | null | undefined): GexSimulation {
  const r = (raw ?? {}) as Partial<GexSimulationResponse>;
  const snapshotMs = r.snapshot_ts_utc ? Date.parse(r.snapshot_ts_utc) : NaN;
  const direction = r.hedge_direction;
  return {
    status: r.status === "OK" ? "OK" : "UNAVAILABLE",
    reason: str(r.reason),
    spotShiftPct: num(r.spot_shift_pct) ?? 0,
    spotShifted: num(r.spot_shifted),
    snapshotMs: Number.isFinite(snapshotMs) ? snapshotMs : null,
    provenance: str(r.provenance),
    legsUsed: num(r.legs_used),
    legsExcluded: num(r.legs_excluded),
    dealerDeltaNow: num(r.dealer_delta_now),
    dealerDeltaShifted: num(r.dealer_delta_shifted),
    hedgeFlowUnits: num(r.hedge_flow_units),
    hedgeFlowInr: num(r.hedge_flow_inr),
    hedgeDirection:
      direction === "BUY" || direction === "SELL" || direction === "NEUTRAL" ? direction : null,
    gexNowCr: num(r.gex_now_cr),
    gexShiftedCr: num(r.gex_shifted_cr),
    perStrike: (Array.isArray(r.per_strike) ? r.per_strike : [])
      .map((row) => ({
        strike: num(row?.strike_price),
        band: typeof row?.band === "string" ? row.band : "",
        hedgeFlowUnits: num(row?.hedge_flow_units),
        gexShiftedCr: num(row?.gex_shifted_cr),
      }))
      .filter(
        (row): row is { strike: number; band: string; hedgeFlowUnits: number | null; gexShiftedCr: number | null } =>
          row.strike !== null
      ),
    bands: (Array.isArray(r.bands) ? r.bands : []).map((b) => ({
      band: typeof b?.band === "string" ? b.band : "",
      hedgeFlowUnits: num(b?.hedge_flow_units),
      strikes: num(b?.strikes),
    })),
    assumptions: Array.isArray(r.assumptions)
      ? r.assumptions.filter((a): a is string => typeof a === "string")
      : [],
  };
}

/* ----------------------------------------------------------------- fetchers */

export async function fetchGexProfile(underlying: string, expiryDate: string): Promise<GexProfile> {
  const qs = new URLSearchParams({ underlying });
  if (expiryDate) qs.set("expiry_date", expiryDate);
  const raw = await apiRequest<GexVisualizerProfileResponse>(`/tools/gex/profile?${qs.toString()}`);
  return normalizeGexProfile(raw);
}

export async function fetchGexSimulation(
  underlying: string,
  expiryDate: string,
  shiftPct: number
): Promise<GexSimulation> {
  const qs = new URLSearchParams({ underlying, shift_pct: String(shiftPct) });
  if (expiryDate) qs.set("expiry_date", expiryDate);
  const raw = await apiRequest<GexSimulationResponse>(`/tools/gex/simulate?${qs.toString()}`);
  return normalizeGexSimulation(raw);
}

/** Human-readable label for a simulation band code. */
export function bandLabel(band: string): string {
  switch (band) {
    case "BELOW_MINUS_1PCT":
      return "Below spot −1%";
    case "MINUS_1PCT_TO_SPOT":
      return "Spot −1% to spot";
    case "SPOT_TO_PLUS_1PCT":
      return "Spot to spot +1%";
    case "ABOVE_PLUS_1PCT":
      return "Above spot +1%";
    default:
      return band.replaceAll("_", " ");
  }
}
