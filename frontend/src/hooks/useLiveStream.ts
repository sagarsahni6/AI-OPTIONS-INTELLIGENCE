"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { getStoredAccessToken, refreshAccessToken } from "@/lib/api";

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
  if (process.env.NEXT_PUBLIC_WS_URL) {
    let base = process.env.NEXT_PUBLIC_WS_URL;
    if (typeof window !== "undefined") {
      try {
        const parsed = new URL(base);
        const pageHost = window.location.hostname;
        const isLoopback = (h: string) => h === "localhost" || h === "127.0.0.1";
        if (isLoopback(parsed.hostname) && isLoopback(pageHost) && parsed.hostname !== pageHost) {
          parsed.hostname = pageHost;
          base = parsed.toString();
        }
      } catch {
        // ignore malformed URL
      }
    }
    return `${base}?token=${encodeURIComponent(token)}`;
  }
  if (typeof window !== "undefined") {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${window.location.hostname}:8000/ws/v1/stream?token=${encodeURIComponent(token)}`;
  }
  return `ws://127.0.0.1:8000/ws/v1/stream?token=${encodeURIComponent(token)}`;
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

    connect();

    return () => {
      cancelled = true;
      if (pingTimer) clearInterval(pingTimer);
      if (timer) clearTimeout(timer);
      if (wsRef.current === ws) {
        wsRef.current = null;
      }
      ws?.close();
    };
  }, [channelsKey]);

  return { connected, lastMessage, sendJson };
}
