import { expect, test } from "@playwright/test";

/**
 * Trade Review Coach journal states.
 *
 * House pattern (see smoke.spec.ts): unauthenticated pages must not leak
 * journal/coach data. Authenticated coach flows are covered by the backend
 * integration tests (test_trade_coach_api.py) and coachData unit tests.
 */
test.describe("Trade Review Coach on the journal page", () => {
  test("signed-out journal shows the sign-in prompt and no coach data", async ({ page }) => {
    await page.goto("/journal");
    await expect(page.getByRole("heading", { name: "Trade Journal" })).toBeVisible();
    await expect(page.getByRole("link", { name: "Sign in to view journal" })).toBeVisible();
    await expect(page.getByText("Trade Review Coach — last 28 days")).toHaveCount(0);
    await expect(page.getByRole("button", { name: /coach review for/i })).toHaveCount(0);
    await expect(page.getByText("Costliest habits")).toHaveCount(0);
  });

  test("journal tabs remain reachable while signed out", async ({ page }) => {
    await page.goto("/journal");
    await expect(page.getByRole("button", { name: "Trade journal (real trades)" })).toBeVisible();
    await expect(page.getByRole("button", { name: "Shadow (counterfactual)" })).toBeVisible();
  });
});
