"use client";

import { useEffect, useState } from "react";
import {
  apiRequest,
  getCachedUserProfile,
  getStoredAccessToken,
  setCachedUserProfile,
  subscribeAuthChanges,
} from "@/lib/api";

interface UserIdentity {
  id: string;
}

export function isUserOrdersChannel(channel: string): boolean {
  return channel.startsWith("user:") && channel.endsWith(":orders");
}

export type IdentityStatus = "ready" | "loading" | "signed-out" | "degraded";

export interface UserOrdersChannelState {
  channel: string | null;
  /**
   * "degraded" means identity sync is failing and retrying with backoff —
   * surfaces must show that live order updates may be missing instead of
   * silently dropping the channel forever (mirrors the positions channel).
   */
  status: IdentityStatus;
}

/**
 * Resolve the signed-in user's orders channel (`user:{id}:orders`, mirroring
 * `user:{id}:positions`), retrying identity sync with exponential backoff on
 * failure (1s → 30s cap) instead of giving up silently. Retries also fire on
 * auth changes and when the tab regains visibility.
 */
export function useUserOrdersChannelState(): UserOrdersChannelState {
  const [state, setState] = useState<UserOrdersChannelState>(() => {
    const cachedId = getCachedUserProfile<UserIdentity>()?.id ?? null;
    return {
      channel: cachedId ? `user:${cachedId}:orders` : null,
      status: cachedId ? "ready" : getStoredAccessToken() ? "loading" : "signed-out",
    };
  });

  useEffect(() => {
    let active = true;
    let retryTimer: number | null = null;
    let backoffMs = 1000;

    const clearRetry = () => {
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const scheduleRetry = () => {
      clearRetry();
      const delay = backoffMs;
      backoffMs = Math.min(30_000, backoffMs * 2);
      retryTimer = window.setTimeout(() => {
        retryTimer = null;
        if (active) syncIdentity();
      }, delay);
    };

    const syncIdentity = () => {
      if (!active) return;
      const token = getStoredAccessToken();
      if (!token) {
        backoffMs = 1000;
        setState({ channel: null, status: "signed-out" });
        return;
      }
      const cached = getCachedUserProfile<UserIdentity>();
      if (cached?.id) {
        backoffMs = 1000;
        setState({ channel: `user:${cached.id}:orders`, status: "ready" });
        return;
      }
      apiRequest<UserIdentity>("/auth/me")
        .then((me) => {
          if (!active) return;
          setCachedUserProfile(me);
          backoffMs = 1000;
          setState({ channel: `user:${me.id}:orders`, status: "ready" });
        })
        .catch(() => {
          if (!active) return;
          // No silent give-up: mark degraded and keep retrying with backoff.
          setState((prev) => ({
            channel: prev.channel,
            status: getStoredAccessToken() ? "degraded" : "signed-out",
          }));
          if (getStoredAccessToken()) scheduleRetry();
        });
    };

    syncIdentity();
    const unsub = subscribeAuthChanges(syncIdentity);
    const onVisibility = () => {
      if (!document.hidden) syncIdentity();
    };
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      active = false;
      clearRetry();
      unsub();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, []);

  return state;
}

/** Channel name only (backward-compatible). Prefer the State variant for new UI. */
export function useUserOrdersChannel(): string | null {
  return useUserOrdersChannelState().channel;
}
