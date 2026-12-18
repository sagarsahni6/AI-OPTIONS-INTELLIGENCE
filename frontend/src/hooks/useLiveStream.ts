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
 * Subscribe to live-stream channels via the single shared WebSocket in
 * `@/lib/ws` (H41). This hook never opens its own socket.
 *
 * - Channels are sorted + deduped, so list order never resubscribes (M41).
 * - When `onMessage` is supplied, messages are delivered to the callback
 *   only — `lastMessage` state is not updated, so consumers don't re-render
 *   on every tick. Without a callback, `lastMessage` carries the latest
 *   frame (legacy behaviour for state-driven consumers).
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
    const unsubscribe = subscribeChannels(
      channelList,
      (envelope) => {
        if (!envelope.channel) return;
        const msg: LiveStreamMessage = {
          channel: envelope.channel,
          event_type: envelope.event_type,
          seq: envelope.seq ?? 0,
          ts_utc: envelope.ts_utc ?? "",
          payload: envelope.payload ?? {},
        };
        if (onMessageRef.current) {
          onMessageRef.current(msg);
        } else {
          setLastMessage(msg);
        }
      },
      (next) => {
        setStatus(next);
        setConnected(next === "connected");
      }
    );
    return unsubscribe;
  }, [channelsKey, hasCallback]);

  return { connected, status, lastMessage, sendJson };
}
