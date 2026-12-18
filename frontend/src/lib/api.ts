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

export class ApiError extends Error {
  status: number;
  code: string;

  constructor(message: string, status: number, code = "API_ERROR") {
    super(message);
    this.status = status;
    this.code = code;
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
  /\/(scan|analyze|recheck|performance-review|auto-trade\/run|ai\/ml\/train|backtests(?:\/compare|\/datasets\/fetch-candles)?)(?:[/?]|$)/i;

function resolveTimeoutMs(path: string, options: ApiRequestOptions): number {
  if (typeof options.timeoutMs === "number" && options.timeoutMs > 0) {
    return options.timeoutMs;
  }
  const method = (options.method || "GET").toUpperCase();
  if (method === "POST" && LONG_OPERATION_PATH_RE.test(path)) {
    return 180_000;
  }
  if (method === "GET" && path.startsWith("/equity-delivery/signals") && !path.includes("auto_scan=false")) {
    return 60_000;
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
      throw new ApiError(`Request timed out after ${Math.round(timeoutMs / 1000)}s at ${path}`, 0, "TIMEOUT");
    }
    if (externalSignal?.aborted || (err instanceof Error && err.name === "AbortError")) {
      throw new ApiError("Request aborted", 0, "ABORTED");
    }
    const reason = err instanceof Error && err.message ? err.message : "Network error";
    throw new ApiError(
      `Unable to reach API at ${apiBase}${path} (${reason}). Ensure the backend server is running.`,
      0,
      "NETWORK_ERROR"
    );
  } finally {
    if (timeoutId !== null) window.clearTimeout(timeoutId);
    if (externalSignal) externalSignal.removeEventListener("abort", onExternalAbort);
  }

  if (res.status === 401 && path !== "/auth/login" && path !== "/auth/refresh") {
    if (!retryOnAuth) {
      if (window.localStorage.getItem(ACCESS_KEY) === token) {
        clearStoredTokens();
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
      }
    }
  }

  if (!res.ok) {
    let message = `Request failed (${res.status})`;
    let code = "HTTP_ERROR";
    try {
      const errBody = await res.json();
      if (errBody?.error?.message) {
        message = errBody.error.message;
        code = errBody.error.code || code;
      } else if (errBody?.detail) {
        message = typeof errBody.detail === "string" ? errBody.detail : JSON.stringify(errBody.detail);
      }
    } catch {
      // ignore non-json error bodies
    }
    throw new ApiError(message, res.status, code);
  }

  if (res.status === 204) {
    return undefined as T;
  }
  return (await res.json()) as T;
}
