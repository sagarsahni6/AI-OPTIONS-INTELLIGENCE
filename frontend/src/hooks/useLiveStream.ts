"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { sendStreamJson, subscribeChannels, type StreamStatus } from "@/lib/ws";

export interface LiveStreamMessage {
  channel: string;
  event_type: string;
  seq: number;
  ts_utc: string;
  payload: Record<string, unknown>;
}

export interface UseLiveStreamOptions {
  onMessage?: (msg: LiveStreamMessage) => void;
}

export type { StreamStatus };

/**
 * Coalescing key for tick batching: messages that describe the same
 * entity collapse to the latest one within a frame. The discriminator
 * keeps distinct entities (e.g. NIFTY vs BANKNIFTY index quotes) from
 * swallowing each other.
 */
function coalesceKey(msg: LiveStreamMessage): string {
  const p = msg.payload;
  const disc =
    (typeof p.underlying_name === "string" && p.underlying_name) ||
    (typeof p.symbol === "string" && p.symbol) ||
    (typeof p.trading_symbol === "string" && p.trading_symbol) ||
    (typeof p.id === "string" && p.id) ||
    (typeof p.order_id === "string" && p.order_id) ||
    "";
  return `${msg.channel}|${msg.event_type}|${disc}`;
}

/**
 * Subscribe to live-stream channels via the single shared WebSocket in
 * `@/lib/ws` (H41). This hook never opens its own socket.
 *
 * - Channels are sorted + deduped, so list order never resubscribes (M41).
 * - When `onMessage` is supplied, messages are delivered to the callback
 *   only — `lastMessage` state is not updated, so consumers don't re-render
 *   on every tick. Without a callback, `lastMessage` carries the latest
 *   frame (legacy behaviour for state-driven consumers).
 * - Tick batching (D2): frames arriving within one animation frame are
 *   coalesced (latest value per channel/event/entity wins) and delivered
 *   together, so a burst of ticks causes one React render pass instead of
 *   one per frame. Latest-value semantics are preserved — the value a
 *   consumer ends up showing is identical; only intermediate frames
 *   inside a single 16 ms window are skipped. Freshness timestamps
 *   consumers stamp at handling time shift by at most one frame, well
 *   inside StaleChip's 5 s/15 s thresholds.
 * - `status` surfaces degraded/offline states so pages can show a
 *   "stream degraded — showing last data" notice instead of silent staleness.
 */
export function useLiveStream(channels: string[], options?: UseLiveStreamOptions) {
  const [connected, setConnected] = useState(false);
  const [status, setStatus] = useState<StreamStatus>("offline");
  const [lastMessage, setLastMessage] = useState<LiveStreamMessage | null>(null);
  const channelsKey = Array.from(new Set(channels.map((c) => c.trim()).filter(Boolean)))
    .sort()
    .join(",");
  const onMessageRef = useRef(options?.onMessage);
  onMessageRef.current = options?.onMessage;
  const hasCallback = Boolean(options?.onMessage);

  const sendJson = useCallback((payload: unknown): boolean => sendStreamJson(payload), []);

  useEffect(() => {
    if (!channelsKey) {
      setConnected(false);
      setStatus("offline");
      return;
    }
    const channelList = channelsKey.split(",").filter(Boolean);

    // --- rAF tick batching -------------------------------------------------
    let rafId: number | null = null;
    let pending: LiveStreamMessage[] = [];
    let disposed = false;

    const flush = () => {
      rafId = null;
      if (disposed || pending.length === 0) {
        pending = [];
        return;
      }
      const batch = pending;
      pending = [];
      const cb = onMessageRef.current;
      if (cb) {
        // Latest value per coalesce key, first-seen order preserved.
        const byKey = new Map<string, LiveStreamMessage>();
        for (const msg of batch) byKey.set(coalesceKey(msg), msg);
        for (const msg of byKey.values()) cb(msg);
      } else {
        // State-driven consumers keep latest-value semantics.
        setLastMessage(batch[batch.length - 1]);
      }
    };

    const scheduleFlush = () => {
      if (rafId !== null) return;
      if (typeof requestAnimationFrame === "function") {
        rafId = requestAnimationFrame(flush);
      } else {
        flush();
      }
    };

    const unsubscribe = subscribeChannels(
      channelList,
      (envelope) => {
        if (!envelope.channel) return;
        pending.push({
          channel: envelope.channel,
          event_type: envelope.event_type,
          seq: envelope.seq ?? 0,
          ts_utc: envelope.ts_utc ?? "",
          payload: envelope.payload ?? {},
        });
        scheduleFlush();
      },
      (next) => {
        setStatus(next);
        setConnected(next === "connected");
      }
    );
    return () => {
      disposed = true;
      pending = [];
      if (rafId !== null && typeof cancelAnimationFrame === "function") {
        cancelAnimationFrame(rafId);
      }
      unsubscribe();
    };
  }, [channelsKey, hasCallback]);

  return { connected, status, lastMessage, sendJson };
}
