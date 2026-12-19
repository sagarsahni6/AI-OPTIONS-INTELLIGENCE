import { describe, expect, it } from "vitest";
import { ApiError } from "@/lib/api";
import {
  describeActionFailure,
  describeLiveExitResult,
  describeLiveOrderResult,
  isOutcomeUnknownError,
} from "@/lib/outcomes";

describe("describeLiveOrderResult (C1)", () => {
  it("reports a broker-accepted order as accepted, not filled", () => {
    const out = describeLiveOrderResult(
      { status: "SUBMITTED", broker_order_id: "B123", uncertain: false },
      "NIFTY26JAN24500CE"
    );
    expect(out.tone).toBe("success");
    expect(out.needsReconcile).toBe(false);
    expect(out.message).toContain("accepted");
    expect(out.message).toContain("B123");
    expect(out.message).toContain("not filled");
  });

  it("never renders a REJECTED 200 as placed", () => {
    const out = describeLiveOrderResult(
      { status: "REJECTED", uncertain: false, message: "RMS: margin shortfall" },
      "NIFTY26JAN24500CE"
    );
    expect(out.tone).toBe("error");
    expect(out.message).toContain("REJECTED");
    expect(out.message).toContain("margin shortfall");
    expect(out.message).not.toContain("accepted for");
  });

  it("treats UNCERTAIN_RECONCILE as unknown and demands reconciliation", () => {
    const out = describeLiveOrderResult(
      { status: "UNCERTAIN_RECONCILE", uncertain: true },
      "NIFTY26JAN24500CE"
    );
    expect(out.tone).toBe("warning");
    expect(out.needsReconcile).toBe(true);
    expect(out.message).toContain("UNCERTAIN");
    expect(out.message).toContain("Do NOT re-submit");
  });

  it("reports an aborted basket with cleanup and exposure warning", () => {
    const out = describeLiveOrderResult(
      {
        status: "PARTIAL_ABORTED",
        aborted: true,
        is_multi_leg: true,
        legs: [{ status: "COMPLETE" }, { status: "REJECTED" }],
        cleanup_actions: [{ action: "FLATTEN" }],
        uncertain: false,
      },
      "NIFTY IC"
    );
    expect(out.tone).toBe("error");
    expect(out.needsReconcile).toBe(true);
    expect(out.message).toContain("ABORTED");
    expect(out.message).toContain("cleanup/flatten");
    expect(out.message).toContain("may still be open exposure");
  });

  it("treats an unrecognised status as unknown", () => {
    const out = describeLiveOrderResult({ status: "WEIRD" }, "X");
    expect(out.tone).toBe("warning");
    expect(out.needsReconcile).toBe(true);
  });
});

describe("describeLiveExitResult (C1/H1)", () => {
  it("reports broker_accepted=false as a rejected exit with retry path", () => {
    const out = describeLiveExitResult(
      { status: "EXIT_REJECTED", broker_accepted: false, uncertain: false, message: "price out of range" },
      "BANKNIFTY26JAN51000PE"
    );
    expect(out.tone).toBe("error");
    expect(out.message).toContain("Exit REJECTED");
    expect(out.message).toContain("still open");
    expect(out.message).toContain("Retry exit");
  });

  it("reports an uncertain exit as unknown", () => {
    const out = describeLiveExitResult(
      { status: "UNCERTAIN_RECONCILE", broker_accepted: false, uncertain: true },
      "X"
    );
    expect(out.tone).toBe("warning");
    expect(out.needsReconcile).toBe(true);
  });

  it("reports an accepted exit as pending fill", () => {
    const out = describeLiveExitResult(
      { status: "EXIT_PENDING", broker_accepted: true, broker_order_id: "B9" },
      "X"
    );
    expect(out.tone).toBe("success");
    expect(out.message).toContain("closes only when the exit fills");
  });
});

describe("isOutcomeUnknownError / describeActionFailure (C1)", () => {
  it("classifies timeout, network, abort and 5xx as unknown", () => {
    expect(isOutcomeUnknownError(new ApiError("t", 0, "TIMEOUT"))).toBe(true);
    expect(isOutcomeUnknownError(new ApiError("n", 0, "NETWORK_ERROR"))).toBe(true);
    expect(isOutcomeUnknownError(new ApiError("a", 0, "ABORTED"))).toBe(true);
    expect(isOutcomeUnknownError(new ApiError("s", 500, "HTTP_ERROR"))).toBe(true);
    expect(isOutcomeUnknownError(new Error("boom"))).toBe(true);
  });

  it("classifies a 4xx server refusal as a known outcome", () => {
    expect(isOutcomeUnknownError(new ApiError("risk", 422, "RISK_REJECTED"))).toBe(false);
    expect(isOutcomeUnknownError(new ApiError("kill", 403, "KILL_SWITCH"))).toBe(false);
  });

  it("never claims no order was placed on timeout", () => {
    const out = describeActionFailure(new ApiError("slow", 0, "TIMEOUT"), {
      actionLabel: "Live order",
      symbol: "NIFTY26JAN24500CE",
      verifyHint: "check the Order Book.",
      fallback: "failed",
    });
    expect(out.tone).toBe("warning");
    expect(out.needsReconcile).toBe(true);
    expect(out.message).toContain("outcome UNKNOWN");
    expect(out.message).not.toContain("no order was submitted");
  });

  it("states the refusal plainly on a 4xx", () => {
    const out = describeActionFailure(new ApiError("Kill switch active", 403, "KILL"), {
      actionLabel: "Live order",
      symbol: "X",
      verifyHint: "check the Order Book.",
      fallback: "failed",
    });
    expect(out.tone).toBe("error");
    expect(out.message).toContain("refused by the server");
    expect(out.message).toContain("Kill switch active");
  });
});
