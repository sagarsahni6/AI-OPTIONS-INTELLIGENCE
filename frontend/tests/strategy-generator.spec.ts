import { expect, test } from "@playwright/test";

/**
 * POP Strategy Generator smoke tests (backend-free, same contract as
 * regime-lab.spec.ts).
 *
 * These run against the built frontend with no API server: assertions
 * cover the signed-out honest state — the page shell renders, the
 * sign-in prompt is shown, and no candidates, POP figures or controls
 * are fabricated while signed out.
 */

test.describe("POP Strategy Generator (no backend)", () => {
  test("signed-out visit shows the honest sign-in state, no fake generator data", async ({
    page,
  }) => {
    await page.goto("/strategy-generator");
    await expect(
      page.getByRole("heading", { name: "POP Strategy Generator" })
    ).toBeVisible();
    await expect(
      page.getByText(/No generator data is shown while signed out/)
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Sign in to view POP Strategy Generator" })
    ).toBeVisible();
    // No controls or results without a session.
    await expect(page.getByRole("button", { name: /Generate strategies/ })).toHaveCount(0);
    await expect(page.getByText("POP vs EV — Pareto view")).toHaveCount(0);
    await expect(page.getByText("Send to Paper")).toHaveCount(0);
  });

  test("sign-in link preserves the strategy-generator destination", async ({ page }) => {
    await page.goto("/strategy-generator");
    const link = page.getByRole("link", {
      name: "Sign in to view POP Strategy Generator",
    });
    await expect(link).toHaveAttribute("href", "/login?next=/strategy-generator");
  });
});
