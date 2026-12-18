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

export function isUserPositionsChannel(channel: string): boolean {
  return channel.startsWith("user:") && channel.endsWith(":positions");
}

export function useUserPositionsChannel(): string | null {
  const [userId, setUserId] = useState<string | null>(
    () => getCachedUserProfile<UserIdentity>()?.id ?? null
  );

  useEffect(() => {
    let active = true;
    const syncIdentity = () => {
      const token = getStoredAccessToken();
      if (!token) {
        if (active) setUserId(null);
        return;
      }
      const cached = getCachedUserProfile<UserIdentity>();
      if (cached?.id) {
        if (active) setUserId(cached.id);
        return;
      }
      apiRequest<UserIdentity>("/auth/me")
        .then((me) => {
          setCachedUserProfile(me);
          if (active) setUserId(me.id);
        })
        .catch(() => {});
    };

    syncIdentity();
    const unsub = subscribeAuthChanges(syncIdentity);
    return () => {
      active = false;
      unsub();
    };
  }, []);

  return userId ? `user:${userId}:positions` : null;
}
