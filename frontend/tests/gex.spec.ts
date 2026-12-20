import { expect, test } from "@playwright/test";

/**
 * GEX Visualizer (Tool 1) smoke tests.
 *
 * Like ci-smoke.spec.ts these run against `next start` with no API
 * server: every assertion is on client-rendered shell behaviour that
 * must hold even when the backend is down — the page header, the honest
 * signed-out state, and no fabricated GEX figures.
 */

test.describe("GEX Visualizer (no backend)", () => {
  test("renders the GEX Visualizer header inside the terminal shell", async ({ page }) => {
    await page.goto("/gex");
    await expect(page.getByRole("heading", { name: "GEX Visualizer", level: 1 })).toBeVisible();
    // Shell brand text is responsive-hidden on mobile; the nav entry is
    // the stable shell signal across viewports.
    await expect(page.getByRole("link", { name: /GEX Visualizer/ }).first()).toBeAttached();
  });

  test("signed-out visitors get the honest sign-in state, no fake figures", async ({ page }) => {
    await page.goto("/gex");
    await expect(page.getByText("Sign in to view GEX Visualizer")).toBeVisible();
    await expect(page.getByText(/no default figures are shown/i)).toBeVisible();
    // No GEX numbers may render without a session/backend.
    await expect(page.getByText(/Net GEX \(all strikes\)/)).toHaveCount(0);
    await expect(page.getByLabel(/Hypothetical spot shift/)).toHaveCount(0);
  });

  test("sign-in link preserves the /gex destination", async ({ page }) => {
    await page.goto("/gex");
    const signIn = page.getByRole("link", { name: /Sign in to view GEX Visualizer/ });
    await expect(signIn).toHaveAttribute("href", /\/login\?next=%2Fgex|\/login\?next=\/gex/);
  });
});
