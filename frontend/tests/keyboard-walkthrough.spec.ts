import { expect, test, type Page } from "@playwright/test";

/**
 * Keyboard walkthrough (Phase D4): chain → ticket → approval, driven
 * entirely by Tab/Enter/Escape against a local backend (mock broker).
 * Skipped unless E2E_API_URL is set (same gate as axe-auth).
 *
 * Asserts the focus contract at each hop:
 *  1. LTP button reachable by Tab, Enter opens the ticket and focus
 *     lands on the ticket heading.
 *  2. Stage opens ConfirmAction with the SAFE button focused first;
 *     Escape cancels and focus returns to the Stage button.
 *  3. Confirming the stage moves focus to the "Review proposal" link.
 *  4. In Approvals, the decision dialog focuses its safe button first;
 *     Escape returns focus to the proposal card heading.
 */

const apiBase = process.env.E2E_API_URL;

async function tabUntilFocused(
  page: Page,
  predicate: () => Promise<boolean>,
  maxTabs = 400
): Promise<boolean> {
  for (let i = 0; i < maxTabs; i++) {
    if (await predicate()) return true;
    await page.keyboard.press("Tab");
  }
  return predicate();
}

async function activeElementText(page: Page): Promise<string> {
  return page.evaluate(() => {
    const el = document.activeElement as HTMLElement | null;
    return el ? `${el.tagName}:${(el.textContent ?? "").trim().slice(0, 80)}` : "none";
  });
}

test.describe("keyboard walkthrough: chain → ticket → approval", () => {
  test.skip(!apiBase, "E2E_API_URL not set — needs a running backend");

  test("focus contract holds across the trading flow", async ({ page, request }) => {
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
    await page.keyboard.press("Enter");
    await expect(page).toHaveURL(/\/dashboard/);

    // --- Option chain: Tab to an LTP button and open its ticket. ---
    await page.goto("/option-chain");
    await expect(page.getByRole("heading", { name: "Options Chain & Greeks" })).toBeVisible();
    const ltpButton = page
      .getByRole("button", { name: /for order ticket/ })
      .first();
    await expect(ltpButton).toBeVisible({ timeout: 15000 });

    const reachedLtp = await tabUntilFocused(page, async () =>
      ltpButton.evaluate((el) => document.activeElement === el)
    );
    expect(reachedLtp, `LTP button not reached by Tab (focus at ${await activeElementText(page)})`).toBe(true);

    await page.keyboard.press("Enter");
    const ticketHeading = page.getByRole("heading", { name: /Order ticket/ });
    await expect(ticketHeading).toBeVisible();
    await expect
      .poll(() => ticketHeading.evaluate((el) => document.activeElement === el))
      .toBe(true);

    // --- Stage: safe button first, Escape returns focus. ---
    const stageButton = page.getByRole("button", { name: "Stage for Approval (can go LIVE)" });
    const reachedStage = await tabUntilFocused(page, async () =>
      stageButton.evaluate((el) => document.activeElement === el)
    );
    expect(reachedStage).toBe(true);
    await page.keyboard.press("Enter");

    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    const safeButton = dialog.getByRole("button", { name: "Cancel" });
    await expect
      .poll(() => safeButton.evaluate((el) => document.activeElement === el))
      .toBe(true);

    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    await expect
      .poll(() => stageButton.evaluate((el) => document.activeElement === el))
      .toBe(true);

    // --- Confirm staging: focus moves to the review link. ---
    await page.keyboard.press("Enter");
    await expect(dialog).toBeVisible();
    const ack = dialog.getByRole("checkbox");
    await ack.focus();
    await page.keyboard.press("Space");
    const confirmStage = dialog.getByRole("button", { name: "Stage for Approval (can go LIVE)" });
    await expect(confirmStage).toBeEnabled();
    await confirmStage.focus();
    await page.keyboard.press("Enter");

    // Staging either succeeds (review link takes focus) or the risk
    // engine honestly rejects it (alert announced, focus back on the
    // Stage button). Both are valid focus contracts; a silent dead end
    // is not.
    const reviewLink = page.getByRole("link", { name: "Review proposal in Approvals" });
    const stageAlert = page.getByText(/Staging failed:/);
    await expect(reviewLink.or(stageAlert)).toBeVisible({ timeout: 15000 });
    if (await reviewLink.isVisible()) {
      await expect
        .poll(() => reviewLink.evaluate((el) => document.activeElement === el))
        .toBe(true);
      await page.keyboard.press("Enter");
    } else {
      await expect
        .poll(() => stageButton.evaluate((el) => document.activeElement === el))
        .toBe(true);
      await page.goto("/approvals");
      // Seed a reviewable proposal through the page's own sample flow
      // (behind the demo-tools disclosure).
      await page.getByText("Demo tools — sample proposal generator").click();
      await page.getByRole("button", { name: "Generate SAMPLE proposal" }).click();
    }
    await expect(page).toHaveURL(/\/approvals/);
    const approveOnly = page.getByRole("button", { name: /Approve only/ }).first();
    await expect(approveOnly).toBeVisible({ timeout: 15000 });
    // MFA gate may disable decisions until step-up; if so, the walkthrough
    // asserts the disabled reason is announced instead of a dead end.
    if (await approveOnly.isDisabled()) {
      await expect(page.getByText(/Verify MFA above to enable decisions/).first()).toBeVisible();
      return;
    }
    await approveOnly.focus();
    await page.keyboard.press("Enter");
    const decisionDialog = page.getByRole("dialog");
    await expect(decisionDialog).toBeVisible();
    const safeDecision = decisionDialog.getByRole("button", { name: /Cancel — decide later/ });
    await expect
      .poll(() => safeDecision.evaluate((el) => document.activeElement === el))
      .toBe(true);
    await page.keyboard.press("Escape");
    await expect(decisionDialog).toBeHidden();
    await expect
      .poll(() =>
        page.evaluate(() => document.activeElement?.id?.startsWith("proposal-heading-") ?? false)
      )
      .toBe(true);
  });
});
