import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page } from "@playwright/test";

/**
 * Live Market & Chart advance (Phases 1–3 frontend), backend-free:
 * signed-out honest state + axe, and chart controls / probability bar with
 * a mocked /api/v1 (same page.route convention as equity-delivery-advance).
 */

function candles(count = 60) {
  const start = Date.parse("2026-12-24T03:45:00Z");
  return Array.from({ length: count }, (_, i) => {
    const base = 25300 + i * 2;
    return {
      candle_ts_utc: new Date(start + i * 300_000).toISOString(),
      open_price: base,
      high_price: base + 12,
      low_price: base - 8,
      close_price: base + 5,
      volume: 1000 + i,
    };
  });
}
const pts = (fn: (i: number) => number) =>
  candles().map((c, i) => ({ time: c.candle_ts_utc, value: fn(i) }));

async function mockApi(page: Page) {
  await page.route("**/api/v1/**", async (route) => {
    const url = route.request().url();
    const json = (body: unknown) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(body) });
    if (url.includes("/market/indices"))
      return json([
        { trading_symbol: "NIFTY", underlying_name: "NIFTY", ltp: "25420.00", change: "80.00", change_pct: "0.32", provenance: "LIVE" },
        { trading_symbol: "BANKNIFTY", underlying_name: "BANKNIFTY", ltp: "53200.00", change: "-40.00", change_pct: "-0.08", provenance: "LIVE" },
        { trading_symbol: "FINNIFTY", underlying_name: "FINNIFTY", ltp: "24100.00", change: "25.00", change_pct: "0.10", provenance: "LIVE" },
      ]);
    if (url.includes("/market/candles")) return json({ candles: candles(), has_more: false });
    if (url.includes("/market/indicators"))
      return json({
        as_of: "2026-12-24T08:45:00Z",
        series: {
          "ema:9": pts((i) => 25310 + i * 2),
          "ema:20": pts((i) => 25300 + i * 2),
          "rsi:14": pts(() => 55),
          "macd:12:26:9": { macd: pts(() => 4), signal: pts(() => 3), histogram: pts(() => 1) },
          "vwap_bands:1:2": {
            vwap: pts((i) => 25320 + i),
            upper_1: pts((i) => 25360 + i),
            lower_1: pts((i) => 25280 + i),
            upper_2: pts((i) => 25400 + i),
            lower_2: pts((i) => 25240 + i),
          },
          "volume_ma:20": pts(() => 1000),
        },
      });
    if (url.includes("/analytics/indicators"))
      return json({
        ema_9: "25400", ema_20: "25380", ema_50: "25300", vwap: "25360", rsi_14: "55",
        macd: "4.2", atr_14: "38", adx_14: "22", support_levels: ["25200"], resistance_levels: ["25500"],
        breakout_signal: "NONE", supertrend: "25250", supertrend_direction: "BULLISH",
        vwap_upper_1sd: "25400", vwap_lower_1sd: "25320",
        series: { ema9: pts((i) => 25310 + i * 2), ema20: pts((i) => 25300 + i * 2), vwap: pts((i) => 25320 + i) },
      });
    if (url.includes("/analytics/market-regime")) return json({ regime: "TRENDING_UP", bias: "BULLISH", trend_strength: "MODERATE", volatility_regime: "NORMAL" });
    if (url.includes("/analytics/mtf-confluence"))
      return json({ bias: "BULLISH", alignment_score: 70, timeframes: { "5m": { bias: "BULLISH", rsi_14: "55", supertrend: "25250" } } });
    if (url.includes("/analytics/sectors")) return json({ benchmark: "NIFTY", sectors: [] });
    if (url.includes("/market/quotes")) return json({ ltp: "25420.00", quote_ts_utc: "2026-12-24T08:45:00Z" });
    if (url.includes("/market/chart-prefs")) return json({});
    if (url.includes("/market/chart-overlays"))
      return json({
        as_of: "2026-12-24T08:44:00Z", stale_seconds: 30,
        oi_walls: [{ strike: 25500, side: "CE", oi: 1200000 }, { strike: 25300, side: "PE", oi: 900000 }],
        max_pain: 25400, gamma_flip: 25350,
        pcr_series: pts(() => 1.05), ivp: 42,
        expiry: { is_expiry_day: false, expected_move_band: null, pin_zone: null, cutoff_markers: [] },
        position_markers: [], event_markers: [],
      });
    if (url.includes("/market/drawings")) return json({ drawings: [] });
    if (url.includes("/market/watchlist"))
      return json([
        { underlying_name: "NIFTY", trading_symbol: "NIFTY", ltp: "25420", change_pct: 0.32 },
        { underlying_name: "RELIANCE", trading_symbol: "RELIANCE", ltp: "2980", change_pct: -0.4 },
      ]);
    if (url.includes("/market/instruments")) return json({ instruments: [{ underlying_name: "HDFCBANK" }] });
    if (url.includes("/market/breadth"))
      return json({ as_of: "2026-12-24T08:44:00Z", stale_seconds: 20, advances: 32, declines: 17, unchanged: 1, tiles: [{ symbol: "RELIANCE", change_pct: 1.2 }, { symbol: "TCS", change_pct: -0.8 }] });
    if (url.includes("/market/movers"))
      return json({ as_of: "2026-12-24T08:44:00Z", gainers: [{ symbol: "RELIANCE", change_pct: 1.2, ltp: 2980, sparkline: [2900, 2940, 2980] }], losers: [] });
    if (url.includes("/market/vix")) return json({ as_of: "2026-12-24T08:44:00Z", level: 13.4, change_pct: -2.1, ivp: 42, regime: "Calm volatility regime." });
    if (url.includes("/market/fii-dii")) return json({ as_of: "2026-12-23", fii_cash_net: -850, dii_cash_net: 1120 });
    if (url.includes("/market/events/upcoming"))
      return json({ events: [{ label: "NIFTY weekly expiry", at: "2026-12-30T10:00:00Z", kind: "EXPIRY" }] });
    if (url.includes("/market/strike-ladder"))
      return json({
        as_of: "2026-12-24T08:44:00Z", stale_seconds: 20, spot: 25420, expiry: "2026-12-30",
        rows: [
          { strike: 25400, ce: { oi: 800000, oi_change: 50000, ltp: 92.5 }, pe: { oi: 700000, oi_change: 20000, ltp: 71.0 } },
          { strike: 25500, ce: { oi: 1200000, oi_change: 90000, ltp: 48.2 }, pe: { oi: 400000, oi_change: -10000, ltp: 128.4 } },
        ],
      });
    if (url.includes("/market/strike-candles")) return json({ candles: candles(30), provenance: "RECORDER" });
    if (url.includes("/market/next-candle/history")) return json({ history: [] });
    if (url.includes("/market/next-candle"))
      return json({
        prediction: {
          target_start: "2026-12-24T08:50:00Z", p_up: 0.46, p_flat: 0.18, p_down: 0.36,
          range_band: [25380, 25500], close_band: [25410, 25470], expected_range_pts: 120,
          drivers: ["Price above VWAP", "Positive gamma regime"], calibrated: false, model_version: "v1-rules",
        },
        track_record: { scored_count: 120, brier: 0.61, base_rate_brier: 0.63, interval_coverage_70: 0.68, hit_rate: 0.52, calibrated: false },
      });
    if (url.includes("/auth/me")) return json({ id: "u1", username: "e2e_admin", email: "e2e@example.in", role: "ADMIN" });
    if (url.includes("/system/health")) return json({ status: "ok" });
    if (url.includes("/notifications")) return json([]);
    return json({});
  });
}

