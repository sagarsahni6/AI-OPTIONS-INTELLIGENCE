import { expect, test } from "@playwright/test";

/**
 * Regime Lab smoke tests (backend-free, same contract as ci-smoke).
 *
 * These run against the built frontend with no API server: assertions
 * cover the signed-out honest state — the page shell renders, the
 * sign-in prompt is shown, and no regime probabilities or suitability
 * figures are fabricated while signed out.
 */

test.describe("Regime Lab (no backend)", () => {
  test("signed-out visit shows the honest sign-in state, no fake regime data", async ({
    page,
  }) => {
    await page.goto("/regime-lab");
    await expect(page.getByRole("heading", { name: "Regime Lab" })).toBeVisible();
    await expect(page.getByText(/No regime data is shown while signed out/)).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Sign in to view Regime Lab" })
    ).toBeVisible();
    // No probability bars or suitability table without a session.
    await expect(page.getByText("Bucket probabilities")).toHaveCount(0);
    await expect(page.getByText("Strategy suitability")).toHaveCount(0);
  });

  test("sign-in link preserves the regime-lab destination", async ({ page }) => {
    await page.goto("/regime-lab");
    const link = page.getByRole("link", { name: "Sign in to view Regime Lab" });
    await expect(link).toHaveAttribute("href", "/login?next=/regime-lab");
  });
});
