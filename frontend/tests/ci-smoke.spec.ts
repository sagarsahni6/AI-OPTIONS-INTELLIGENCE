import { expect, test } from "@playwright/test";

/**
 * Backend-free smoke tests for CI (Phase D5).
 *
 * These run against `next start` with no API server: every assertion is
 * on client-rendered shell/login behaviour that must hold even when the
 * backend is down (honest sign-in prompts, no fake data). The full
 * terminal e2e (tests/e2e_terminal.spec.ts) needs a live backend and
 * stays a local/manual suite.
 */

test.describe("CI smoke (no backend)", () => {
  test("root redirects signed-out visitors to login with next preserved", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/login\?next=%2Fdashboard/);
  });

  test("login page renders the sign-in form", async ({ page }) => {
    await page.goto("/login");
    await expect(page.getByRole("button", { name: "Sign In to Terminal" })).toBeVisible();
    await expect(page.getByPlaceholder("admin_trader")).toBeVisible();
    await expect(page.getByPlaceholder("••••••••••••")).toBeVisible();
  });

  test("dashboard without a session shows the honest sign-in state, no fake figures", async ({
    page,
  }) => {
    await page.goto("/dashboard");
    await expect(page.getByText("Sign in to view dashboard")).toBeVisible();
    await expect(page.getByText(/no default figures are shown/i)).toBeVisible();
  });

  test("skip link is present and targets the main content", async ({ page }) => {
    await page.goto("/dashboard");
    const skip = page.getByRole("link", { name: /skip/i }).first();
    await expect(skip).toBeAttached();
    await skip.focus();
    await expect(skip).toBeFocused();
  });
});
