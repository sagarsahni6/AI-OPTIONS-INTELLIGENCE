export function alignLoopbackHost(rawUrl: string): string {
  if (typeof window === "undefined") return rawUrl;
  try {
    const parsed = new URL(rawUrl);
    const pageHost = window.location.hostname;
    const isLoopback = (h: string) => h === "localhost" || h === "127.0.0.1";
    if (isLoopback(parsed.hostname) && isLoopback(pageHost) && parsed.hostname !== pageHost) {
      parsed.hostname = pageHost;
      return parsed.toString().replace(/\/$/, "");
    }
  } catch {
    // ignore malformed URL overrides
  }
  return rawUrl;
}

export function resolveBackendOriginUrl(
  envOverride: string | undefined,
  path: string,
  protocolMode: "http" | "ws"
): string {
  const trimmed = envOverride?.trim();
  if (trimmed) {
    return alignLoopbackHost(trimmed).replace(/\/$/, "");
  }
  if (typeof window !== "undefined") {
    const isHttps = window.location.protocol === "https:";
    const proto = protocolMode === "ws" ? (isHttps ? "wss:" : "ws:") : window.location.protocol;
    // Direct local Next.js dev/container port (:3000) maps to local backend (:8000);
    // HTTPS or reverse-proxied origins share window.location.host.
    if (!isHttps && window.location.port === "3000") {
      return `${proto}//${window.location.hostname}:8000${path}`;
    }
    return `${proto}//${window.location.host}${path}`;
  }
  const defaultProto = protocolMode === "ws" ? "ws:" : "http:";
  return `${defaultProto}//127.0.0.1:8000${path}`;
}

export function getApiBase(): string {
  return resolveBackendOriginUrl(process.env.NEXT_PUBLIC_API_URL, "/api/v1", "http");
}

const ACCESS_KEY = "aioi_access_token";
const REFRESH_KEY = "aioi_refresh_token";
const AUTH_CHANGE_EVENT = "aioi:auth-changed";

let cachedUserProfile: unknown = null;

function emitAuthChanged(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event(AUTH_CHANGE_EVENT));
}

export function getCachedUserProfile<T>(): T | null {
  return (cachedUserProfile as T | null) ?? null;
}

export function setCachedUserProfile<T>(user: T | null): void {
  cachedUserProfile = user;
}

export function subscribeAuthChanges(listener: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener(AUTH_CHANGE_EVENT, listener);
  window.addEventListener("storage", listener);
  return () => {
    window.removeEventListener(AUTH_CHANGE_EVENT, listener);
    window.removeEventListener("storage", listener);
  };
}

export function getStoredAccessToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(ACCESS_KEY);
}

export function setStoredTokens(accessToken: string, refreshToken: string, notify = true): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(ACCESS_KEY, accessToken);
  window.localStorage.setItem(REFRESH_KEY, refreshToken);
  if (notify) {
    emitAuthChanged();
  }
}

export function clearStoredTokens(): void {
  if (typeof window === "undefined") return;
  window.localStorage.removeItem(ACCESS_KEY);
  window.localStorage.removeItem(REFRESH_KEY);
  cachedUserProfile = null;
  emitAuthChanged();
}

/**
 * API failure with user-language copy (M31). `message` is safe to show to
 * the operator; `details` carries the technical context (URL, status,
 * server code) for a "Details" disclosure — never the headline.
 */
export class ApiError extends Error {
  status: number;
  code: string;
  /** Technical detail for disclosure UI; may be empty. */
  details: string;

