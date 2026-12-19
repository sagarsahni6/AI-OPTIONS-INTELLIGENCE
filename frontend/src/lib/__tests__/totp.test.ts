import { describe, expect, it } from "vitest";
import { isValidTotpCode } from "@/lib/totp";

describe("isValidTotpCode (square-off MFA gate)", () => {
  it("accepts exactly six digits, tolerating surrounding whitespace", () => {
    expect(isValidTotpCode("123456")).toBe(true);
    expect(isValidTotpCode("  000000 ")).toBe(true);
  });

  it("rejects short, long, spaced and non-numeric codes", () => {
    expect(isValidTotpCode("")).toBe(false);
    expect(isValidTotpCode("12345")).toBe(false);
    expect(isValidTotpCode("1234567")).toBe(false);
    expect(isValidTotpCode("123 456")).toBe(false);
    expect(isValidTotpCode("12a456")).toBe(false);
    expect(isValidTotpCode("abcdef")).toBe(false);
  });
});
