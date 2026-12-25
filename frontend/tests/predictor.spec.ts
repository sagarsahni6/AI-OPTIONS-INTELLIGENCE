import AxeBuilder from "@axe-core/playwright";
import { expect, test } from "@playwright/test";

/**
 * Tomorrow Market Predictor smoke tests (backend-free, same contract as
 * ci-smoke / regime-lab specs).
 *
 * The predictor lives on existing surfaces only — a "Tomorrow's Market"
 * card on the dashboard and a "Tomorrow forecast" section in Regime Lab
 * (no new page, per Sagar 2026-12-24). Signed out, the dashboard card
 * shows its honest sign-in state with no fabricated probabilities, and
 * the Regime Lab section (inside the signed-in content) does not render
 * at all.
 */

test.describe("Tomorrow Market Predictor (no backend)", () => {
  test("dashboard card shows the honest signed-out state, no fake forecast", async ({
    page,
  }) => {
    await page.goto("/dashboard");
    await expect(
      page.getByRole("heading", { name: "Tomorrow's Market" })
    ).toBeVisible();
    await expect(
      page.getByText(/No forecast is shown while signed out/)
    ).toBeVisible();
    const signIn = page.getByRole("link", { name: "Sign in to view forecast" });
    await expect(signIn).toBeVisible();
    await expect(signIn).toHaveAttribute("href", "/login?next=/dashboard");
    // Link into the existing Regime Lab section, not a new page.
    await expect(
      page.getByRole("link", { name: /Full forecast in Regime Lab/ })
    ).toHaveAttribute("href", "/regime-lab#tomorrow-forecast");
    // No probability bars, range band or track record without a session.
    await expect(page.getByText("Direction probabilities")).toHaveCount(0);
    await expect(page.getByText(/Expected range/)).toHaveCount(0);
    await expect(page.getByText(/Uncalibrated —/)).toHaveCount(0);
  });

  test("regime lab section does not render signed out, no fake forecast data", async ({
    page,
  }) => {
    await page.goto("/regime-lab");
    await expect(page.getByRole("heading", { name: "Regime Lab" })).toBeVisible();
    await expect(page.getByText(/No regime data is shown while signed out/)).toBeVisible();
    await expect(
      page.getByRole("heading", { name: "Tomorrow forecast" })
    ).toHaveCount(0);
    await expect(
      page.getByRole("button", { name: /Run (evening|morning) forecast/ })
    ).toHaveCount(0);
    await expect(page.getByText("Direction probabilities")).toHaveCount(0);
    await expect(page.getByText("Scoring history")).toHaveCount(0);
  });

  for (const { name, path } of [
    { name: "dashboard with predictor card (signed out)", path: "/dashboard" },
    { name: "regime lab (signed out)", path: "/regime-lab" },
  ] as const) {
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
          .map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s)`)
          .join("\n")
      ).toEqual([]);
    });
  }
});
