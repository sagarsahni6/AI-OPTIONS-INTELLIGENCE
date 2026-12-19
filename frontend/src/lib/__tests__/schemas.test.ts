import { describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/api";
import {
  ApprovalsListSchema,
  OrdersListSchema,
  PositionsListSchema,
  RiskLimitsSchema,
  RiskStatusSchema,
  ShadowSummaryRawSchema,
  parseApiPayload,
} from "@/lib/schemas";

const validProposal = {
  id: "prop-1",
  execution_mode: "PAPER",
  underlying_name: "NIFTY",
  trading_symbol: "NIFTY26DEC25000CE",
  expiry_date: "2026-12-31",
  strike_price: "25000.00",
  option_type: "CE",
  side: "BUY",
  quantity: 65,
  order_type: "LIMIT",
  proposed_entry_price: "120.50",
  stop_loss_price: "80.00",
  target_price: "220.00",
  max_loss_inr: "2632.50",
  estimated_margin_inr: "7832.50",
  margin_is_estimated: true,
  estimated_charges_inr: "45.10",
  reward_to_risk: "2.46",
  expires_at: "2026-12-19T10:00:00Z",
  binding_hash: "abc123",
  status: "PROPOSED",
  analysis_snapshot: { strategy_code: "LONG_CALL_MOMENTUM" },
  future_backend_field: { anything: true },
};

describe("money-path schemas (D6)", () => {
  it("accepts a well-formed approvals payload and passes unknown fields through", () => {
    const out = parseApiPayload<Array<Record<string, unknown>>>(
      ApprovalsListSchema,
      [validProposal],
      "/approvals"
    );
    expect(out[0].max_loss_inr).toBe("2632.50");
    expect(out[0].future_backend_field).toEqual({ anything: true });
  });

  it("rejects a proposal whose max loss drifted to a number/object instead of a numeric string", () => {
    const drifted = { ...validProposal, max_loss_inr: 2632.5 };
    expect(() => parseApiPayload(ApprovalsListSchema, [drifted], "/approvals")).toThrow(ApiError);
    const driftedObj = { ...validProposal, estimated_margin_inr: { value: "1" } };
    expect(() => parseApiPayload(ApprovalsListSchema, [driftedObj], "/approvals")).toThrow(
      /unexpected format/
    );
  });

  it("rejects a proposal missing a money field entirely", () => {
    const { max_loss_inr: _dropped, ...missing } = validProposal;
    expect(() => parseApiPayload(ApprovalsListSchema, [missing], "/approvals")).toThrow(ApiError);
  });

  it("defaults a missing analysis_snapshot to an empty object instead of crashing", () => {
    const { analysis_snapshot: _dropped, ...noSnapshot } = validProposal;
    const out = parseApiPayload<Array<Record<string, unknown>>>(
      ApprovalsListSchema,
      [noSnapshot],
      "/approvals"
    );
    expect(out[0].analysis_snapshot).toEqual({});
  });

  it("validates positions P&L as numeric strings while allowing nullable SL/target", () => {
    const position = {
      id: "pos-1",
      trading_symbol: "NIFTY26DEC25000CE",
      side: "BUY",
      quantity: 65,
      average_entry_price: "120.50",
      current_price: "135.00",
      stop_loss_price: null,
      target_price: "220.00",
      realized_pnl_inr: "0.00",
      unrealized_pnl_inr: "942.50",
      status: "OPEN",
      delta: 0.52,
    };
    expect(parseApiPayload(PositionsListSchema, [position], "/trading/positions")).toBeTruthy();
    expect(() =>
      parseApiPayload(
        PositionsListSchema,
        [{ ...position, unrealized_pnl_inr: "942.50 INR" }],
        "/trading/positions"
      )
    ).toThrow(ApiError);
  });

  it("validates orders and risk payloads", () => {
    const order = {
      id: "ord-1",
      trading_symbol: "NIFTY26DEC25000CE",
      side: "BUY",
      quantity: 65,
      filled_quantity: 65,
      status: "FILLED",
      created_at: "2026-12-19T04:00:00Z",
      average_fill_price: "120.50",
    };
    expect(parseApiPayload(OrdersListSchema, [order], "/trading/orders")).toBeTruthy();
    expect(() =>
      parseApiPayload(OrdersListSchema, [{ ...order, quantity: "65" }], "/trading/orders")
    ).toThrow(ApiError);

    const status = {
      capital_inr: "50000.00",
      kill_switch_active: false,
      open_positions: 1,
      max_simultaneous_positions: 2,
      daily_loss_limit_inr: "2000.00",
      weekly_loss_limit_inr: "4000.00",
      consecutive_losses: 0,
      daily_lockout_triggered: false,
      weekly_lockout_triggered: false,
      allow_naked_short: false,
      allow_averaging_losers: false,
    };
    expect(parseApiPayload(RiskStatusSchema, status, "/risk/status")).toBeTruthy();
    expect(() =>
      parseApiPayload(RiskStatusSchema, { ...status, kill_switch_active: "false" }, "/risk/status")
    ).toThrow(ApiError);

    const limits = {
      capital_inr: "50000.00",
      risk_per_trade_pct: "2.00",
      max_risk_per_trade_pct: "2.00",
      daily_loss_limit_pct: "4.00",
      weekly_loss_limit_pct: "8.00",
      max_simultaneous_positions: 2,
      consecutive_loss_pause_count: 3,
      max_open_exposure_pct: "60.00",
      max_bid_ask_spread_pct: "2.00",
      allow_naked_short: false,
      allow_averaging_losers: false,
      kill_switch_active: false,
    };
    expect(parseApiPayload(RiskLimitsSchema, limits, "/risk/limits")).toBeTruthy();
  });

  it("pins shadow-summary numeric types without requiring every block", () => {
    expect(
      parseApiPayload(
        ShadowSummaryRawSchema,
        {
          by_status: { SETTLED: 12 },
          expectancy_by_strategy_regime: [
            { strategy_code: "X", expectancy_inr: "150.25", n_settled: 12 },
          ],
          calibration: { settled_outcomes: 12, min_required: 200 },
        },
        "/strategies/shadow/summary"
      )
    ).toBeTruthy();
    expect(() =>
      parseApiPayload(
        ShadowSummaryRawSchema,
        { expectancy_by_strategy_regime: [{ expectancy_inr: { bad: true } }] },
        "/strategies/shadow/summary"
      )
    ).toThrow(ApiError);
  });

  it("logs the issue summary on failure", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => parseApiPayload(ApprovalsListSchema, [{ id: 1 }], "/approvals")).toThrow();
    expect(spy).toHaveBeenCalledWith(expect.stringContaining("[api-schema]"));
    spy.mockRestore();
  });
});
