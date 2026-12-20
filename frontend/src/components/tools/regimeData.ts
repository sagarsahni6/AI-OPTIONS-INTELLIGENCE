/**
 * Regime Lab data contracts + defensive normalization.
 *
 * Mirrors the shadow-ledger conventions: every numeric field may arrive
 * as a number, a numeric string, or be absent. Missing values stay
 * `null` and render as "Unavailable" — never a fabricated default.
 * Probabilities are Regime Lab v1 rule-based scores (uncalibrated);
 * when the backend reports INSUFFICIENT_DATA they stay null.
 */

import { apiRequest } from "@/lib/api";
import type {
  RegimeLabCurrentResponse,
  RegimeLabHistoryResponse,
  RegimeSuitabilityResponse,
} from "@/types/v2";

/* ------------------------------------------------------------------ types */

export const REGIME_BUCKETS = ["TREND_UP", "TREND_DOWN", "RANGE", "HIGH_VOL", "EVENT"] as const;
export type RegimeBucket = (typeof REGIME_BUCKETS)[number];

export const BUCKET_LABELS: Record<string, string> = {
  TREND_UP: "Trend up",
  TREND_DOWN: "Trend down",
  RANGE: "Range",
  HIGH_VOL: "High vol",
  EVENT: "Event",
  INSUFFICIENT_DATA: "Insufficient data",
};

export function bucketLabel(bucket: string): string {
  return BUCKET_LABELS[bucket] ?? bucket.replaceAll("_", " ");
}

export interface RegimeDriver {
  input: string;
  value: string;
  effect: string;
  note: string;
}

export interface RegimeInputRow {
  key: string;
  label: string;
  /** Pre-formatted display value, or null when unavailable. */
  display: string | null;
  detail: string | null;
}

export interface RegimeCurrent {
  underlying: string;
  timeframe: string;
  status: string;
  labRegime: string;
  platformRegime: string;
  baseRegime: string;
  bias: string;
  directionalLean: string | null;
  /** Bucket -> 0..1, or null per bucket when insufficient data. */
  probabilities: Record<RegimeBucket, number | null>;
  scores: Record<RegimeBucket, number | null>;
  drivers: RegimeDriver[];
  unavailableInputs: string[];
  inputRows: RegimeInputRow[];
  modelVersion: string;
  calibrated: boolean | null;
  snapshotTs: string | null;
}

export interface RegimeSnapshotRow {
  id: string;
  snapshotTs: string | null;
  timeframe: string;
  labRegime: string;
  platformRegime: string;
  bias: string;
  topProbability: number | null;
  source: string;
}

export interface RegimeHistory {
  underlying: string;
  days: number | null;
  count: number;
  snapshots: RegimeSnapshotRow[];
  note: string | null;
}

export interface SuitabilityCell {
  n: number | null;
  nWithR: number | null;
  nWithPnl: number | null;
  nSynthetic: number | null;
  expectancyR: number | null;
  expectancyInr: number | null;
  /** 0–1 fraction when present. */
  winRate: number | null;
  profitFactorR: number | null;
  dataStatus: string;
}

export interface SuitabilityStrategy {
  strategyCode: string;
  cells: Record<RegimeBucket, SuitabilityCell>;
  backtestCells: Record<RegimeBucket, SuitabilityCell>;
  /** Total settled shadow rows across buckets (for row ordering). */
  shadowTotal: number;
}

export interface SuitabilityMatrix {
  buckets: RegimeBucket[];
  strategies: SuitabilityStrategy[];
  minCellN: number;
  mappingNote: string | null;
  excludedUnknownRegime: number | null;
  excludedUnknownRegimeBacktest: number | null;
  backtestUnknownStrategyTrades: number | null;
  shadowSettledTotal: number | null;
  backtestTradesTotal: number | null;
  backtestSyntheticTrades: number | null;
}

/* ---------------------------------------------------------------- helpers */

type Raw = Record<string, unknown>;

function asRecord(value: unknown): Raw {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? (value as Raw)
    : {};
}

function pick(raw: Raw, keys: string[]): unknown {
  for (const key of keys) {
    if (raw[key] !== undefined && raw[key] !== null) return raw[key];
  }
  return undefined;
}

