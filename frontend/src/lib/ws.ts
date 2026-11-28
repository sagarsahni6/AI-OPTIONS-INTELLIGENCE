import { getStoredAccessToken } from "@/lib/api";

function getWsBase(): string {
  if (process.env.NEXT_PUBLIC_WS_URL) return process.env.NEXT_PUBLIC_WS_URL;
  if (typeof window !== "undefined") {
    const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${proto}//${window.location.hostname}:8000/ws/v1/stream`;
  }
  return "ws://127.0.0.1:8000/ws/v1/stream";
}

export interface StreamEnvelope {
  channel?: string;
  event_type: string;
  seq?: number;
  ts_utc?: string;
  payload?: Record<string, unknown>;
}

export function connectTerminalStream(
  channels: string[],
  onMessage: (msg: StreamEnvelope) => void,
  onStatusChange?: (connected: boolean) => void
): () => void {
  if (typeof window === "undefined") return () => {};
  const token = getStoredAccessToken();
  if (!token) {
    onStatusChange?.(false);
    return () => {};
  }

  let closed = false;
  let ws: WebSocket | null = null;
  let heartbeatTimer: ReturnType<typeof setInterval> | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  let backoffMs = 1000;

  const connect = () => {
    if (closed) return;
    ws = new WebSocket(`${getWsBase()}?token=${encodeURIComponent(token)}`);

    ws.onopen = () => {
      backoffMs = 1000;
      onStatusChange?.(true);
      ws?.send(JSON.stringify({ action: "subscribe", channels }));
      heartbeatTimer = setInterval(() => {
        if (ws?.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ action: "ping" }));
        }
      }, 15_000);
    };

    ws.onmessage = (event) => {
      try {
        const parsed = JSON.parse(event.data) as StreamEnvelope;
        onMessage(parsed);
      } catch {
        // ignore invalid frames
      }
    };

    ws.onclose = () => {
      onStatusChange?.(false);
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      if (!closed) {
        reconnectTimer = setTimeout(connect, backoffMs);
        backoffMs = Math.min(15_000, backoffMs * 2);
      }
    };

    ws.onerror = () => {
      ws?.close();
    };
  };

  connect();

  return () => {
    closed = true;
    if (heartbeatTimer) clearInterval(heartbeatTimer);
    if (reconnectTimer) clearTimeout(reconnectTimer);
    ws?.close();
  };
}
