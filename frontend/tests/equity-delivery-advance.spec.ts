import { expect, test, type Page } from "@playwright/test";

/**
 * Equity Delivery (CNC) advance smoke (Layer 7 frontend).
 *
 * Backend-free like ci-smoke.spec.ts: every /api/v1 response is mocked
 * with page.route, so the spec runs against `next start` in CI. It
 * verifies the five advance tabs render, trade-plan cards show the
 * trigger/no-chase/veto contract, the journal leads with expectancy
 * in R, and live CNC stays visibly locked while paper proof is unmet.
 */

const plan = {
  id: "plan-1",
  signal_id: "sig-1",
  symbol: "RELIANCE",
  sector: "Energy",
  horizon: "SWING",
  universe_tier: "CORE",
  status: "WAITING",
  trigger_price: 2500,
  entry_zone_low: 2500,
  entry_zone_high: 2540,
  no_chase_price: 2560,
  stop_loss: 2400,
  target_1: 2700,
  target_2: 2850,
  suggested_qty: 20,
  risk_inr: 2000,
  reward_risk_t1: 2,
  reward_risk_t2: 3.5,
  atr_14: 42.5,
  rs_rank_pct: 87,
  regime_state: "RISK_ON",
  accumulation_flag: true,
  actionable: true,
  veto_reasons: [],
  valid_until: "2026-12-23",
  sessions_waiting: 2,
  created_at: "2026-12-19T04:00:00Z",
  live_ltp: 2440,
  distance_to_trigger_pct: -2.4,
};

const paperProof = {
  criteria: [
    { key: "trades", label: "50 settled paper trades", met: false, current: "12", required: "50" },
    { key: "expectancy", label: "Positive expectancy", met: true, current: "+0.20R", required: "> 0R" },
  ],
  all_met: false,
  live_locked: true,
  live_lock_reasons: ["Only 12 of 50 paper trades settled"],
  paper_trades: 12,
  weeks_span: 3,
  expectancy_r: 0.2,
  max_drawdown_pct: 2,
};

const journal = {
  trades: [
    {
      id: "t1",
      symbol: "RELIANCE",
      sector: "Energy",
      entry_date: "2026-12-01",
      exit_date: "2026-12-10",
      entry_price: 2500,
      exit_price: 2700,
      qty: 20,
      r_multiple: 2,
      return_pct: 8,
      pnl_inr: 4000,
      mae_pct: -1.2,
      mfe_pct: 9.1,
      hold_sessions: 7,
      exit_reason: "TARGET_1",
      setup_type: "BREAKOUT",
      plan_vs_actual_slippage_pct: 0.1,
    },
  ],
  summary: {
    total_trades: 1,
    expectancy_r: 2,
    win_rate_pct: 100,
    profit_factor: 2,
    avg_r_win: 2,
    avg_r_loss: 0,
    max_drawdown_pct: 0,
    by_setup: [{ setup_type: "BREAKOUT", trades: 1, expectancy_r: 2 }],
  },
};

const portfolioRisk = {
  capital_inr: 500000,
  capital_is_example: true,
  heat_pct: 3.2,
  heat_cap_pct: 6,
  deployed_pct: 40,
  cash_reserve_pct: 60,
  cash_reserve_min_pct: 20,
  open_positions: 1,
  max_positions: 8,
  drawdown_pct: 1.5,
  ladder_state: "NORMAL",
  size_multiplier: 1,
  sector_risk: [{ sector: "Energy", risk_pct: 1.2, cap_pct: 2 }],
  correlation_warnings: [],
  regime: { state: "RISK_ON", size_multiplier: 1, reasons: ["NIFTY above 50DMA"] },
};