  constructor(message: string, status: number, code = "API_ERROR", details = "") {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

/** Split any thrown value into display message + optional technical detail. */
export function describeApiError(err: unknown, fallback = "Something went wrong. Please try again."): {
  message: string;
  details?: string;
} {
  if (err instanceof ApiError) {
    return { message: err.message, details: err.details || undefined };
  }
  if (err instanceof Error && err.message) {
    return { message: fallback, details: err.message };
  }
  return { message: fallback };
}

const SESSION_EXPIRED_EVENT = "aioi:session-expired";

/** Subscribe to "the session could not be refreshed and was cleared". */
export function subscribeSessionExpired(listener: () => void): () => void {
  if (typeof window === "undefined") return () => {};
  window.addEventListener(SESSION_EXPIRED_EVENT, listener);
  return () => window.removeEventListener(SESSION_EXPIRED_EVENT, listener);
}

function emitSessionExpired(): void {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event(SESSION_EXPIRED_EVENT));
}

/**
 * Access-token expiry (epoch ms) decoded from the JWT `exp` claim, or null
 * when there is no token / it cannot be decoded. Client-side decode only —
 * used to warn before the session lapses (M32), never for authorization.
 */
export function getAccessTokenExpiryMs(): number | null {
  const token = getStoredAccessToken();
  if (!token) return null;
  try {
    const payloadPart = token.split(".")[1];
    if (!payloadPart) return null;
    const normalized = payloadPart.replace(/-/g, "+").replace(/_/g, "/");
    const padded = normalized.padEnd(Math.ceil(normalized.length / 4) * 4, "=");
    const payload = JSON.parse(window.atob(padded)) as { exp?: unknown };
    return typeof payload.exp === "number" ? payload.exp * 1000 : null;
  } catch {
    return null;
  }
}

let refreshInFlight: Promise<string | null> | null = null;

export async function refreshAccessToken(): Promise<string | null> {
  if (typeof window === "undefined") return null;
  if (refreshInFlight) return refreshInFlight;

  const runRefresh = async (): Promise<string | null> => {
    const refreshToken = window.localStorage.getItem(REFRESH_KEY);
    if (!refreshToken) return null;

    const doFetch = async (): Promise<string | null> => {
      // Re-check inside cross-tab lock in case another tab already rotated tokens
      const latestRefresh = window.localStorage.getItem(REFRESH_KEY);
      if (!latestRefresh) return null;
      if (latestRefresh !== refreshToken) {
        return window.localStorage.getItem(ACCESS_KEY);
      }

      let res: Response;
      try {
        res = await fetch(`${getApiBase()}/auth/refresh`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ refresh_token: latestRefresh }),
          cache: "no-store",
          // A hung refresh must not block 401 retries forever (S1).
          signal: AbortSignal.timeout(15_000),
        });
      } catch {
        // Transient network / server restart / aborted navigation: never crash or wipe valid tokens
        return null;
      }
      if (!res.ok) {
        if ((res.status === 400 || res.status === 401 || res.status === 403 || res.status === 422) &&
            window.localStorage.getItem(REFRESH_KEY) === latestRefresh) {
          clearStoredTokens();
        }
        return null;
      }
      try {
        const data = await res.json();
        if (
          typeof data?.access_token !== "string" ||
          !data.access_token ||
          typeof data?.refresh_token !== "string" ||
          !data.refresh_token
        ) {
          return null;
        }
        setStoredTokens(data.access_token, data.refresh_token, false);
        return data.access_token as string;
      } catch {
        return null;
      }
    };

    if (typeof navigator !== "undefined" && navigator.locks?.request) {
      return navigator.locks.request("aioi_token_refresh", doFetch);
    }
    return doFetch();
  };

  refreshInFlight = runRefresh();

  try {
    return await refreshInFlight;
  } finally {
    refreshInFlight = null;
  }
}

export interface ApiRequestOptions extends RequestInit {
  /** Override per-request timeout in ms (defaults to 20s for reads, 180s for long scans/training). */
  timeoutMs?: number;
}

const LONG_OPERATION_PATH_RE =
  /\/(scan|analyze|recheck|performance-review|auto-trade\/run|ai\/ml\/train|generator|backtests(?:\/compare|\/datasets\/fetch-candles)?)(?:[/?]|$)/i;

/**
 * Live money-path operations run far longer than a read: the backend
 * entry chase lasts up to 45s (60s max) per leg plus fill polling,
 * marketable-limit exits up to 90s, and square-off-all runs exits
 * sequentially. A 20s client timeout would abandon these mid-flight
 * and force the UI into an "outcome unknown" state during normal
 * operation, so each gets a timeout above its backend duration (C1).
 */
function resolveLiveTimeoutMs(path: string, method: string): number | null {
  if (method !== "POST") return null;
  if (path === "/trading/square-off-all") return 600_000;
  if (path === "/trading/orders") return 300_000;
  if (/^\/trading\/positions\/[^/]+\/exit$/.test(path)) return 180_000;
  if (/^\/trading\/orders\/[^/]+\/cancel$/.test(path)) return 120_000;
  if (path === "/trading/reconcile") return 180_000;
  if (path.startsWith("/risk/kill-switch/")) return 120_000;
  if (/^\/equity-delivery\/signals\/[^/]+\/approve$/.test(path)) return 120_000;
  if (/^\/equity-delivery\/positions\/[^/]+\/exit$/.test(path)) return 120_000;
  if (path === "/equity-delivery/positions/monitor") return 120_000;
  return null;
}

function resolveTimeoutMs(path: string, options: ApiRequestOptions): number {
  if (typeof options.timeoutMs === "number" && options.timeoutMs > 0) {
    return options.timeoutMs;
  }
  const method = (options.method || "GET").toUpperCase();
  const liveTimeout = resolveLiveTimeoutMs(path, method);
  if (liveTimeout !== null) return liveTimeout;
  if (method === "POST" && LONG_OPERATION_PATH_RE.test(path)) {
    return 180_000;
  }
  if (method === "GET" && path.startsWith("/equity-delivery/signals") && !path.includes("auto_scan=false")) {
    return 120_000;
  }
  if (method === "GET" && path.startsWith("/market/options/chain")) {
    return 45_000;
  }
  return 20_000;
}

