/**
 * Client-side TOTP shape check for MFA step-up gates (square-off-all,
 * live-mode enable). This only rejects obviously malformed codes before
 * a round-trip; the server remains the authority on validity.
 */
export function isValidTotpCode(code: string): boolean {
  return /^\d{6}$/.test(code.trim());
}
