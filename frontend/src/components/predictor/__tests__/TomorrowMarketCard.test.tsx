import React from "react";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fetchPredictorLatest } from "../predictorData";
import { TomorrowMarketCard } from "../TomorrowMarketCard";
import { latestEmpty, latestWithForecast } from "./predictorFixtures";

vi.mock("../predictorData", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../predictorData")>();
  return { ...actual, fetchPredictorLatest: vi.fn() };
});

const mockLatest = vi.mocked(fetchPredictorLatest);

beforeEach(() => {
  mockLatest.mockReset();
});

describe("TomorrowMarketCard", () => {
  it("shows the honest signed-out state and does not fetch", () => {
    render(<TomorrowMarketCard authenticated={false} />);
    expect(screen.getByText(/No forecast is shown while signed out/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Sign in to view forecast/ })
    ).toHaveAttribute("href", "/login?next=/dashboard");
    expect(screen.queryByText("Direction probabilities")).not.toBeInTheDocument();
    expect(mockLatest).not.toHaveBeenCalled();
  });

  it("renders probabilities, range, gap call, regime and track record", async () => {
    mockLatest.mockResolvedValue(latestWithForecast);
    render(<TomorrowMarketCard authenticated />);
    expect(await screen.findByText("Direction probabilities")).toBeInTheDocument();
    expect(screen.getByLabelText("Up probability 46.0%")).toBeInTheDocument();
    expect(screen.getByText(/25,080\.00 – 25,660\.00/)).toBeInTheDocument();
    expect(screen.getByText(/Gap up most likely \(41\.0%\)/)).toBeInTheDocument();
    expect(screen.getByText("Regime: Trend up")).toBeInTheDocument();
    expect(screen.getByText(/ADX rising/)).toBeInTheDocument();
    // Uncalibrated badge with threshold progress, in header and track record.
    expect(screen.getAllByText("Uncalibrated — 12/60 sessions scored").length).toBeGreaterThan(0);
    expect(screen.getByText("Scored sessions")).toBeInTheDocument();
    expect(screen.getByText("0.580")).toBeInTheDocument();
    expect(screen.getByText("75.0%")).toBeInTheDocument();
    expect(screen.getByText(/Target Mon 28 Dec 2026/)).toBeInTheDocument();
    expect(screen.getByText(/Educational, probabilistic forecast/)).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: /Full forecast in Regime Lab/ })
    ).toHaveAttribute("href", "/regime-lab#tomorrow-forecast");
  });

  it("shows the derived empty state when no forecast exists yet", async () => {
    mockLatest.mockResolvedValue(latestEmpty);
    render(<TomorrowMarketCard authenticated />);
    expect(await screen.findByText("No forecast yet")).toBeInTheDocument();
    expect(
      screen.getByText(/first forecast runs after today's close; next session Mon 28 Dec 2026/)
    ).toBeInTheDocument();
    expect(screen.getAllByText("Uncalibrated — 0/60 sessions scored").length).toBeGreaterThan(0);
    // Null track-record metrics are Unavailable, never fabricated zeros.
    expect(screen.getAllByText("Unavailable").length).toBeGreaterThanOrEqual(3);
  });

  it("surfaces fetch errors truthfully with a retry", async () => {
    mockLatest.mockRejectedValue(new Error("Can't reach the server right now."));
    render(<TomorrowMarketCard authenticated />);
    expect(
      await screen.findByText(/Tomorrow's market forecast unavailable/)
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Retry/ })).toBeInTheDocument();
    expect(screen.queryByText("Direction probabilities")).not.toBeInTheDocument();
  });
});
