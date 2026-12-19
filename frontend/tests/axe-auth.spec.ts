import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

/**
 * Axe checks on authenticated pages (Phase D4). Requires a running
 * backend (mock broker, offline mode) with a bootstrapped admin —
 * skipped unless E2E_API_URL is set, so CI's backend-free gate is
 * unaffected. Run locally with:
 *   E2E_API_URL=http://127.0.0.1:8000/api/v1 npx playwright test tests/axe-auth.spec.ts
 *
 * Gate: zero critical or serious violations.
 */

const apiBase = process.env.E2E_API_URL;
const PAGES = [
  { name: "dashboard", path: "/dashboard" },
  { name: "approvals", path: "/approvals" },
  { name: "option-chain", path: "/option-chain" },
  { name: "risk", path: "/risk" },
  { name: "positions", path: "/positions" },
] as const;

test.describe("axe: authenticated pages", () => {
  test.skip(!apiBase, "E2E_API_URL not set — needs a running backend");

  test.beforeEach(async ({ page, request }) => {
    await request.post(`${apiBase}/auth/bootstrap`, {
      data: {
        email: "axe@aioptions.in",
        username: "axe_admin",
        full_name: "Axe Admin",
        password: "AxeStrongPassword#2026",
      },
    });
    await page.goto("/login");
    await page.getByPlaceholder("admin_trader").fill("axe_admin");
    await page.getByPlaceholder("••••••••••••").fill("AxeStrongPassword#2026");
    await page.getByRole("button", { name: "Sign In to Terminal" }).click();
    await expect(page).toHaveURL(/\/dashboard/);
  });

  for (const { name, path } of PAGES) {
    test(`axe: ${name} has no critical/serious violations`, async ({ page }) => {
      await page.goto(path);
      await page.waitForLoadState("networkidle").catch(() => {});
      const results = await new AxeBuilder({ page }).analyze();
      const blocking = results.violations.filter(
        (v) => v.impact === "critical" || v.impact === "serious"
      );
      expect(
        blocking,
        blocking
          .map(
            (v) =>
              `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s): ${v.nodes
                .slice(0, 3)
                .map((n) => n.html.slice(0, 140))
                .join(" | ")}`
          )
          .join("\n")
      ).toEqual([]);
    });
  }
});
