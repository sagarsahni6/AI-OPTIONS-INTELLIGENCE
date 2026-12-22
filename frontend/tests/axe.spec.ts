import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

/**
 * Axe accessibility checks (Phase D4/D5) on the pages reachable without
 * a backend session. Authenticated pages (approvals, option-chain, risk,
 * positions) need a live API + seeded admin, so they are covered by the
 * manual keyboard/landmark checklist in the Phase D report and by the
 * unit tests around ConfirmAction/StaleChip; this spec gates the
 * unauthenticated shell that every operator sees first.
 *
 * Gate: zero critical or serious violations.
 */

const PAGES = [
  { name: "login", path: "/login" },
  { name: "dashboard (signed out)", path: "/dashboard" },
  { name: "strategy generator (signed out)", path: "/strategy-generator" },
] as const;

for (const { name, path } of PAGES) {
  test(`axe: ${name} has no critical/serious violations`, async ({ page }) => {
    await page.goto(path);
    // Let client rendering settle (auth check, shell mount).
    await page.waitForLoadState("networkidle").catch(() => {});
    const results = await new AxeBuilder({ page }).analyze();
    const blocking = results.violations.filter(
      (v) => v.impact === "critical" || v.impact === "serious"
    );
    expect(
      blocking,
      blocking
        .map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s)`)
        .join("\n")
    ).toEqual([]);
  });
}
