import { expect, test } from "@playwright/test";

test.describe("AI Options Intelligence Full Terminal E2E", () => {
  test("bootstrap admin, sign in, inspect market/option-chain/scanner/paper/risk/approvals", async ({
    page,
    request,
  }) => {
    const apiBase = process.env.E2E_API_URL || "http://127.0.0.1:8000/api/v1";

    // Ensure first admin exists (ignore 409 if already seeded)
    await request.post(`${apiBase}/auth/bootstrap`, {
      data: {
        email: "e2e@aioptions.in",
        username: "e2e_admin",
        full_name: "E2E Admin",
        password: "E2EStrongPassword#2026",
      },
    });

    // 1. Login via UI
    await page.goto("/login");
    await page.getByPlaceholder("admin_trader").fill("e2e_admin");
    await page.getByPlaceholder("••••••••••••").fill("E2EStrongPassword#2026");
    await page.getByRole("button", { name: "Sign In to Terminal" }).click();
    await expect(page).toHaveURL(/\/dashboard/);
    await expect(page.getByText("₹50000.00").first()).toBeVisible();
    await expect(page.getByText("DISABLED BY DEFAULT")).toBeVisible();

    // 2. Live Market + Candlestick Chart
    await page.goto("/market");
    await expect(page.getByText("Live Market & Charts")).toBeVisible();
    await expect(page.getByText("NIFTY").first()).toBeVisible();

    // 3. Option Chain
    await page.goto("/option-chain");
    await expect(page.getByText("Options Chain & Greeks")).toBeVisible();
    await expect(page.getByText("ATM").first()).toBeVisible({ timeout: 10000 });

    // 4. AI Scanner
    await page.goto("/ai-scanner");
    await page.getByRole("button", { name: "Run Multi-Agent Scan" }).click();
    await expect(page.getByText("NIFTY").first()).toBeVisible({ timeout: 15000 });

    // 5. Paper Trading Order & Reset
    await page.goto("/paper-trading");
    await expect(page.getByText("Paper Trading Engine")).toBeVisible();
    await expect(page.getByRole("button", { name: "Place 1-Lot Paper Buy" })).toBeEnabled({
      timeout: 10000,
    });
    await page.getByRole("button", { name: "Place 1-Lot Paper Buy" }).click();
    await expect(page.getByText("FILLED").first()).toBeVisible({ timeout: 10000 });
    await page.getByRole("button", { name: "Reset Account" }).click();
    await expect(page.getByText("Paper account reset to ₹50,000.00.")).toBeVisible();

    // 6. Approvals Workflow
    await page.goto("/approvals");
    await page.getByRole("button", { name: "Generate Risk-Checked Proposal" }).click();
    await expect(page.getByRole("button", { name: "Approve Proposal" }).first()).toBeVisible({
      timeout: 10000,
    });
    await page.getByRole("button", { name: "Approve Proposal" }).first().click();
    await expect(page.getByText("Proposal approved.")).toBeVisible();

    // 7. Risk Center & Kill Switch
    await page.goto("/risk");
    await expect(page.getByText("Risk Center & Kill Switch")).toBeVisible();
    await page.getByRole("button", { name: "Activate Kill Switch" }).click();
    await expect(page.getByText("KILL SWITCH ACTIVE").first()).toBeVisible();
    await page.getByRole("button", { name: "Deactivate" }).click();
    await expect(page.getByText("RISK ENGINE NORMAL")).toBeVisible();
  });
});
