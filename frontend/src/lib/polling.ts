"use client";

import { useEffect, useRef, useState } from "react";

/**
 * Shared polling + clock primitives (UI/UX audit H22/H39/H40).
 *
 * - `usePolling` runs a callback on an interval, pausing while the tab is
 *   hidden and never overlapping runs: if a run is still in flight when the
 *   next tick fires, that tick is skipped.
 * - `useNow` is an isolated 1s (configurable) clock. Use it inside small
 *   leaf components (clock, countdown, staleness chips) so a per-second
 *   re-render never cascades through a whole page or the app shell.
 */

export interface UsePollingOptions {
  /** When false, polling is paused entirely. Defaults to true. */
  enabled?: boolean;
  /** Run once immediately on mount / when enabled flips on. Defaults to true. */
  runImmediately?: boolean;
}

export function usePolling(
  callback: () => void | Promise<void>,
  intervalMs: number,
  options?: UsePollingOptions
): void {
  const enabled = options?.enabled ?? true;
  const runImmediately = options?.runImmediately ?? true;
  const callbackRef = useRef(callback);
  callbackRef.current = callback;

  useEffect(() => {
    if (!enabled || intervalMs <= 0) return;
    let cancelled = false;
    let inFlight = false;

    const run = async () => {
      if (cancelled || inFlight) return;
      if (typeof document !== "undefined" && document.hidden) return;
      inFlight = true;
      try {
        await callbackRef.current();
      } catch {
        // Callers own error state; polling itself must never crash the tree.
        // (Callbacks should surface failures in their own UI, not throw.)
      } finally {
        inFlight = false;
      }
    };

    if (runImmediately) {
      void run();
    }
    const timer = window.setInterval(() => {
      void run();
    }, intervalMs);

    const onVisibilityChange = () => {
      // Catch up immediately when the operator returns to the tab instead of
      // waiting out the rest of the interval with stale data on screen.
      if (!document.hidden) void run();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);

    return () => {
      cancelled = true;
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [enabled, intervalMs, runImmediately]);
}

/**
 * Isolated clock hook: returns `Date.now()` refreshed every `intervalMs`
 * (default 1000). Pauses while the tab is hidden. Keep consumers tiny and
 * memoized (clock labels, countdowns, staleness ages).
 */
export function useNow(intervalMs = 1000): number | null {
  // Start null so server-prerendered HTML and the first client render
  // agree; the effect ticks immediately after mount (H2 — a Date.now()
  // initial state baked the build-time clock into static HTML and
  // failed hydration with React #418 on every AppShell page).
  const [now, setNow] = useState<number | null>(null);

  useEffect(() => {
    if (intervalMs <= 0) return;
    const tick = () => {
      if (typeof document !== "undefined" && document.hidden) return;
      setNow(Date.now());
    };
    tick();
    const timer = window.setInterval(tick, intervalMs);
    const onVisibilityChange = () => {
      if (!document.hidden) setNow(Date.now());
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisibilityChange);
    };
  }, [intervalMs]);

  return now;
}
