import { describe, expect, it } from "vitest";
import {
  formatInr,
  formatNumber,
  formatRelativeAge,
  formatSignedPnl,
} from "@/lib/format";

describe("formatInr", () => {
  it("formats INR with Indian digit grouping", () => {
    expect(formatInr("123456.5")).toBe("₹1,23,456.50");
    expect(formatInr(1000, 0)).toBe("₹1,000");
  });

  it("renders negatives with a leading minus and signed positives with a plus", () => {
    expect(formatInr(-250.25)).toBe("-₹250.25");
    expect(formatInr(250.25, 2, { signed: true })).toBe("+₹250.25");
    expect(formatInr(250.25)).toBe("₹250.25");
  });

  it("never fabricates a value for missing input", () => {
    expect(formatInr(null)).toBe("-");
    expect(formatInr(undefined)).toBe("-");
    expect(formatInr("")).toBe("-");
    expect(formatInr(null, 2, { fallback: "Unavailable" })).toBe("Unavailable");
  });

  it("passes through non-numeric strings instead of rendering NaN", () => {
    expect(formatInr("N/A")).toBe("N/A");
  });
});

describe("formatNumber", () => {
  it("formats with fixed decimals and grouping", () => {
    expect(formatNumber("12345.678", 2)).toBe("12,345.68");
    expect(formatNumber(42, 0)).toBe("42");
  });

  it("uses the fallback for missing values", () => {
    expect(formatNumber(null)).toBe("-");
    expect(formatNumber(undefined, 2, "—")).toBe("—");
  });
});

describe("formatSignedPnl", () => {
  it("pairs colour with a direction arrow so meaning is never colour-only", () => {
    expect(formatSignedPnl(150)).toContain("▲");
    expect(formatSignedPnl(150)).toContain("+₹150.00");
    expect(formatSignedPnl(-150)).toContain("▼");
    expect(formatSignedPnl(-150)).toContain("-₹150.00");
  });

  it("renders zero without an arrow and missing as a dash", () => {
    expect(formatSignedPnl(0)).toBe("₹0.00");
    expect(formatSignedPnl(null)).toBe("-");
  });
});

describe("formatRelativeAge", () => {
  const now = 1_700_000_000_000;
  it("formats seconds, minutes and hours", () => {
    expect(formatRelativeAge(now - 5_000, now)).toBe("5s ago");
    expect(formatRelativeAge(now - 125_000, now)).toBe("2m 05s ago");
    expect(formatRelativeAge(now - 3_840_000, now)).toBe("1h 04m ago");
  });

  it("clamps future timestamps to 0s and missing to a dash", () => {
    expect(formatRelativeAge(now + 5_000, now)).toBe("0s ago");
    expect(formatRelativeAge(null, now)).toBe("—");
  });
});
