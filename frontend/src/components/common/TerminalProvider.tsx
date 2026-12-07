"use client";

import React, { createContext, useCallback, useContext, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { X } from "lucide-react";
import type { DataProvenance } from "@/types/trading";
import {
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

interface TerminalContextValue {
  theme: TerminalTheme;
  toggleTheme: () => void;
  soundMuted: boolean;
  toggleSound: () => void;
  desktopAlertsStatus: NotificationPermission | "unsupported";
  enableDesktopAlerts: () => Promise<void>;
  pushLiveAlert: (alert: Omit<TerminalToast, "id">) => void;
  activeProvenance: DataProvenance;
  setActiveProvenance: (prov: DataProvenance) => void;
}

const THEME_STORAGE_KEY = "ai_options_theme";

const TerminalContext = createContext<TerminalContextValue>({
  theme: "light",
  toggleTheme: () => {},
  soundMuted: false,
  toggleSound: () => {},
  desktopAlertsStatus: "unsupported",
  enableDesktopAlerts: async () => {},
  pushLiveAlert: () => {},
  activeProvenance: "PAPER",
  setActiveProvenance: () => {},
});

export function useTerminal() {
  return useContext(TerminalContext);
}

export function TerminalProvider({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [theme, setTheme] = useState<TerminalTheme>("light");
  const [soundMuted, setSoundMuted] = useState(false);
  const [desktopAlertsStatus, setDesktopAlertsStatus] = useState<
    NotificationPermission | "unsupported"
  >("unsupported");
  const [activeProvenance, setActiveProvenance] = useState<DataProvenance>("PAPER");
  const [toasts, setToasts] = useState<TerminalToast[]>([]);

  useEffect(() => {
    const savedTheme = window.localStorage.getItem(THEME_STORAGE_KEY);
    const initialTheme: TerminalTheme = savedTheme === "dark" ? "dark" : "light";
    setTheme(initialTheme);
    document.documentElement.classList.toggle("dark", initialTheme === "dark");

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
    setToasts((prev) => prev.filter((t) => t.id !== id));
  }, []);

  const pushLiveAlert = useCallback(
    (alert: Omit<TerminalToast, "id">) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [{ ...alert, id }, ...prev].slice(0, 4));
      playAlertChime(alert.event_type, alert.severity);
      triggerDesktopNotification(
        alert.title,
        alert.body,
        alert.href
          ? () => {
              alert.onOpen?.();
              router.push(alert.href!);
            }
          : undefined
      );
      window.setTimeout(() => {
        setToasts((prev) => prev.filter((t) => t.id !== id));
      }, 6500);
    },
    [router]
  );

  function openToast(t: TerminalToast) {
    if (!t.href) return;
    t.onOpen?.();
    dismissToast(t.id);
    router.push(t.href);
  }

  return (
    <TerminalContext.Provider
      value={{
        theme,
        toggleTheme,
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
        <div
          aria-live="polite"
          className="fixed bottom-4 right-4 z-50 flex flex-col gap-2 w-80 max-w-[calc(100vw-2rem)]"
        >
          {toasts.map((t) => {
            const isCritical =
              t.severity === "CRITICAL" ||
              t.severity === "WARNING" ||
              t.event_type === "STOP_LOSS_TRIGGERED" ||
              t.event_type === "DAILY_RISK_LOCKOUT";
            return (
              <div
                key={t.id}
                className={`rounded-lg border p-3 shadow-lg backdrop-blur-sm text-xs transition-all motion-reduce:transition-none ${
                  t.href ? "hover:border-sky-500" : ""
                } ${
                  isCritical
                    ? "bg-rose-50/95 dark:bg-rose-950/90 border-rose-300 dark:border-rose-700 text-rose-950 dark:text-rose-100"
                    : "bg-terminal-panel/95 border-sky-300 dark:border-sky-700 text-terminal-text"
                }`}
              >
                <div className="flex items-start justify-between gap-2">
                  {t.href ? (
                    <button
                      type="button"
                      onClick={() => openToast(t)}
                      className="text-left flex-1 font-mono font-semibold text-[11px] uppercase tracking-wider hover:underline"
                    >
                      {t.title}
                    </button>
                  ) : (
                    <div className="font-mono font-semibold text-[11px] uppercase tracking-wider">
                      {t.title}
                    </div>
                  )}
                  <button
                    type="button"
                    aria-label="Dismiss alert"
                    onClick={() => dismissToast(t.id)}
                    className="p-0.5 rounded opacity-75 hover:opacity-100 shrink-0"
                  >
                    <X className="w-3.5 h-3.5" aria-hidden="true" />
                  </button>
                </div>
                {t.href ? (
                  <button
                    type="button"
                    onClick={() => openToast(t)}
                    className="mt-1 block w-full text-left"
                  >
                    <p className="text-terminal-secondary leading-snug">{t.body}</p>
                    <div className="mt-1.5 text-[10px] font-mono font-semibold text-sky-700 dark:text-sky-400">
                      Click to open →
                    </div>
                  </button>
                ) : (
                  <p className="mt-1 text-terminal-secondary leading-snug">{t.body}</p>
                )}
              </div>
            );
          })}
        </div>
      )}
    </TerminalContext.Provider>
  );
}
