/**
 * Shared institutional formatting helpers for INR currency and numeric tables.
 */

export function formatNumber(
  value: string | number | null | undefined,
  decimals = 2,
  fallback = "-"
): string {
  if (value === null || value === undefined || value === "") return fallback;
  const num = Number(value);
  if (!Number.isFinite(num)) return fallback;
  return new Intl.NumberFormat("en-IN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(num);
}

export function formatInr(
  value: string | number | null | undefined,
  decimals = 2,
  {
    signed = false,
    fallback = "-",
  }: { signed?: boolean; fallback?: string } = {}
): string {
  if (value === null || value === undefined || value === "") return fallback;
  const num = Number(value);
  // Non-numeric strings pass through (e.g. "N/A"); non-finite numbers
  // ("Infinity", Infinity, NaN) fall back instead of rendering ₹∞ (L1).
  if (Number.isNaN(num)) return typeof value === "string" ? value : fallback;
  if (!Number.isFinite(num)) return fallback;
  const absFormatted = new Intl.NumberFormat("en-IN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(Math.abs(num));
  if (num < 0) return `-₹${absFormatted}`;
  if (signed && num > 0) return `+₹${absFormatted}`;
  return `₹${absFormatted}`;
}

export function formatBrokerName(raw: string | null | undefined, fallback = "MOCK"): string {
  return (raw || fallback).replaceAll("_", " ").toUpperCase();
}

/** Plain-English order-type label (A4): never render raw broker enums. */
export function orderTypeLabel(raw: string | null | undefined): string {
  switch ((raw || "").trim().toUpperCase()) {
    case "STOPLOSS_MARKET":
    case "SL-M":
      return "SL-M (market on trigger)";
    case "STOPLOSS_LIMIT":
    case "SL":
    case "SL-L":
      return "SL-L (limit on trigger)";
    case "MARKET":
      return "Market";
    case "LIMIT":
      return "Limit";
    case "":
      return "—";
    default:
      return (raw || "")
        .replaceAll("_", " ")
        .toLowerCase()
        .replace(/\b\w/g, (c) => c.toUpperCase());
  }
}

/** "HH:MM:SS IST" for last-updated stamps; "—" when no successful fetch yet. */
export function formatIstTime(epochMs: number | null | undefined): string {
  if (epochMs === null || epochMs === undefined || !Number.isFinite(epochMs)) return "—";
  const formatted = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(epochMs));
  return `${formatted} IST`;
}

/** "3s ago" / "2m 05s ago" / "1h 04m ago" for a past epoch-ms timestamp. */
export function formatRelativeAge(epochMs: number | null | undefined, nowMs: number = Date.now()): string {
  if (epochMs === null || epochMs === undefined || !Number.isFinite(epochMs)) return "—";
  const secs = Math.max(0, Math.floor((nowMs - epochMs) / 1000));
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ${String(secs % 60).padStart(2, "0")}s ago`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ${String(mins % 60).padStart(2, "0")}m ago`;
}

/** Signed P&L with direction arrow so meaning never relies on color alone (M10). */
export function formatSignedPnl(value: string | number | null | undefined, decimals = 2): string {
  if (value === null || value === undefined || value === "") return "-";
  const num = Number(value);
  if (!Number.isFinite(num)) return "-";
  if (num === 0) return formatInr(0, decimals);
  return `${num > 0 ? "▲ " : "▼ "}${formatInr(num, decimals, { signed: true })}`;
}

/** "19 Dec 2026, 15:45:12 IST" for an ISO timestamp; "—" when unparseable. */
export function formatIstDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const ms = new Date(iso).getTime();
  if (!Number.isFinite(ms)) return "—";
  const formatted = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    day: "2-digit",
    month: "short",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(ms));
  return `${formatted} IST`;
}

/**
 * FII/DII flow values are denominated in ₹ crore, not rupees — render
 * the unit explicitly so ₹1,234 cr never reads as ₹1,234 (M5).
 */
export function formatCroreInr(
  value: string | number | null | undefined,
  decimals = 0
): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return "—";
  const absFormatted = new Intl.NumberFormat("en-IN", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  }).format(Math.abs(num));
  return `${num < 0 ? "-" : ""}₹${absFormatted} cr`;
}
