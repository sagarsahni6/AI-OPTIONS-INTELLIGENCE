import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  fetchPredictorHistory,
  fetchPredictorLatest,
  runPredictorForecast,
} from "../predictorData";
import { PredictorRegimeSection } from "../PredictorRegimeSection";
import {
  forecast,
  latestEmpty,
  latestWithForecast,
  scoredHistory,
} from "./predictorFixtures";

vi.mock("../predictorData", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../predictorData")>();
  return {
    ...actual,
    fetchPredictorLatest: vi.fn(),
    fetchPredictorHistory: vi.fn(),
    runPredictorForecast: vi.fn(),
  };
});

const mockLatest = vi.mocked(fetchPredictorLatest);
const mockHistory = vi.mocked(fetchPredictorHistory);
const mockRun = vi.mocked(runPredictorForecast);

beforeEach(() => {
  mockLatest.mockReset();
  mockHistory.mockReset();
  mockRun.mockReset();
});

describe("PredictorRegimeSection", () => {
  it("renders both version slots, feature snapshot, scoring history and calibration progress", async () => {
    mockLatest.mockResolvedValue(latestWithForecast);
    mockHistory.mockResolvedValue(scoredHistory);
    render(<PredictorRegimeSection authenticated />);

    expect(
      await screen.findByText(/Evening version — Mon 28 Dec 2026/)
    ).toBeInTheDocument();
    // Morning version honestly absent for this target date.
    expect(
      screen.getByText(/No morning forecast for this target date yet/)
    ).toBeInTheDocument();
    // Explanation + regime probabilities in the detailed card.
    expect(
      screen.getByText("Trend inputs lean up, but the band stays wide.")
    ).toBeInTheDocument();
    expect(screen.getByText(/Regime probabilities:/)).toBeInTheDocument();

    // Feature snapshot: unavailable shown honestly, stale flagged.
    expect(screen.getByText("fii_flow_cr")).toBeInTheDocument();
    expect(screen.getAllByText("Unavailable").length).toBeGreaterThan(0);
    expect(screen.getByText("Stale")).toBeInTheDocument();
    expect(screen.getByText("adx_14")).toBeInTheDocument();

    // Scoring history: scored row + pending row.
    expect(screen.getByText("Pending — not scored yet")).toBeInTheDocument();
    expect(screen.getByText("Hit")).toBeInTheDocument();
    expect(screen.getByText("Wrong")).toBeInTheDocument();
    expect(screen.getByText(/\+0\.18%/)).toBeInTheDocument();

    // Calibration: progress + insufficient-data curve state under 60.
    expect(screen.getAllByText("Uncalibrated — 12/60 sessions scored").length).toBeGreaterThan(0);
    expect(
      screen.getByText(/Insufficient data for a calibration curve: 48 more scored sessions/)
    ).toBeInTheDocument();
  });

  it("shows the empty state and empty history before the first forecast", async () => {
    mockLatest.mockResolvedValue(latestEmpty);
    mockHistory.mockResolvedValue([]);
    render(<PredictorRegimeSection authenticated />);
    expect(await screen.findByText("No forecast yet")).toBeInTheDocument();
    expect(
      screen.getByText(/first forecast runs after today's close; next session Mon 28 Dec 2026/)
    ).toBeInTheDocument();
    expect(screen.getByText("No forecasts recorded yet")).toBeInTheDocument();
  });

  it("runs a forecast, disables buttons in flight, and only then claims success", async () => {
    mockLatest.mockResolvedValue(latestEmpty);
    mockHistory.mockResolvedValue([]);
    let resolveRun: (value: typeof forecast) => void = () => {};
    mockRun.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRun = resolve;
        })
    );
    render(<PredictorRegimeSection authenticated />);
    const evening = await screen.findByRole("button", {
      name: /Run evening forecast/,
    });
    fireEvent.click(evening);
    // In flight: both run buttons disabled, no success claim yet.
    await waitFor(() => expect(evening).toBeDisabled());
    expect(
      screen.getByRole("button", { name: /Run morning forecast/ })
    ).toBeDisabled();
    expect(screen.queryByText(/forecast generated for/)).not.toBeInTheDocument();
    expect(mockRun).toHaveBeenCalledWith("evening");

    resolveRun(forecast);
    expect(
      await screen.findByText(/Evening forecast generated for Mon 28 Dec 2026/)
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: /Run evening forecast/ })
      ).not.toBeDisabled()
    );
  });

  it("surfaces run failures truthfully, never as silent success", async () => {
    mockLatest.mockResolvedValue(latestWithForecast);
    mockHistory.mockResolvedValue(scoredHistory);
    mockRun.mockRejectedValue(new Error("Feature store unavailable."));
    render(<PredictorRegimeSection authenticated />);
    const morning = await screen.findByRole("button", {
      name: /Run morning forecast/,
    });
    fireEvent.click(morning);
    expect(
      await screen.findByText(/Forecast run failed: Feature store unavailable\./)
    ).toBeInTheDocument();
    expect(screen.getByText(/No new forecast was generated/)).toBeInTheDocument();
    expect(screen.queryByText(/forecast generated for/)).not.toBeInTheDocument();
  });

  it("surfaces latest-fetch errors with a retry", async () => {
    mockLatest.mockRejectedValue(new Error("Can't reach the server right now."));
    mockHistory.mockResolvedValue([]);
    render(<PredictorRegimeSection authenticated />);
    expect(
      await screen.findByText(/Tomorrow forecast unavailable/)
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Retry/ })).toBeInTheDocument();
  });
});
