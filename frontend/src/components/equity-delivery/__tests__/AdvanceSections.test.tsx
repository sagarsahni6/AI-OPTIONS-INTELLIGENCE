import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PaperProofSection, PlansSection, SignalAdvanceBadges } from "@/components/equity-delivery/AdvanceSections";
import type { DeliverySignal } from "@/components/equity-delivery/types";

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
  actionable: false,
  veto_reasons: ["Regime size multiplier is 0"],
  valid_until: "2026-12-23",
  sessions_waiting: 2,
  created_at: "2026-12-19T04:00:00Z",
  live_ltp: 2440,
  distance_to_trigger_pct: -2.4,
};

const universe = {
  tiers: { CORE: 120, MOMENTUM: 60, WATCH_ONLY: 20 },
  surveillance_source_status: "LIVE",
  candidates: [],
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

function jsonResponse(body: unknown): Response {
  return {
    ok: true,
    status: 200,
    json: async () => body,
  } as unknown as Response;
}

beforeEach(() => {
  window.localStorage.setItem("aioi_access_token", "test-token");
});

afterEach(() => {
  window.localStorage.clear();
  vi.unstubAllGlobals();
});

describe("AdvanceSections", () => {
  it("renders a waiting plan card with trigger, no-chase cap and veto reasons", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url.includes("/equity-delivery/plans")) return jsonResponse({ plans: [plan], count: 1 });
        if (url.includes("/equity-delivery/universe")) return jsonResponse(universe);
        throw new Error(`unexpected fetch ${url}`);
      })
    );
    render(<PlansSection />);
    expect(await screen.findByText("RELIANCE")).toBeInTheDocument();
    expect(screen.getByText("Waiting for trigger")).toBeInTheDocument();
    expect(screen.getByText("No-chase cap")).toBeInTheDocument();
    expect(screen.getByText("Why this plan is not actionable")).toBeInTheDocument();
    expect(screen.getByText("Regime size multiplier is 0")).toBeInTheDocument();
    expect(screen.getByText("2.4% below trigger")).toBeInTheDocument();
  });

  it("shows an honest error (not fabricated zeros) when the plans API fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new Error("network down");
      })
    );
    render(<PlansSection />);
    expect((await screen.findAllByText(/Can't reach the server/)).length).toBeGreaterThan(0);
    expect(screen.queryByText("RELIANCE")).not.toBeInTheDocument();
  });

  it("renders the live-lock banner with reasons and criteria progress", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (url.includes("/equity-delivery/paper-proof")) return jsonResponse(paperProof);
        throw new Error(`unexpected fetch ${url}`);
      })
    );
    render(<PaperProofSection />);
    expect(await screen.findByText(/Live CNC locked — paper proof in progress/)).toBeInTheDocument();
    expect(screen.getByText("Only 12 of 50 paper trades settled")).toBeInTheDocument();
    expect(screen.getByText("50 settled paper trades")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("1 / 2 met")).toBeInTheDocument());
  });

  it("signal badges render advance fields and stay silent when absent", () => {
    const base = { symbol: "RELIANCE" } as DeliverySignal;
    const { rerender, container } = render(<SignalAdvanceBadges signal={base} />);
    expect(container.textContent).toBe("");
    rerender(
      <SignalAdvanceBadges
        signal={{
          ...base,
          universe_tier: "WATCH_ONLY",
          rs_rank_pct: 42,
          actionable: false,
          veto_reasons: ["Surveillance list"],
        }}
      />
    );
    expect(screen.getAllByText("Watch only").length).toBeGreaterThan(0);
    expect(screen.getByText("RS 42")).toBeInTheDocument();
    expect(screen.getByText("Surveillance list")).toBeInTheDocument();
  });
});
