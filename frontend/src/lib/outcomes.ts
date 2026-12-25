import { ApiError } from "@/lib/api";

/**
 * Honest live-action outcome mapping (audit C1).
 *
 * The backend returns HTTP 200 for live order/exit submissions whose
 * outcome may be REJECTED or UNCERTAIN_RECONCILE, and a client-side
 * timeout/network/5xx failure proves nothing about whether the broker
 * received the order. These helpers branch on the backend's own status
 * fields and never let the UI claim "no order placed" unless the
 * backend explicitly refused the request before submission (a 4xx).
 * The orders-cancel flow is the pattern this generalises.
 */

export type OutcomeTone = "success" | "warning" | "error";

export interface ActionOutcome {
  tone: OutcomeTone;
  message: string;
  /** True when the operator must reconcile in the Order Book before retrying. */
  needsReconcile: boolean;
}

export interface LiveOrderResult {
  status?: string | null;
  broker_order_id?: string | null;
  uncertain?: boolean | null;
  message?: string | null;
  is_multi_leg?: boolean | null;
  aborted?: boolean | null;
  legs?: Array<{ status?: string | null }> | null;
  cleanup_actions?: unknown[] | null;
}

export interface LiveExitResult {
  status?: string | null;
  broker_order_id?: string | null;
  broker_accepted?: boolean | null;
  uncertain?: boolean | null;
  message?: string | null;
}

const ACCEPTED_ORDER_STATUSES = new Set([
  "SUBMITTED",
  "OPEN",
  "PENDING",
  "PENDING_SUBMIT",
  "COMPLETE",
  "FILLED",
  "EXECUTED",
  "PARTIALLY_FILLED",
  "PARTIAL",
  "TRIGGER_PENDING",
]);

function cleanMessage(message: string | null | undefined): string {
  const m = (message ?? "").trim();
  return m ? ` Broker/server said: ${m}` : "";
}

/** Map a 200 response from POST /trading/orders to honest operator copy. */
export function describeLiveOrderResult(res: LiveOrderResult, symbol: string): ActionOutcome {
  const status = (res.status ?? "").toUpperCase();
  const brokerRef = res.broker_order_id ? ` · broker order ${res.broker_order_id}` : "";

  if (res.aborted || status === "PARTIAL_ABORTED") {
    const legCount = res.legs?.length ?? 0;
    const cleanupCount = res.cleanup_actions?.length ?? 0;
    return {
      tone: "error",
      needsReconcile: true,
      message:
        `Live basket ABORTED for ${symbol} — a leg failed or did not confirm a full fill, so remaining legs were blocked` +
        `${cleanupCount > 0 ? ` and ${cleanupCount} cleanup/flatten action(s) were triggered` : ""}` +
        `${legCount > 0 ? ` (${legCount} leg result(s) recorded)` : ""}.` +
        ` Filled legs may still be open exposure: check Positions and the Order Book and reconcile before assuming you are flat.` +
        cleanMessage(res.message),
    };
  }

  if (res.uncertain || status === "UNCERTAIN_RECONCILE" || status === "UNCERTAIN") {
    return {
      tone: "warning",
      needsReconcile: true,
      message:
        `Live order outcome UNCERTAIN for ${symbol} (status ${status || "UNCERTAIN_RECONCILE"}${brokerRef}). ` +
        `The broker may have received this order. Do NOT re-submit — reconcile in the Order Book until the true state is known.` +
        cleanMessage(res.message),
    };
  }

  if (status === "REJECTED") {
    return {
      tone: "error",
      needsReconcile: false,
      message:
        `Live order REJECTED for ${symbol} — the broker did not accept it, so no live order is working from this submission.` +
        cleanMessage(res.message),
    };
  }

  if (ACCEPTED_ORDER_STATUSES.has(status) || res.broker_order_id) {
    const legsNote =
      res.is_multi_leg && res.legs && res.legs.length > 0
        ? ` · ${res.legs.length} leg(s) submitted`
        : "";
    return {
      tone: "success",
      needsReconcile: false,
      message:
        `Live order accepted for ${symbol} · status ${status || "SUBMITTED"}${brokerRef}${legsNote}. ` +
        `Accepted is not filled — verify the fill in the Order Book.`,
    };
  }

  return {
    tone: "warning",
    needsReconcile: true,
    message:
      `Live order returned an unrecognised status (${status || "missing"}) for ${symbol}${brokerRef}. ` +
      `Treat the outcome as unknown and reconcile in the Order Book before retrying.` +
      cleanMessage(res.message),
  };
}

