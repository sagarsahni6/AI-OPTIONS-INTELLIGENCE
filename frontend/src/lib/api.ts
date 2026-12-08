function alignLoopbackHost(rawUrl: string): string {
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

function getApiBase(): string {
  if (process.env.NEXT_PUBLIC_API_URL) {
    return alignLoopbackHost(process.env.NEXT_PUBLIC_API_URL);
  }
  if (typeof window !== "undefined") {
    return `${window.location.protocol}//${window.location.hostname}:8000/api/v1`;
  }
  return "http://127.0.0.1:8000/api/v1";
}

const ACCESS_KEY = "aioi_access_token";
const REFRESH_KEY = "aioi_refresh_token";

export function getStoredAccessToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem(ACCESS_KEY);
}

export function setStoredTokens(accessToken: string, refreshToken: string): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(ACCESS_KEY, accessToken);
  window.localStorage.setItem(REFRESH_KEY, refreshToken);
}

export function clearStoredTokens(): void {
  if (typeof window === "undefined") return;
  window.localStorage.removeItem(ACCESS_KEY);
  window.localStorage.removeItem(REFRESH_KEY);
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
        setStoredTokens(data.access_token, data.refresh_token);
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

export async function apiRequest<T>(
  path: string,
  options: RequestInit = {},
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

  const apiBase = getApiBase();
  let res: Response;
  try {
    res = await fetch(`${apiBase}${path}`, {
      ...options,
      headers,
      cache: "no-store",
    });
  } catch (err) {
    const reason = err instanceof Error && err.message ? err.message : "Network error";
    throw new ApiError(
      `Unable to reach API at ${apiBase}${path} (${reason}). Ensure the backend server is running.`,
      0,
      "NETWORK_ERROR"
    );
  }

  if (res.status === 401 && retryOnAuth && path !== "/auth/login" && path !== "/auth/refresh") {
    const latestToken = getStoredAccessToken();
    if (latestToken && latestToken !== token) {
      return apiRequest<T>(path, options, false);
    }
    const newAccess = await refreshAccessToken();
    if (newAccess) {
      return apiRequest<T>(path, options, false);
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
