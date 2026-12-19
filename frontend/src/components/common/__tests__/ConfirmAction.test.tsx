import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ConfirmAction } from "@/components/common/ConfirmAction";

function renderDialog(overrides: Partial<React.ComponentProps<typeof ConfirmAction>> = {}) {
  const onConfirm = vi.fn();
  const onCancel = vi.fn();
  const utils = render(
    <ConfirmAction
      open
      title="Execute LIVE order?"
      body={<p>BUY 65 × NIFTY26DEC25000CE · max loss ₹2,632.50</p>}
      confirmLabel="Place LIVE order"
      cancelLabel="Cancel — place no order"
      tone="live"
      onConfirm={onConfirm}
      onCancel={onCancel}
      {...overrides}
    />
  );
  return { onConfirm, onCancel, ...utils };
}

describe("ConfirmAction (safety-critical dialog)", () => {
  it("focuses the safe (cancel) button first", async () => {
    renderDialog();
    const cancel = screen.getByRole("button", { name: "Cancel — place no order" });
    // Focus is applied on a 0ms timeout after open.
    await vi.waitFor(() => expect(document.activeElement).toBe(cancel));
    expect(screen.getByRole("dialog")).toHaveAttribute("aria-modal", "true");
  });

  it("restates the facts in the dialog body", () => {
    renderDialog();
    expect(screen.getByText(/max loss ₹2,632\.50/)).toBeInTheDocument();
  });

  it("busy state disables both actions and ignores Escape and backdrop cancel", () => {
    const { onCancel, onConfirm } = renderDialog({ busy: true });
    expect(screen.getByRole("button", { name: "Cancel — place no order" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Working…" })).toBeDisabled();
    fireEvent.keyDown(window, { key: "Escape" });
    fireEvent.click(screen.getByRole("button", { name: "Cancel and close dialog" }));
    expect(onCancel).not.toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("Escape cancels when not busy", () => {
    const { onCancel } = renderDialog();
    fireEvent.keyDown(window, { key: "Escape" });
    expect(onCancel).toHaveBeenCalledTimes(1);
  });

  it("checkbox acknowledgement gates the confirm button", () => {
    const { onConfirm } = renderDialog({
      requireCheckboxLabel: "I understand this places a real-money LIVE order immediately.",
    });
    const confirm = screen.getByRole("button", { name: "Place LIVE order" });
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(onConfirm).not.toHaveBeenCalled();

    fireEvent.click(
      screen.getByRole("checkbox", {
        name: /I understand this places a real-money LIVE order/,
      })
    );
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("typed-text gate blocks confirm until the exact text is entered (case-insensitive)", () => {
    const { onConfirm } = renderDialog({ requireText: "SQUARE OFF" });
    const confirm = screen.getByRole("button", { name: "Place LIVE order" });
    const input = screen.getByLabelText(/Type SQUARE OFF to confirm/);
    expect(confirm).toBeDisabled();

    fireEvent.change(input, { target: { value: "square" } });
    expect(confirm).toBeDisabled();

    fireEvent.change(input, { target: { value: "square off" } });
    expect(confirm).toBeEnabled();
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("traps Tab inside the dialog", async () => {
    renderDialog();
    const cancel = screen.getByRole("button", { name: "Cancel — place no order" });
    const confirm = screen.getByRole("button", { name: "Place LIVE order" });
    await vi.waitFor(() => expect(document.activeElement).toBe(cancel));
    confirm.focus();
    fireEvent.keyDown(window, { key: "Tab" });
    // Tab from the last focusable wraps to the first inside the panel.
    expect(document.activeElement).toBe(cancel);
    fireEvent.keyDown(window, { key: "Tab", shiftKey: true });
    // Shift+Tab from the first focusable wraps to the last.
    expect(document.activeElement).toBe(confirm);
    // Focus outside the panel is pulled back in, never left behind.
    (document.body as HTMLElement).focus();
    fireEvent.keyDown(window, { key: "Tab" });
    expect(document.activeElement).toBe(cancel);
  });

  it("renders nothing when closed", () => {
    renderDialog({ open: false });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("one-shot latch: a double-click fires onConfirm only once (S6)", () => {
    const { onConfirm } = renderDialog();
    const confirm = screen.getByRole("button", { name: "Place LIVE order" });
    fireEvent.click(confirm);
    fireEvent.click(confirm);
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });

  it("panel is height-bounded with a scrollable body (M11)", () => {
    renderDialog();
    const dialog = screen.getByRole("dialog");
    expect(dialog.className).toContain("max-h-[calc(100dvh-1.5rem)]");
    expect(dialog.querySelector(".overflow-y-auto")).not.toBeNull();
  });
});
