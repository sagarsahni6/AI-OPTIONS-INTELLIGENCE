"use client";

import React, { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import { X } from "lucide-react";
import type { DataProvenance } from "@/types/trading";
import { Button, IconButton } from "@/components/common/ui";
import {
  alertUrgency,
  getDesktopNotificationStatus,
  isAlertSoundMuted,
  playAlertChime,
  requestDesktopNotificationPermission,
  setAlertSoundMuted,
  triggerDesktopNotification,
} from "@/lib/alerts";

export type TerminalTheme = "light" | "dark";

export interface TerminalToast {
  id: string;
  title: string;
  body: string;
  severity: string;
  event_type: string;
  href?: string;
  onOpen?: () => void;
}

export type TableDensity = "comfortable" | "compact";

interface TerminalContextValue {
  theme: TerminalTheme;
  toggleTheme: () => void;
  density: TableDensity;
  toggleDensity: () => void;
  soundMuted: boolean;
  toggleSound: () => void;
  desktopAlertsStatus: NotificationPermission | "unsupported";
  enableDesktopAlerts: () => Promise<void>;
  pushLiveAlert: (alert: Omit<TerminalToast, "id">) => void;
  activeProvenance: DataProvenance;
  setActiveProvenance: (prov: DataProvenance) => void;
}

const THEME_STORAGE_KEY = "ai_options_theme";
const DENSITY_STORAGE_KEY = "ai_options_density";
const MAX_VISIBLE_TOASTS = 4;
const MAX_KEPT_TOASTS = 12;
const AUTO_DISMISS_MS = 6500;

const TerminalContext = createContext<TerminalContextValue>({
  theme: "light",
  toggleTheme: () => {},
  density: "comfortable",
  toggleDensity: () => {},
  soundMuted: false,
  toggleSound: () => {},
  desktopAlertsStatus: "unsupported",
  enableDesktopAlerts: async () => {},
  pushLiveAlert: () => {},
  activeProvenance: "UNKNOWN",
  setActiveProvenance: () => {},
});

export function useTerminal() {
  return useContext(TerminalContext);
}

/**
 * Global kill-switch / lockout state (H2). The context lives here so any
 * component can import the hook; AppShell owns the polling that fills it
 * (from /risk/status) and provides the values. Pages must disable
 * order-entry buttons while `active` is true.
 */
export interface KillSwitchState {
  /** true = halted, false = armed normally, null = not yet known / signed out. */
  active: boolean | null;
  dailyLockout: boolean;
  weeklyLockout: boolean;
  drawdownHalted: boolean;
  openPositions: number | null;
  maxPositions: number | null;
  updatedAt: number | null;
  error: string | null;
  refresh: () => Promise<void>;
}

export const KillSwitchContext = createContext<KillSwitchState>({
  active: null,
  dailyLockout: false,
  weeklyLockout: false,
  drawdownHalted: false,
  openPositions: null,
  maxPositions: null,
  updatedAt: null,
  error: null,
  refresh: async () => {},
});

/** Read global kill-switch / lockout state. Disable order-entry buttons when `active` is true. */
export function useKillSwitch(): KillSwitchState {
  return useContext(KillSwitchContext);
}

function isCriticalToast(t: Pick<TerminalToast, "severity" | "event_type">): boolean {
  return alertUrgency(t.event_type, t.severity) === "critical";
}

export function TerminalProvider({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [theme, setTheme] = useState<TerminalTheme>("light");
  const [density, setDensity] = useState<TableDensity>("comfortable");
  const [soundMuted, setSoundMuted] = useState(false);
  const [desktopAlertsStatus, setDesktopAlertsStatus] = useState<
    NotificationPermission | "unsupported"
  >("unsupported");
  // Provenance starts UNKNOWN (amber) until a page reports a real source —
  // it is never derived from the trading mode (C14).
  const [activeProvenance, setActiveProvenance] = useState<DataProvenance>("UNKNOWN");
  const [toasts, setToasts] = useState<TerminalToast[]>([]);
  const [showAllToasts, setShowAllToasts] = useState(false);
  const dismissTimersRef = useRef(new Map<string, number>());

  useEffect(() => {
    // The pre-paint script in layout.tsx applies the theme class before
    // first paint (M8), but React hydration can patch the <html> className
    // back to the server-rendered value and drop it. Re-apply from storage
    // (the source of truth) so the theme survives reloads.
    const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
    const initialTheme: TerminalTheme =
      stored === "dark" || stored === "light"
        ? stored
        : document.documentElement.classList.contains("dark")
          ? "dark"
          : "light";
    document.documentElement.classList.toggle("dark", initialTheme === "dark");
    setTheme(initialTheme);
    const storedDensity = window.localStorage.getItem(DENSITY_STORAGE_KEY);
    if (storedDensity === "compact" || storedDensity === "comfortable") {
      setDensity(storedDensity);
      document.documentElement.dataset.density = storedDensity;
    }
    setSoundMuted(isAlertSoundMuted());
    setDesktopAlertsStatus(getDesktopNotificationStatus());
  }, []);

  const toggleTheme = useCallback(() => {
    setTheme((prev) => {
      const next: TerminalTheme = prev === "dark" ? "light" : "dark";
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
      document.documentElement.classList.toggle("dark", next === "dark");
      return next;
    });
  }, []);

  const toggleDensity = useCallback(() => {
    setDensity((prev) => {
      const next: TableDensity = prev === "compact" ? "comfortable" : "compact";
      window.localStorage.setItem(DENSITY_STORAGE_KEY, next);
      document.documentElement.dataset.density = next;
      return next;
    });
  }, []);

  const toggleSound = useCallback(() => {
    setSoundMuted((prev) => {
      const next = !prev;
      setAlertSoundMuted(next);
      return next;
    });
  }, []);

  const enableDesktopAlerts = useCallback(async () => {
    const res = await requestDesktopNotificationPermission();
    setDesktopAlertsStatus(res);
  }, []);

  const dismissToast = useCallback((id: string) => {
    const timer = dismissTimersRef.current.get(id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      dismissTimersRef.current.delete(id);
    }
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const pushLiveAlert = useCallback(
    (alert: Omit<TerminalToast, "id">) => {
      const urgency = alertUrgency(alert.event_type, alert.severity);
      const critical = urgency === "critical";
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;

      setToasts((prev) => {
        // Dedupe: an identical alert already on screen is refreshed in
        // place rather than stacked again.
        const existing = prev.find(
          (t) => t.event_type === alert.event_type && t.title === alert.title && t.body === alert.body
        );
        if (existing) return prev;
        const next = [{ ...alert, id }, ...prev];
        if (next.length <= MAX_KEPT_TOASTS) return next;
        // Overflow: drop oldest non-critical first; critical alerts are
        // never silently dropped (H20).
        const trimmed: TerminalToast[] = [];
        let dropped = next.length - MAX_KEPT_TOASTS;
        for (let i = next.length - 1; i >= 0; i--) {
          if (dropped > 0 && !isCriticalToast(next[i])) {
            dropped--;
            continue;
          }
          trimmed.unshift(next[i]);
        }
        return trimmed;
      });

      playAlertChime(alert.event_type, alert.severity);
      triggerDesktopNotification(
        alert.title,
        alert.body,
        alert.href
          ? () => {
              alert.onOpen?.();
              router.push(alert.href!);
            }
          : undefined,
        {
          tag: `aioi-${alert.event_type}-${alert.title}`,
          urgency,
          requireInteraction: critical,
        }
      );

      // Critical alerts persist until acknowledged; only non-critical
      // alerts auto-dismiss (H20).
      if (!critical) {
        const timer = window.setTimeout(() => dismissToast(id), AUTO_DISMISS_MS);
        dismissTimersRef.current.set(id, timer);
      }
    },
    [router, dismissToast]
  );

  function openToast(t: TerminalToast) {
    if (!t.href) return;
    t.onOpen?.();
    dismissToast(t.id);
    router.push(t.href);
  }

  // Critical alerts first so they are never hidden behind the overflow cut.
  const orderedToasts = [...toasts].sort(
    (a, b) => Number(isCriticalToast(b)) - Number(isCriticalToast(a))
  );
  const visibleToasts = showAllToasts ? orderedToasts : orderedToasts.slice(0, MAX_VISIBLE_TOASTS);
  const hiddenCount = orderedToasts.length - visibleToasts.length;
  const criticalToasts = visibleToasts.filter(isCriticalToast);
  const standardToasts = visibleToasts.filter((t) => !isCriticalToast(t));

  const renderToast = (t: TerminalToast) => {
    const critical = isCriticalToast(t);
    return (
      <div
        key={t.id}
        role={critical ? "alert" : undefined}
        className={`rounded-lg border p-3 shadow-lg backdrop-blur-sm text-xs transition-all motion-reduce:transition-none ${
          critical
            ? "bg-loss-bg border-loss-border text-loss"
            : "bg-terminal-panel/95 border-info-border text-terminal-text"
        }`}
      >
        <div className="flex items-start justify-between gap-2">
          <div className="font-mono font-semibold text-data uppercase tracking-wider">{t.title}</div>
          <IconButton label={critical ? "Acknowledge alert" : "Dismiss alert"} className="shrink-0" onClick={() => dismissToast(t.id)}>
            <X className="w-3.5 h-3.5" aria-hidden="true" />
          </IconButton>
        </div>
        <p className="mt-1 leading-snug text-terminal-secondary">{t.body}</p>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          {t.href && (
            <Button variant="primary" className="text-data" onClick={() => openToast(t)}>
              Open
            </Button>
          )}
          {critical && (
            <Button variant="outline" className="text-data" onClick={() => dismissToast(t.id)}>
              Acknowledge
            </Button>
          )}
        </div>
      </div>
    );
  };

  return (
    <TerminalContext.Provider
      value={{
        theme,
        toggleTheme,
        density,
        toggleDensity,
        soundMuted,
        toggleSound,
        desktopAlertsStatus,
        enableDesktopAlerts,
        pushLiveAlert,
        activeProvenance,
        setActiveProvenance,
      }}
    >
      {children}
      {toasts.length > 0 && (
        <div className="fixed bottom-4 right-4 z-50 flex flex-col gap-2 w-80 max-w-[calc(100vw-2rem)] max-h-[calc(100vh-2rem)] overflow-y-auto">
          {/* Critical alerts announce assertively; standard ones politely (H20). */}
          <div aria-live="assertive" className="flex flex-col gap-2">
            {criticalToasts.map(renderToast)}
          </div>
          <div aria-live="polite" className="flex flex-col gap-2">
            {standardToasts.map(renderToast)}
          </div>
          {(hiddenCount > 0 || showAllToasts) && (
            <Button variant="outline" className="text-data" onClick={() => setShowAllToasts((v) => !v)} aria-expanded={showAllToasts}>
              {showAllToasts ? "Show fewer alerts" : `View all alerts (${hiddenCount} more)`}
            </Button>
          )}
        </div>
      )}
    </TerminalContext.Provider>
  );
}