export async function apiRequest<T>(
  path: string,
  options: ApiRequestOptions = {},
  retryOnAuth = true
): Promise<T> {
  const token = getStoredAccessToken();
  const headers = new Headers(options.headers);
  if (!headers.has("Content-Type") && options.body) {
    headers.set("Content-Type", "application/json");
  }
  if (token) {
    headers.set("Authorization", `Bearer ${token}`);
  }

  const { signal: externalSignal, ...rawFetchOptions } = options;
  const fetchOptions: RequestInit = { ...rawFetchOptions };
  delete (fetchOptions as Record<string, unknown>).timeoutMs;
  const timeoutMs = resolveTimeoutMs(path, options);
  const controller = new AbortController();
  let timedOut = false;

  const onExternalAbort = () => controller.abort();
  if (externalSignal) {
    if (externalSignal.aborted) {
      throw new ApiError("Request aborted", 0, "ABORTED");
    }
    externalSignal.addEventListener("abort", onExternalAbort, { once: true });
  }
  const timeoutId =
    typeof window !== "undefined"
      ? window.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

  const apiBase = getApiBase();
  let res: Response;
  try {
    res = await fetch(`${apiBase}${path}`, {
      ...fetchOptions,
      headers,
      cache: "no-store",
      signal: controller.signal,
    });
  } catch (err) {
    if (timedOut) {
      throw new ApiError(
        "The server took too long to respond. Check your connection and try again.",
        0,
        "TIMEOUT",
        `Timed out after ${Math.round(timeoutMs / 1000)}s · ${path}`
      );
    }
    if (externalSignal?.aborted || (err instanceof Error && err.name === "AbortError")) {
      throw new ApiError("Request aborted", 0, "ABORTED");
    }
    const reason = err instanceof Error && err.message ? err.message : "Network error";
    throw new ApiError(
      "Can't reach the server right now. Check your connection and try again — if this persists, the backend may be down.",
      0,
      "NETWORK_ERROR",
      `${apiBase}${path} (${reason})`
    );
  }
  // The timeout stays armed until the body is fully read: fetch()
  // resolves at headers, so clearing it here would let a stalled
  // body hang the caller forever (S1). releaseGuards() disarms it.
  const releaseGuards = () => {
    if (timeoutId !== null) window.clearTimeout(timeoutId);
    if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
  };

  if (res.status === 401 && path !== "/auth/login" && path !== "/auth/refresh") {
    if (!retryOnAuth) {
      if (window.localStorage.getItem(ACCESS_KEY) === token) {
        clearStoredTokens();
        emitSessionExpired();
      }
    } else {
      const latestToken = getStoredAccessToken();
      if (latestToken && latestToken !== token) {
        return apiRequest<T>(path, options, false);
      }
      const newAccess = await refreshAccessToken();
      if (newAccess) {
        return apiRequest<T>(path, options, false);
      }
      if (!window.localStorage.getItem(REFRESH_KEY) && window.localStorage.getItem(ACCESS_KEY) === token) {
        clearStoredTokens();
        emitSessionExpired();
      }
    }
  }

  if (!res.ok) {
    let message = "The server could not complete this request. Please try again.";
    let code = "HTTP_ERROR";
    let details = `HTTP ${res.status} · ${path}`;
    try {
      const errBody = await res.json();
      if (errBody?.error?.message) {
        // Server messages are operator-facing (risk rules, validation) — keep them.
        message = errBody.error.message;
        code = errBody.error.code || code;
        details = `HTTP ${res.status} · ${code} · ${path}`;
      } else if (errBody?.detail) {
        message = typeof errBody.detail === "string" ? errBody.detail : "The request was not accepted. Check the highlighted fields and try again.";
        details = `HTTP ${res.status} · ${path} · ${JSON.stringify(errBody.detail)}`;
      }
    } catch {
      // ignore non-json error bodies
    }
    if (res.status === 401) {
      message = "Your session has expired. Sign in again to continue.";
    } else if (res.status === 403 && code === "HTTP_ERROR") {
      message = "You don't have permission to do that. If this seems wrong, sign in again or contact an admin.";
    } else if (res.status >= 500 && code === "HTTP_ERROR") {
      message =
        "The server hit an error and could not confirm whether your request completed. For orders or exits, check the Order Book and Positions before retrying.";
    }
    releaseGuards();
    throw new ApiError(message, res.status, code, details);
  }

  if (res.status === 204) {
    releaseGuards();
    return undefined as T;
  }
  try {
    const body = (await res.json()) as T;
    releaseGuards();
    return body;
  } catch (err) {
    releaseGuards();
    if (timedOut) {
      throw new ApiError(
        "The server took too long to respond. Check your connection and try again.",
        0,
        "TIMEOUT",
        `Timed out after ${Math.round(timeoutMs / 1000)}s · ${path}`
      );
    }
    if (externalSignal?.aborted || (err instanceof Error && err.name === "AbortError")) {
      throw new ApiError("Request aborted", 0, "ABORTED");
    }
    throw new ApiError(
      "The server returned an unreadable response. For orders or exits, verify the outcome before retrying.",
      res.status,
      "BAD_RESPONSE",
      `${path} (${err instanceof Error ? err.message : "body read failed"})`
    );
  }
}
