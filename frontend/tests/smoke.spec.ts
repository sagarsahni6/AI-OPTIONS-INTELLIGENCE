import { expect, test } from "@playwright/test";

test.describe("Phase 1 Terminal Foundation", () => {
  test("redirects home to dashboard and renders terminal shell", async ({ page }) => {
    await page.goto("/");
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByText("AI OPTIONS INTELLIGENCE")).toBeVisible();
    await expect(page.getByText("Overview Terminal")).toBeVisible();
    await expect(page.getByText("DISABLED BY DEFAULT")).toBeVisible();
  });

  test("login page switches between sign in and bootstrap setup", async ({ page }) => {
    await page.goto("/login");
    await expect(page.getByRole("button", { name: "Sign In to Terminal" })).toBeVisible();
    await page.getByRole("button", { name: "First-Time Setup" }).click();
    await expect(page.getByRole("button", { name: "Initialize Primary Admin" })).toBeVisible();
  });
});
