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
  if (!Number.isFinite(num)) return String(value);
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
  if (!Number.isFinite(num)) return String(value);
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
