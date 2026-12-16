"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { getStoredAccessToken, refreshAccessToken } from "@/lib/api";
import { getWsBase } from "@/lib/ws";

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

function getWsUrl(token: string): string {
  return `${getWsBase()}?token=${encodeURIComponent(token)}`;
}

export function useLiveStream(channels: string[], options?: UseLiveStreamOptions) {
  const [connected, setConnected] = useState(false);
  const [lastMessage, setLastMessage] = useState<LiveStreamMessage | null>(null);
  const channelsKey = channels.join(",");
  const retryRef = useRef<number>(1000);
  const wsRef = useRef<WebSocket | null>(null);
  const onMessageRef = useRef(options?.onMessage);
  onMessageRef.current = options?.onMessage;

  const sendJson = useCallback((payload: unknown): boolean => {
    const sock = wsRef.current;
    if (sock && sock.readyState === WebSocket.OPEN) {
      sock.send(JSON.stringify(payload));
      return true;
    }
    return false;
  }, []);

  useEffect(() => {
    if (!channelsKey) return;

    let cancelled = false;
    let ws: WebSocket | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;

    const connect = () => {
      if (cancelled) return;
      const currentToken = getStoredAccessToken();
      if (!currentToken) {
        setConnected(false);
        return;
      }

      let opened = false;
      try {
        ws = new WebSocket(getWsUrl(currentToken));
        wsRef.current = ws;
      } catch {
        return;
      }

      ws.onopen = () => {
        opened = true;
        retryRef.current = 1000;
        setConnected(true);
        ws?.send(
          JSON.stringify({
            action: "subscribe",
            channels: channelsKey.split(",").filter(Boolean),
          })
        );
        pingTimer = setInterval(() => {
          if (ws?.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ action: "ping" }));
          }
        }, 20000);
      };

      ws.onmessage = (evt) => {
        try {
          const parsed = JSON.parse(String(evt.data)) as LiveStreamMessage;
          if (parsed.channel) {
            onMessageRef.current?.(parsed);
            setLastMessage(parsed);
          }
        } catch {
          // ignore malformed heartbeat/non-JSON frame
        }
      };

      ws.onclose = () => {
        if (pingTimer) {
          clearInterval(pingTimer);
          pingTimer = null;
        }
        if (wsRef.current === ws) {
          wsRef.current = null;
        }
        setConnected(false);
        if (cancelled) return;
        const scheduleNext = async () => {
          try {
            if (!opened) {
              // Handshake rejected (e.g. expired access JWT -> 403): rotate once via shared mutex before retrying
              const refreshed = await refreshAccessToken();
              if (!refreshed || cancelled) return;
            }
            if (cancelled || !getStoredAccessToken()) return;
            const delay = retryRef.current;
            retryRef.current = Math.min(15000, delay * 2);
            timer = setTimeout(connect, delay);
          } catch {
            if (cancelled) return;
            const delay = retryRef.current;
            retryRef.current = Math.min(15000, delay * 2);
            timer = setTimeout(connect, delay);
          }
        };
        void scheduleNext();
      };

      ws.onerror = () => {
        ws?.close();
      };
    };

    timer = setTimeout(connect, 60);

    return () => {
      cancelled = true;
      if (pingTimer) clearInterval(pingTimer);
      if (timer) clearTimeout(timer);
      if (wsRef.current === ws) {
        wsRef.current = null;
      }
      if (ws && ws.readyState === WebSocket.OPEN) {
        ws.close();
      } else if (ws && ws.readyState === WebSocket.CONNECTING) {
        // Detach handlers and close only once opened to avoid noisy browser console warnings
        ws.onopen = () => ws?.close();
        ws.onmessage = null;
        ws.onerror = null;
        ws.onclose = null;
      }
    };
  }, [channelsKey]);

  return { connected, lastMessage, sendJson };
}