test.describe("Market advance signed out", () => {
  test("honest signed-out state, no placeholder data, axe clean", async ({ page }) => {
    await page.goto("/market");
    await expect(page.getByRole("link", { name: /Sign in to view market/ })).toBeVisible();
    await expect(page.getByText(/No placeholder market data/)).toBeVisible();
    await expect(page.getByText(/Chart UNAVAILABLE while signed out/)).toBeVisible();
    await expect(page.getByRole("radio", { name: "Heikin-Ashi" })).toBeVisible();
    await expect(page.getByText(/END-OF-DAY/)).toBeVisible();
    const results = await new AxeBuilder({ page }).analyze();
    const blocking = results.violations.filter((v) => v.impact === "critical" || v.impact === "serious");
    expect(
      blocking,
      blocking.map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s)`).join("\n")
    ).toEqual([]);
  });
});

test.describe("Market advance mocked API", () => {
  test.beforeEach(async ({ page }) => {
    await page.addInitScript(() => {
      window.localStorage.setItem("aioi_access_token", "e2e-token");
      window.localStorage.setItem("aioi_refresh_token", "e2e-refresh");
    });
    await mockApi(page);
  });

  test("chart controls, panes, overlays and probability bar render", async ({ page }) => {
    await page.goto("/market");
    await expect(page.getByRole("radiogroup", { name: "Chart type" })).toBeVisible();
    await expect(page.getByRole("button", { name: /RSI ON/ })).toBeVisible();
    await expect(page.getByRole("button", { name: /MACD OFF/ })).toBeVisible();
    await expect(page.getByRole("button", { name: /Trendline drawing tool/ })).toBeVisible();
    await expect(page.getByRole("button", { name: /Fullscreen chart/ })).toBeVisible();
    await expect(page.getByText(/60 candles loaded/)).toBeVisible();
    // probability bar always visible; ghost opt-in default off
    await expect(page.getByText("Up 46%")).toBeVisible();
    await expect(page.getByText("Down 36%")).toBeVisible();
    await expect(page.getByText(/NOT CALIBRATED YET/)).toBeVisible();
    await expect(page.getByRole("button", { name: /Ghost candle OFF/ })).toContainText("OFF");
    await expect(page.getByText(/120 scored/)).toBeVisible();
    // panels
    await expect(page.getByText(/Advances 32/)).toBeVisible();
    await expect(page.getByText(/Strike ladder · NIFTY/)).toBeVisible();
    await expect(page.getByText(/NIFTY weekly expiry/)).toBeVisible();
    const results = await new AxeBuilder({ page }).analyze();
    const blocking = results.violations.filter((v) => v.impact === "critical" || v.impact === "serious");
    expect(
      blocking,
      blocking.map((v) => `${v.id} (${v.impact}): ${v.help} — ${v.nodes.length} node(s)`).join("\n")
    ).toEqual([]);
  });

  test("1m timeframe explains why no prediction; strike click opens premium chart", async ({ page }) => {
    await page.goto("/market");
    await expect(page.getByText("Up 46%")).toBeVisible();
    await page.getByRole("radio", { name: "1m", exact: true }).click();
    await expect(page.getByText(/microstructure noise/)).toBeVisible();
    await page.getByRole("button", { name: /Chart NIFTY 25500 CE premium/ }).click();
    await expect(page.getByText(/25500 CE premium/)).toBeVisible();
    await expect(page.getByText(/source: RECORDER/)).toBeVisible();
  });
});
