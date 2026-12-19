import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Button, PayoffRiskStrip, StaleChip } from "@/components/common/ui";

describe("Button", () => {
  it("busy state disables the button, sets aria-busy and shows the busy label", () => {
    const onClick = vi.fn();
    render(
      <Button busy busyLabel="Placing…" onClick={onClick}>
        Place order
      </Button>
    );
    const btn = screen.getByRole("button", { name: /Placing…/ });
    expect(btn).toBeDisabled();
    expect(btn).toHaveAttribute("aria-busy", "true");
    fireEvent.click(btn);
    expect(onClick).not.toHaveBeenCalled();
  });

  it("danger/live variants use the taller 44px touch target", () => {
    render(<Button variant="live">Execute Live</Button>);
    expect(screen.getByRole("button", { name: "Execute Live" }).className).toContain(
      "min-h-[44px]"
    );
  });
});

describe("StaleChip thresholds (do-not-touch semantics)", () => {
  const NOW = 1_700_000_000_000;
  afterEach(() => {
    vi.useRealTimers();
  });

  function renderChip(ageMs: number | null) {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    return render(<StaleChip updatedAt={ageMs === null ? null : NOW - ageMs} />);
  }

  it("renders 'No data yet' instead of a fake fresh state", () => {
    renderChip(null);
    expect(screen.getByText("No data yet")).toBeInTheDocument();
  });

  it("is neutral within 5s", () => {
    const { container } = renderChip(3_000);
    expect(container.firstElementChild?.className).toContain("bg-terminal-surface");
    expect(screen.queryByText("STALE")).not.toBeInTheDocument();
  });

  it("warns past 5s", () => {
    const { container } = renderChip(9_000);
    expect(container.firstElementChild?.className).toContain("bg-warn-bg");
    expect(screen.queryByText("STALE")).not.toBeInTheDocument();
  });

  it("is STALE past 15s with the do-not-trade title", () => {
    const { container } = renderChip(20_000);
    expect(screen.getByText("STALE")).toBeInTheDocument();
    expect(container.firstElementChild).toHaveAttribute(
      "title",
      "Data is stale — do not trade on it until it refreshes"
    );
  });

  it("honours custom thresholds (orders WS fallback uses 45s/35s)", () => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    render(<StaleChip updatedAt={NOW - 20_000} staleAfterMs={45000} warnAfterMs={35000} />);
    expect(screen.queryByText("STALE")).not.toBeInTheDocument();
  });
});

describe("PayoffRiskStrip honest Unavailable rendering", () => {
  it("renders Unavailable for missing risk figures, never a fabricated zero", () => {
    render(<PayoffRiskStrip />);
    expect(screen.getAllByText("Unavailable").length).toBeGreaterThanOrEqual(4);
    expect(screen.queryByText("₹0")).not.toBeInTheDocument();
  });

  it("shows signed max loss/gain when known", () => {
    render(<PayoffRiskStrip maxLossInr={2632.5} maxGainInr={6500} breakevens={[25120.5]} />);
    expect(screen.getByText("-₹2,633")).toBeInTheDocument();
    expect(screen.getByText("+₹6,500")).toBeInTheDocument();
    expect(screen.getByText("₹25,121")).toBeInTheDocument();
  });
});