/** Map a 200 response from POST /trading/positions/{id}/exit to honest copy. */
export function describeLiveExitResult(res: LiveExitResult, symbol: string): ActionOutcome {
  const status = (res.status ?? "").toUpperCase();
  const brokerRef = res.broker_order_id ? ` · broker order ${res.broker_order_id}` : "";

  if (res.uncertain || status === "UNCERTAIN_RECONCILE" || status === "UNCERTAIN") {
    return {
      tone: "warning",
      needsReconcile: true,
      message:
        `Exit outcome UNCERTAIN for ${symbol} (status ${status || "UNCERTAIN_RECONCILE"}${brokerRef}). ` +
        `An exit order may be working. Reconcile in the Order Book before retrying the exit.` +
        cleanMessage(res.message),
    };
  }

  if (res.broker_accepted === false || status === "EXIT_REJECTED" || status === "REJECTED") {
    return {
      tone: "error",
      needsReconcile: false,
      message:
        `Exit REJECTED for ${symbol} — the broker did not accept the exit order, so the position is still open. ` +
        `Use “Retry exit” on the position row.` +
        cleanMessage(res.message),
    };
  }

  if (res.broker_accepted === true || status === "EXIT_PENDING" || status === "SUBMITTED") {
    return {
      tone: "success",
      needsReconcile: false,
      message:
        `Exit order accepted for ${symbol} · status ${status || "EXIT_PENDING"}${brokerRef}. ` +
        `The position closes only when the exit fills — verify in the Order Book.`,
    };
  }

  return {
    tone: "warning",
    needsReconcile: true,
    message:
      `Exit returned an unrecognised status (${status || "missing"}) for ${symbol}${brokerRef}. ` +
      `Treat the outcome as unknown: the position may still be open. Reconcile before retrying.` +
      cleanMessage(res.message),
  };
}

/**
 * True when a failed request proves nothing about the server-side
 * outcome: timeout, network failure, abort, any 5xx, or a non-API
 * error. A 4xx ApiError is the backend explicitly refusing the
 * request (validation, risk, authorization, kill switch) before submission.
 */
export function isOutcomeUnknownError(err: unknown): boolean {
  if (err instanceof ApiError) {
    if (err.code === "TIMEOUT" || err.code === "NETWORK_ERROR" || err.code === "ABORTED") {
      return true;
    }
    if (err.status === 0 || err.status >= 500) return true;
    return false;
  }
  return true;
}

export function errorText(err: unknown, fallback: string): string {
  return err instanceof Error && err.message ? err.message : fallback;
}

/**
 * Copy for a failed live action. `actionLabel` names what was attempted
 * (e.g. "Live order", "Exit order"); `verifyHint` tells the operator
 * where to reconcile.
 */
export function describeActionFailure(
  err: unknown,
  opts: { actionLabel: string; symbol?: string; verifyHint: string; fallback: string }
): ActionOutcome {
  const where = opts.symbol ? ` for ${opts.symbol}` : "";
  const detail = errorText(err, opts.fallback);
  if (isOutcomeUnknownError(err)) {
    return {
      tone: "warning",
      needsReconcile: true,
      message:
        `${opts.actionLabel} outcome UNKNOWN${where} — the request did not complete (${detail}), ` +
        `so it may or may not have reached the broker. Do not retry yet: ${opts.verifyHint}`,
    };
  }
  return {
    tone: "error",
    needsReconcile: false,
    message:
      `${opts.actionLabel} was refused by the server${where} — no order was submitted by this attempt: ${detail}`,
  };
}
