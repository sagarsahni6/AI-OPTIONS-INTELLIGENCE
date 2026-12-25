"use client";

/**
 * Next Candle Prediction UI (Phase 3). Probability + range forecast, never
 * "the next candle will be green". Ghost candle is opt-in (default off until
 * calibrated); the probability bar is always visible when eligible.
 * aria-live announces only when the prediction itself changes.
 */
import React, { useEffect, useRef, useState } from "react";
import { Button, StatusPill } from "@/components/common/ui";
import { formatIstDateTime, formatNumber } from "@/lib/format";
import {
  nextCandleEligible,
  probabilityPercents,
} from "@/lib/chart-advance";
import type { NextCandleResponse } from "./types";
import { Unavailable } from "./MarketPanels";

export function NextCandlePanel({
  symbol,
  timeframe,
  data,
  error,
  loading,
  ghostOptIn,
  onGhostOptIn,
  showPast,
  onShowPast,
}: {
  symbol: string;
  timeframe: string;
  data: NextCandleResponse | null;
  error: string | null;
  loading: boolean;
  ghostOptIn: boolean;
  onGhostOptIn: (v: boolean) => void;
  showPast: boolean;
  onShowPast: (v: boolean) => void;
}) {
  const eligibility = nextCandleEligible(symbol, timeframe);
  const prediction = data?.prediction ?? null;
  const track = data?.track_record ?? null;
  const pct = prediction ? probabilityPercents(prediction) : null;

  // aria-live only on prediction change (target_start), not every poll/tick.
  const [announcement, setAnnouncement] = useState("");
  const lastTargetRef = useRef<string | null>(null);
  useEffect(() => {
    if (!prediction) return;
    if (lastTargetRef.current === prediction.target_start) return;
    lastTargetRef.current = prediction.target_start;
    const p = probabilityPercents(prediction);
    setAnnouncement(
      `Next candle prediction updated: up ${p.up} percent, flat ${p.flat} percent, down ${p.down} percent.` +
        (prediction.expected_range_pts !== null
          ? ` Expected range about ${Math.round(prediction.expected_range_pts)} points.`
          : "") +
        (prediction.calibrated ? "" : " Not yet calibrated.")
    );
  }, [prediction]);

  return (
    <section aria-label="Next candle prediction" className="terminal-card p-3.5 space-y-2.5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="text-xs font-mono font-bold text-terminal-text">Next candle prediction</h2>
        <StatusPill tone="warn">PROBABILITY, NOT A SIGNAL</StatusPill>
        {prediction &&
          (prediction.calibrated ? (
            <StatusPill tone="profit">CALIBRATED</StatusPill>
          ) : (
            <StatusPill tone="warn">NOT CALIBRATED YET</StatusPill>
          ))}
        <span className="ml-auto flex flex-wrap items-center gap-1.5">
          <Button
            variant="toggle"
            pressed={ghostOptIn}
            disabled={!eligibility.eligible || !prediction}
            onClick={() => onGhostOptIn(!ghostOptIn)}
          >
            Ghost candle {ghostOptIn ? "ON" : "OFF"}
          </Button>
          <Button
            variant="toggle"
            pressed={showPast}
            disabled={!eligibility.eligible}
            onClick={() => onShowPast(!showPast)}
          >
            Past predictions {showPast ? "ON" : "OFF"}
          </Button>
        </span>
      </div>

      <p className="sr-only" role="status" aria-live="polite">
        {announcement}
      </p>

      {!eligibility.eligible ? (
        <p className="text-xs font-mono text-terminal-muted">{eligibility.reason}</p>
      ) : loading && !data ? (
        <p className="text-xs font-mono text-terminal-muted" role="status">
          Loading prediction…
        </p>
      ) : !prediction || !pct ? (
        <Unavailable
          label="Next-candle prediction"
          reason={error ?? data?.unavailable_reason ?? "No forecast returned — data may be stale; refusing to predict on old inputs."}
        />
      ) : (
        <div className="space-y-2 font-mono text-xs">
          <div
            className="flex h-7 w-full overflow-hidden rounded border border-terminal-border"
            role="img"
            aria-label={`Probability: up ${pct.up} percent, flat ${pct.flat} percent, down ${pct.down} percent`}
          >
            <div className="flex items-center justify-center bg-profit-solid text-white font-bold" style={{ width: `${pct.up}%` }}>
              {pct.up >= 12 ? `Up ${pct.up}%` : pct.up > 0 ? `${pct.up}%` : ""}
            </div>
            <div className="flex items-center justify-center bg-terminal-surface text-terminal-secondary font-bold" style={{ width: `${pct.flat}%` }}>
              {pct.flat >= 12 ? `Flat ${pct.flat}%` : pct.flat > 0 ? `${pct.flat}%` : ""}
            </div>
            <div className="flex items-center justify-center bg-loss-solid text-white font-bold" style={{ width: `${pct.down}%` }}>
              {pct.down >= 12 ? `Down ${pct.down}%` : pct.down > 0 ? `${pct.down}%` : ""}
            </div>
          </div>
          <p className="flex flex-wrap gap-x-3 gap-y-1 tabular-nums text-terminal-secondary">
            <span>
              Target candle: <span className="text-terminal-text font-semibold">{formatIstDateTime(prediction.target_start)}</span>
            </span>
            <span>
              Expected range:{" "}
              <span className="text-terminal-text font-semibold">
                {prediction.expected_range_pts !== null ? `~${formatNumber(prediction.expected_range_pts, 0)} pts` : "—"}
              </span>
            </span>
            {prediction.close_band && (
              <span>
                Close band (70%):{" "}
                <span className="text-terminal-text font-semibold">
                  {formatNumber(prediction.close_band[0], 1)}–{formatNumber(prediction.close_band[1], 1)}
                </span>
              </span>
            )}
            {prediction.model_version && <span className="text-terminal-muted">model {prediction.model_version}</span>}
          </p>
          {prediction.drivers.length > 0 && (
            <p className="text-terminal-secondary">
              <span className="text-terminal-muted">Drivers: </span>
              {prediction.drivers.join(" · ")}
            </p>
          )}
          {!ghostOptIn && (
            <p className="text-data text-terminal-muted">
              Ghost candle is off by default until the model is calibrated (≥500 scored candles) — turn it on above to
              see the translucent forecast candle. It is never drawn like a real candle.
            </p>
          )}
        </div>
      )}

      {eligibility.eligible && track && (
        <p className="border-t border-terminal-border pt-2 text-data font-mono tabular-nums text-terminal-secondary">
          Track record:{" "}
          <span className="text-terminal-text font-semibold">
            {track.scored_count !== null ? `${formatNumber(track.scored_count, 0)} scored` : "— scored"}
          </span>
          {" · Brier "}
          <span className="text-terminal-text font-semibold">{track.brier !== null ? track.brier.toFixed(3) : "—"}</span>
          {track.base_rate_brier !== null && (
            <>
              {" (base-rate "}
              {track.base_rate_brier.toFixed(3)}
              {track.brier !== null && (track.brier < track.base_rate_brier ? " — beating base rate" : " — not beating base rate yet")}
              {")"}
            </>
          )}
          {" · 70% interval coverage "}
          <span className="text-terminal-text font-semibold">
            {track.interval_coverage_70 !== null ? `${Math.round(track.interval_coverage_70 * 100)}%` : "—"}
          </span>
          {" · hit rate "}
          <span className="text-terminal-text font-semibold">
            {track.hit_rate !== null ? `${Math.round(track.hit_rate * 100)}%` : "—"}
          </span>
          {!track.calibrated && <span className="text-warn"> · calibration pending — treat probabilities as rough</span>}
        </p>
      )}
      <p className="text-data font-mono text-terminal-muted">
        Direction at 5m/15m is close to a coin flip; the useful part is the expected range for sizing and stop
        placement. This forecast never places or sizes trades.
      </p>
    </section>
  );
}