async function mockApi(page: Page) {
  await page.route("**/api/v1/**", async (route) => {
    const url = route.request().url();
    const json = (body: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    if (url.includes("/equity-delivery/plans")) return json({ plans: [plan], count: 1 });
    if (url.includes("/equity-delivery/universe"))
      return json({
        tiers: { CORE: 120, MOMENTUM: 60, WATCH_ONLY: 20 },
        surveillance_source_status: "LIVE",
        candidates: [],
      });
    if (url.includes("/equity-delivery/paper-proof")) return json(paperProof);
    if (url.includes("/equity-delivery/journal")) return json(journal);
    if (url.includes("/equity-delivery/portfolio-risk")) return json(portfolioRisk);
    if (url.includes("/equity-delivery/backtest-walkforward"))
      return json({
        total_trades: 60,
        expectancy_r: 0.3,
        win_rate_pct: 45,
        profit_factor: 1.4,
        max_drawdown_pct: 5,
        proven: false,
        caveats: ["Survivorship bias not fully removed"],
        by_factor_bucket: [{ bucket: "RS>80", trades: 20, expectancy_r: 0.5 }],
        by_regime: [{ regime: "RISK_ON", trades: 40, expectancy_r: 0.4 }],
        trades: [],
      });
    if (url.includes("/equity-delivery/signals")) return json({ signals: [] });
    if (url.includes("/equity-delivery/positions")) return json({ positions: [] });
    if (url.includes("/equity-delivery/sectors")) return json({ sectors: ["Energy"] });
    if (url.includes("/equity-delivery/agents")) return json({ agents: [] });
    if (url.includes("/equity-delivery/settings"))
      return json({
        capital_inr: 500000,
        max_sector_pct: 35,
        max_deployed_pct: 80,
        auto_trade_paper: false,
        risk_per_trade_pct: 1,
        paper_proof_mode: true,
        max_positions: 8,
        heat_cap_pct: 6,
        max_sector_risk_pct: 2,
        cash_reserve_pct: 20,
      });
    if (url.includes("/equity-delivery/analytics"))
      return json({
        closed_trades: 0,
        open_trades: 0,
        win_rate_pct: 0,
        profit_factor: 0,
        total_realized_pnl: 0,
        deployed_inr: 0,
        deployed_pct: 0,
        sector_exposure: [],
        regime: {},
      });
    if (url.includes("/risk/status"))
      return json({
        capital_inr: "500000.00",
        kill_switch_active: false,
        open_positions: 0,
        max_simultaneous_positions: 8,
        daily_loss_limit_inr: "10000.00",
        weekly_loss_limit_inr: "20000.00",
        consecutive_losses: 0,
        daily_lockout_triggered: false,
        weekly_lockout_triggered: false,
        allow_naked_short: false,
        allow_averaging_losers: false,
      });
    if (url.includes("/auth/me"))
      return json({ id: "u1", username: "e2e_admin", email: "e2e@example.in", role: "ADMIN" });
    if (url.includes("/system/health")) return json({ status: "ok" });
    if (url.includes("/notifications")) return json([]);
    return json({});
  });
}

test.describe("Equity Delivery advance (mocked API)", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      window.localStorage.setItem("aioi_access_token", "e2e-token");
      window.localStorage.setItem("aioi_refresh_token", "e2e-refresh");
    });
    await mockApi(page);
  });

  test("trade plans tab renders the plan contract and live-lock banner", async ({ page }) => {
    await page.goto("/equity-delivery");
    await expect(page.getByRole("tab", { name: /Trade Plans/ })).toBeVisible();
    await expect(page.getByText(/Live CNC locked — paper proof in progress/)).toBeVisible();
    await expect(page.getByText("RELIANCE")).toBeVisible();
    await expect(page.getByText("No-chase cap", { exact: true })).toBeVisible();
    await expect(page.getByText("2.4% below trigger")).toBeVisible();
    await expect(page.getByText(/Core 120/)).toBeVisible();
  });

  test("journal leads with expectancy in R and paper proof keeps live locked", async ({ page }) => {
    await page.goto("/equity-delivery");
    await page.getByRole("tab", { name: "Journal" }).click();
    await expect(page.getByText("Expectancy (primary)")).toBeVisible();
    await expect(page.getByText(/too few to conclude/)).toBeVisible();

    await page.getByRole("tab", { name: /Paper Proof/ }).click();
    await expect(page.getByText("Only 12 of 50 paper trades settled")).toBeVisible();
    await expect(page.getByText("50 settled paper trades")).toBeVisible();

    await page.getByRole("button", { name: "Run walk-forward" }).click();
    await expect(page.getByText(/Not proven/)).toBeVisible();
    await expect(page.getByText("Survivorship bias not fully removed")).toBeVisible();
  });

  test("portfolio tab shows heat meter and risk settings", async ({ page }) => {
    await page.goto("/equity-delivery");
    await page.getByRole("tab", { name: "Portfolio" }).click();
    await expect(page.getByText(/Drawdown ladder NORMAL/).first()).toBeVisible();
    await expect(page.getByText("Heat vs cap")).toBeVisible();
    await expect(page.getByLabel("Risk per trade %")).toBeVisible();
    await expect(page.getByText(/Example capital/)).toBeVisible();
  });

  test("LIVE switch is blocked while paper proof is unmet", async ({ page }) => {
    await page.goto("/equity-delivery");
    await page.getByRole("button", { name: "Live CNC" }).click();
    // Blocked: no MFA dialog, routed to Paper Proof with the lock reasons.
    await expect(page.getByRole("button", { name: "Enable LIVE mode" })).toHaveCount(0);
    await expect(page.getByText(/Live CNC locked — paper proof in progress/).first()).toBeVisible();
    await expect(page.getByText("50 settled paper trades")).toBeVisible();
  });
});