/** Finite number or null — accepts numeric strings, rejects everything else. */
export function num(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function str(value: unknown, fallback = ""): string {
  return typeof value === "string" && value.trim() !== "" ? value : fallback;
}

function boolOrNull(value: unknown): boolean | null {
  return typeof value === "boolean" ? value : null;
}

function fraction(value: unknown): number | null {
  const n = num(value);
  if (n === null) return null;
  return Math.abs(n) > 1 ? n / 100 : n;
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  return value.filter((v): v is string => typeof v === "string" && v.trim() !== "");
}

function fmtNum(value: number | null, decimals = 1, suffix = ""): string | null {
  if (value === null) return null;
  return `${value.toLocaleString("en-IN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  })}${suffix}`;
}

function fmtSigned(value: number | null, decimals = 1, suffix = ""): string | null {
  if (value === null) return null;
  const sign = value > 0 ? "+" : "";
  return `${sign}${fmtNum(value, decimals, suffix)}`;
}

/* ------------------------------------------------------------ normalization */

function bucketRecord(value: unknown): Record<RegimeBucket, number | null> {
  const raw = asRecord(value);
  const out = {} as Record<RegimeBucket, number | null>;
  for (const bucket of REGIME_BUCKETS) {
    out[bucket] = num(raw[bucket]);
  }
  return out;
}

function normalizeDriver(value: unknown): RegimeDriver {
  const raw = asRecord(value);
  const rawValue = pick(raw, ["value"]);
  const valueText =
    rawValue === undefined
      ? "—"
      : typeof rawValue === "boolean"
        ? rawValue
          ? "yes"
          : "no"
        : String(rawValue);
  return {
    input: str(pick(raw, ["input", "name"]), "input"),
    value: valueText,
    effect: str(pick(raw, ["effect"]), "—"),
    note: str(pick(raw, ["note", "detail"]), ""),
  };
}

function buildInputRows(rawInputs: Raw): RegimeInputRow[] {
  const atrStatus = str(pick(rawInputs, ["atr_pctile_status"]));
  const ivStatus = str(pick(rawInputs, ["iv_history_status"]));
  const breadthProv = str(pick(rawInputs, ["breadth_provenance"]));
  const breadthStatus = str(pick(rawInputs, ["breadth_status"]));
  const eventTitles = stringList(pick(rawInputs, ["event_titles"]));
  const days = num(pick(rawInputs, ["days_until_event"]));
  const eventActive = boolOrNull(pick(rawInputs, ["event_risk_active"]));
  const plusDi = num(pick(rawInputs, ["plus_di"]));
  const minusDi = num(pick(rawInputs, ["minus_di"]));
  const gexCr = num(pick(rawInputs, ["gex_net_cr"]));
  const dealer = str(pick(rawInputs, ["gex_dealer_regime"]));
  const flip = str(pick(rawInputs, ["spot_vs_flip"]));

  return [
    {
      key: "base_regime",
      label: "Platform regime (base)",
      display: str(pick(rawInputs, ["base_regime"])) || null,
      detail:
        num(pick(rawInputs, ["trend_strength"])) !== null
          ? `trend strength ${fmtNum(num(pick(rawInputs, ["trend_strength"])), 0)}/100`
          : null,
    },
    {
      key: "adx_14",
      label: "ADX(14)",
      display: fmtNum(num(pick(rawInputs, ["adx_14"])), 1),
      detail:
        plusDi !== null && minusDi !== null
          ? `+DI ${fmtNum(plusDi, 1)} / −DI ${fmtNum(minusDi, 1)}`
          : null,
    },
    {
      key: "choppiness",
      label: "Choppiness index",
      display: fmtNum(num(pick(rawInputs, ["choppiness"])), 1),
      detail: "≥61.8 reads as rangebound chop",
    },
    {
      key: "atr_pctile",
      label: "ATR percentile",
      display: fmtNum(num(pick(rawInputs, ["atr_pctile"])), 0, "th pct"),
      detail:
        atrStatus === "INSUFFICIENT_HISTORY"
          ? "Insufficient snapshot history (<20) — not scored"
          : atrStatus && atrStatus !== "VALID"
            ? atrStatus.replaceAll("_", " ").toLowerCase()
            : num(pick(rawInputs, ["atr_14"])) !== null
              ? `ATR(14) ${fmtNum(num(pick(rawInputs, ["atr_14"])), 1)}`
              : null,
    },
    {
      key: "iv_percentile",
      label: "IV percentile",
      display: fmtNum(num(pick(rawInputs, ["iv_percentile"])), 0, "th pct"),
      detail:
        ivStatus === "INSUFFICIENT_HISTORY"
          ? "Insufficient IV history (<20) — not scored"
          : ivStatus || null,
    },
    {
      key: "vrp_pct",
      label: "VRP (IV − HV20)",
      display: fmtSigned(num(pick(rawInputs, ["vrp_pct"])), 2, "%"),
      detail: "Negative = IV cheap vs realised vol",
    },
    {
      key: "breadth_score",
      label: "Breadth (NIFTY-50)",
      display: fmtSigned(num(pick(rawInputs, ["breadth_score"])), 0),
      detail:
        breadthProv && breadthProv !== "UNAVAILABLE"
          ? `provenance ${breadthProv.toLowerCase()}`
          : breadthStatus
            ? breadthStatus.toLowerCase()
            : null,
    },
    {
      key: "vix",
      label: "India VIX",
      display: fmtNum(num(pick(rawInputs, ["vix_level"])), 2),
      detail:
        num(pick(rawInputs, ["vix_change_pct"])) !== null
          ? `${fmtSigned(num(pick(rawInputs, ["vix_change_pct"])), 2, "%")} today${str(pick(rawInputs, ["vix_regime"])) ? ` · ${str(pick(rawInputs, ["vix_regime"])).replaceAll("_", " ").toLowerCase()}` : ""}`
          : null,
    },
    {
      key: "gex",
      label: "Dealer GEX",
      display: gexCr === null ? null : `${fmtSigned(gexCr, 2)} Cr`,
      detail:
        dealer && dealer !== "NO_POSITIONING"
          ? `${dealer.replaceAll("_", " ").toLowerCase()}${flip ? ` · spot ${flip.toLowerCase()} flip` : ""}`
          : dealer === "NO_POSITIONING"
            ? "no positioning — not scored"
            : null,
    },
    {
      key: "events",
      label: "Next catalyst",
      display:
        days === null
          ? eventActive
            ? "event window active"
            : null
          : days === 0
            ? "today"
            : `in ${days} day${days === 1 ? "" : "s"}`,
      detail: eventTitles.length > 0 ? eventTitles.join("; ") : null,
    },
  ];
}

export function normalizeRegimeCurrent(value: unknown): RegimeCurrent {
  const raw = asRecord(value);
  const driversRaw = Array.isArray(raw.drivers) ? raw.drivers : [];
  return {
    underlying: str(pick(raw, ["underlying", "underlying_name"]), "NIFTY"),
    timeframe: str(pick(raw, ["timeframe"]), "5m"),
    status: str(pick(raw, ["status"]), "OK"),
    labRegime: str(pick(raw, ["lab_regime"]), "INSUFFICIENT_DATA"),
    platformRegime: str(pick(raw, ["platform_regime"]), "INSUFFICIENT_DATA"),
    baseRegime: str(pick(raw, ["base_regime"]), "INSUFFICIENT_DATA"),
    bias: str(pick(raw, ["bias"]), "NEUTRAL"),
    directionalLean: str(pick(raw, ["directional_lean"])) || null,
    probabilities: bucketRecord(raw.probabilities),
    scores: bucketRecord(raw.scores),
    drivers: driversRaw.map(normalizeDriver),
    unavailableInputs: stringList(raw.unavailable_inputs),
    inputRows: buildInputRows(asRecord(raw.inputs)),
    modelVersion: str(pick(raw, ["model_version"]), "regime-lab-v1"),
    calibrated: boolOrNull(pick(raw, ["calibrated"])),
    snapshotTs: str(pick(raw, ["snapshot_ts"])) || null,
  };
}

export function normalizeRegimeHistory(value: unknown): RegimeHistory {
  const raw = asRecord(value);
  const rowsRaw = Array.isArray(raw.snapshots) ? raw.snapshots : [];
  const snapshots: RegimeSnapshotRow[] = rowsRaw.map((entry) => {
    const row = asRecord(entry);
    const probs = bucketRecord(row.probabilities);
    const labRegime = str(pick(row, ["lab_regime"]), "INSUFFICIENT_DATA");
    const top =
      labRegime in probs ? probs[labRegime as RegimeBucket] : null;
    return {
      id: str(pick(row, ["id"])),
      snapshotTs: str(pick(row, ["snapshot_ts"])) || null,
      timeframe: str(pick(row, ["timeframe"]), "5m"),
      labRegime,
      platformRegime: str(pick(row, ["platform_regime"]), "INSUFFICIENT_DATA"),
      bias: str(pick(row, ["bias"]), "NEUTRAL"),
      topProbability: top,
      source: str(pick(row, ["source"]), "API"),
    };
  });
  return {
    underlying: str(pick(raw, ["underlying", "underlying_name"]), "NIFTY"),
    days: num(pick(raw, ["days"])),
    count: num(pick(raw, ["count"])) ?? snapshots.length,
    snapshots,
    note: str(pick(raw, ["note"])) || null,
  };
}

function emptyCell(): SuitabilityCell {
  return {
    n: null,
    nWithR: null,
    nWithPnl: null,
    nSynthetic: null,
    expectancyR: null,
    expectancyInr: null,
    winRate: null,
    profitFactorR: null,
    dataStatus: "INSUFFICIENT_DATA",
  };
}

function normalizeCell(value: unknown): SuitabilityCell {
  const raw = asRecord(value);
  if (Object.keys(raw).length === 0) return emptyCell();
  return {
    n: num(pick(raw, ["n", "n_settled", "count"])),
    nWithR: num(pick(raw, ["n_with_r"])),
    nWithPnl: num(pick(raw, ["n_with_pnl"])),
    nSynthetic: num(pick(raw, ["n_synthetic"])),
    expectancyR: num(pick(raw, ["expectancy_r", "mean_r"])),
    expectancyInr: num(pick(raw, ["expectancy_inr", "mean_inr"])),
    winRate: fraction(pick(raw, ["win_rate", "win_rate_pct"])),
    profitFactorR: num(pick(raw, ["profit_factor_r", "profit_factor"])),
    dataStatus: str(pick(raw, ["data_status"]), "INSUFFICIENT_DATA"),
  };
}

function normalizeCells(value: unknown): Record<RegimeBucket, SuitabilityCell> {
  const raw = asRecord(value);
  const out = {} as Record<RegimeBucket, SuitabilityCell>;
  for (const bucket of REGIME_BUCKETS) {
    out[bucket] = normalizeCell(raw[bucket]);
  }
  return out;
}

export function normalizeSuitability(value: unknown): SuitabilityMatrix {
  const raw = asRecord(value);
  const strategiesRaw = Array.isArray(raw.strategies) ? raw.strategies : [];
  const strategies: SuitabilityStrategy[] = strategiesRaw.map((entry) => {
    const row = asRecord(entry);
    const cells = normalizeCells(row.cells);
    return {
      strategyCode: str(pick(row, ["strategy_code", "strategy"]), "—"),
      cells,
      backtestCells: normalizeCells(row.backtest_cells),
      shadowTotal: REGIME_BUCKETS.reduce((acc, b) => acc + (cells[b].n ?? 0), 0),
    };
  });
  // Evidence first: strategies with settled shadow rows lead the table.
  strategies.sort(
    (a, b) => b.shadowTotal - a.shadowTotal || a.strategyCode.localeCompare(b.strategyCode)
  );
  return {
    buckets: [...REGIME_BUCKETS],
    strategies,
    minCellN: num(pick(raw, ["min_cell_n"])) ?? 30,
    mappingNote: str(pick(raw, ["mapping_note"])) || null,
    excludedUnknownRegime: num(pick(raw, ["excluded_unknown_regime"])),
    excludedUnknownRegimeBacktest: num(pick(raw, ["excluded_unknown_regime_backtest"])),
    backtestUnknownStrategyTrades: num(pick(raw, ["backtest_unknown_strategy_trades"])),
    shadowSettledTotal: num(pick(raw, ["shadow_settled_total"])),
    backtestTradesTotal: num(pick(raw, ["backtest_trades_total"])),
    backtestSyntheticTrades: num(pick(raw, ["backtest_synthetic_trades"])),
  };
}

/* ------------------------------------------------------------------- fetch */

export async function fetchRegimeCurrent(underlying: string): Promise<RegimeCurrent> {
  const qs = new URLSearchParams({ underlying, timeframe: "5m" });
  const data = await apiRequest<RegimeLabCurrentResponse>(`/tools/regime/current?${qs.toString()}`);
  return normalizeRegimeCurrent(data);
}

export async function fetchRegimeHistory(underlying: string, days = 7): Promise<RegimeHistory> {
  const qs = new URLSearchParams({ underlying, days: String(days) });
  const data = await apiRequest<RegimeLabHistoryResponse>(`/tools/regime/history?${qs.toString()}`);
  return normalizeRegimeHistory(data);
}

export async function fetchSuitability(): Promise<SuitabilityMatrix> {
  const data = await apiRequest<RegimeSuitabilityResponse>("/tools/regime/suitability");
  return normalizeSuitability(data);
}
