import { getStoredAccessToken, refreshAccessToken, resolveBackendOriginUrl } from "@/lib/api";

/**
 * Single shared terminal WebSocket with channel multiplexing (H41/M41).
 *
 * Every consumer subscribes through `subscribeChannels`; there is exactly
 * one underlying socket per tab no matter how many hooks/pages subscribe.
 * Channel sets are sorted + deduped and refcounted, so reordering a
 * channel list never tears the socket down. The socket reconnects with
 * backoff and rotates the access token once when a handshake is rejected
 * (expired JWT). Status is observable so the UI can surface a degraded
 * stream instead of silently going stale.
 */

export function getWsBase(): string {
  return resolveBackendOriginUrl(process.env.NEXT_PUBLIC_WS_URL, "/ws/v1/stream", "ws");
}

export interface StreamEnvelope {
  channel?: string;
  event_type: string;
  seq?: number;
  ts_utc?: string;
  payload?: Record<string, unknown>;
}

export type StreamStatus = "connected" | "connecting" | "degraded" | "offline";

type MessageListener = (msg: StreamEnvelope) => void;
type StatusListener = (status: StreamStatus) => void;

interface Subscription {
  channels: Set<string>;
  onMessage: MessageListener;
  onStatus?: StatusListener;
}

const subscriptions = new Set<Subscription>();
const statusListeners = new Set<StatusListener>();

let socket: WebSocket | null = null;
let socketOpened = false;
let status: StreamStatus = "offline";
let backoffMs = 1000;
let heartbeatTimer: ReturnType<typeof setInterval> | null = null;
let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
let connectTimer: ReturnType<typeof setTimeout> | null = null;
let tokenRefreshAttempted = false;

function normalizeChannels(channels: string[]): string[] {
  return Array.from(new Set(channels.map((c) => c.trim()).filter(Boolean))).sort();
}

function activeChannelSet(): string[] {
  const all = new Set<string>();
  for (const sub of subscriptions) {
    for (const ch of sub.channels) all.add(ch);
  }
  return Array.from(all).sort();
}

function setStatus(next: StreamStatus) {
  if (status === next) return;
  status = next;
  for (const listener of statusListeners) listener(next);
  for (const sub of subscriptions) sub.onStatus?.(next);
}

export function getStreamStatus(): StreamStatus {
  return status;
}

export function subscribeStreamStatus(listener: StatusListener): () => void {
  statusListeners.add(listener);
  listener(status);
  return () => {
    statusListeners.delete(listener);
  };
}

function sendSubscribe() {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({ action: "subscribe", channels: activeChannelSet() }));
  }
}

/** Send an arbitrary JSON frame on the shared socket. Returns false when offline. */
export function sendStreamJson(payload: unknown): boolean {
  if (socket && socket.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify(payload));
    return true;
  }
  return false;
}

function clearTimers() {
  if (heartbeatTimer) clearInterval(heartbeatTimer);
  if (reconnectTimer) clearTimeout(reconnectTimer);
  if (connectTimer) clearTimeout(connectTimer);
  heartbeatTimer = null;
  reconnectTimer = null;
  connectTimer = null;
}

function scheduleReconnect() {
  if (subscriptions.size === 0) return;
  const delay = backoffMs;
  backoffMs = Math.min(15_000, backoffMs * 2);
  reconnectTimer = setTimeout(connect, delay);
}

function connect() {
  if (subscriptions.size === 0) return;
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const token = getStoredAccessToken();
  if (!token) {
    setStatus("offline");
    return;
  }

  setStatus(socketOpened ? "degraded" : "connecting");
  let ws: WebSocket;
  try {
    ws = new WebSocket(`${getWsBase()}?token=${encodeURIComponent(token)}`);
  } catch {
    setStatus("degraded");
    scheduleReconnect();
    return;
  }
  socket = ws;
  let opened = false;

  ws.onopen = () => {
    opened = true;
    socketOpened = true;
    tokenRefreshAttempted = false;
    backoffMs = 1000;
    setStatus("connected");
    sendSubscribe();
    heartbeatTimer = setInterval(() => {
      if (ws.readyState === WebSocket.OPEN) {
        ws.send(JSON.stringify({ action: "ping" }));
      }
    }, 20_000);
  };

  ws.onmessage = (event) => {
    let parsed: StreamEnvelope;
    try {
      parsed = JSON.parse(String(event.data)) as StreamEnvelope;
    } catch {
      return; // ignore malformed / non-JSON frames
    }
    if (!parsed || typeof parsed !== "object") return;
    const channel = parsed.channel;
    for (const sub of subscriptions) {
      // Channel-less frames (e.g. pongs) go to everyone; channelled frames
      // only to subscribers of that channel.
      if (!channel || sub.channels.has(channel)) {
        sub.onMessage(parsed);
      }
    }
  };

  ws.onclose = () => {
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }
    if (socket === ws) socket = null;
    if (subscriptions.size === 0) {
      setStatus("offline");
      return;
    }
    setStatus("degraded");
    void (async () => {
      // Handshake rejected before open (e.g. expired JWT → 403): rotate the
      // token once via the shared refresh mutex, then retry.
      if (!opened && !tokenRefreshAttempted) {
        tokenRefreshAttempted = true;
        const refreshed = await refreshAccessToken();
        if (!refreshed) {
          setStatus(getStoredAccessToken() ? "degraded" : "offline");
          scheduleReconnect();
          return;
        }
      }
      scheduleReconnect();
    })();
  };

  ws.onerror = () => {
    ws.close();
  };
}

function ensureConnected() {
  if (subscriptions.size === 0) return;
  if (socket && (socket.readyState === WebSocket.OPEN || socket.readyState === WebSocket.CONNECTING)) {
    sendSubscribe();
    return;
  }
  if (connectTimer) return;
  // Small delay coalesces near-simultaneous subscribers into one socket.
  connectTimer = setTimeout(() => {
    connectTimer = null;
    connect();
  }, 60);
}

function teardownIfIdle() {
  if (subscriptions.size > 0) return;
  clearTimers();
  backoffMs = 1000;
  socketOpened = false;
  tokenRefreshAttempted = false;
  if (socket) {
    const ws = socket;
    socket = null;
    ws.onopen = null;
    ws.onmessage = null;
    ws.onerror = null;
    ws.onclose = null;
    try {
      ws.close();
    } catch {
      // already closing
    }
  }
  setStatus("offline");
}

/**
 * Subscribe to stream channels on the shared socket. Returns an
 * unsubscribe function. Channels are sorted/deduped; subscribing the same
 * set in a different order is a no-op for the socket.
 */
export function subscribeChannels(
  channels: string[],
  onMessage: MessageListener,
  onStatus?: StatusListener
): () => void {
  if (typeof window === "undefined") return () => {};
  const sub: Subscription = {
    channels: new Set(normalizeChannels(channels)),
    onMessage,
    onStatus,
  };
  subscriptions.add(sub);
  onStatus?.(status);
  ensureConnected();
  return () => {
    subscriptions.delete(sub);
    if (subscriptions.size === 0) {
      teardownIfIdle();
    } else {
      sendSubscribe();
    }
  };
}

/**
 * Backward-compatible wrapper kept for existing callers. Prefer
 * `subscribeChannels` (or the `useLiveStream` hook) in new code.
 */
export function connectTerminalStream(
  channels: string[],
  onMessage: (msg: StreamEnvelope) => void,
  onStatusChange?: (connected: boolean) => void
): () => void {
  return subscribeChannels(channels, onMessage, (s) => onStatusChange?.(s === "connected"));
}
