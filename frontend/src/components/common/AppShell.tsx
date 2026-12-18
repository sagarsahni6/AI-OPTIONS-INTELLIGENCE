"use client";

import React, { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  Activity,
  AlertOctagon,
  BarChart3,
  Bell,
  Bot,
  Briefcase,
  CheckSquare,
  Cpu,
  FileText,
  Flame,
  FlaskConical,
  LayoutDashboard,
  LineChart,
  ListOrdered,
  LogOut,
  Menu,
  Moon,
  Radio,
  Radar,
  Settings,
  ShieldAlert,
  Sun,
  Table2,
  TrendingUp,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import {
  ApiError,
  apiRequest,
  clearStoredTokens,
  getCachedUserProfile,
  getStoredAccessToken,
  setCachedUserProfile,
  subscribeAuthChanges,
} from "@/lib/api";
import { useLiveStream } from "@/hooks/useLiveStream";
import { ModeBadge, ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { useTerminal } from "@/components/common/TerminalProvider";
import type { MarketSessionStatus, SystemHealth, UserProfile } from "@/types/trading";

interface InAppNotification {
  id: string;
  event_type: string;
  severity: string;
  title: string;
  message: string;
  payload?: Record<string, unknown>;
  is_read: boolean;
  sent_at: string;
}

function getNotificationHref(n: InAppNotification): string {
  const p = n.payload ?? {};
  if (n.event_type === "TRADE_APPROVAL_PENDING" || n.event_type === "APPROVAL_EXPIRED") {
    return p.proposal_id ? `/approvals?proposal_id=${encodeURIComponent(String(p.proposal_id))}` : "/approvals";
  }
  if (
    n.event_type === "NEW_OPPORTUNITY" ||
    n.event_type === "OPPORTUNITY_REJECTED" ||
    n.event_type === "MARKET_DATA_STALE"
  ) {
    const qs = new URLSearchParams();
    qs.set("notification_id", n.id);
    if (p.analysis_id) qs.set("analysis_id", String(p.analysis_id));
    if (p.instrument) qs.set("instrument", String(p.instrument));
    if (p.strategy_code) qs.set("strategy_code", String(p.strategy_code));
    if (p.candidate_id) qs.set("candidate_id", String(p.candidate_id));
    if (p.source) {
      qs.set("source", String(p.source));
    } else if (!p.analysis_id && n.title.startsWith("Strategy Setup:")) {
      qs.set("source", "strategy_engine");
    }
    if (n.event_type !== "NEW_OPPORTUNITY") {
      qs.set("alert_type", n.event_type);
    }
    return `/ai-scanner?${qs.toString()}`;
  }
  if (n.event_type.includes("RISK") || n.event_type === "KILL_SWITCH") {
    return "/risk";
  }
  if (n.event_type === "BROKER_DISCONNECTED" || n.event_type === "NVIDIA_NIM_UNAVAILABLE") {
    return "/system";
  }
  if (p.mode === "LIVE" || n.title.startsWith("Live")) {
    return "/positions";
  }
  return "/paper-trading";
}

interface NavItem {
  href: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

interface NavGroup {
  title: string;
  items: NavItem[];
}

const NAV_GROUPS: NavGroup[] = [
  {
    title: "Markets",
    items: [
      { href: "/dashboard", label: "Overview", icon: LayoutDashboard },
      { href: "/market", label: "Live Market", icon: LineChart },
      { href: "/watchlist", label: "Watchlist", icon: Radio },
      { href: "/option-chain", label: "Option Chain", icon: Table2 },
    ],
  },
  {
    title: "Intelligence",
    items: [
      { href: "/ai-scanner", label: "AI Scanner", icon: Radar },
      { href: "/strategy-lab", label: "Strategy Lab", icon: FlaskConical },
      { href: "/agents", label: "AI Agents", icon: Bot },
    ],
  },
  {
    title: "Execution",
    items: [
      { href: "/equity-delivery", label: "Equity Delivery", icon: TrendingUp },
      { href: "/approvals", label: "Approvals", icon: CheckSquare },
      { href: "/positions", label: "Positions", icon: Briefcase },
      { href: "/orders", label: "Order Book", icon: ListOrdered },
      { href: "/paper-trading", label: "Paper Trading", icon: Activity },
      { href: "/portfolio", label: "Portfolio Heat", icon: Flame },
      { href: "/backtesting", label: "Backtesting", icon: BarChart3 },
      { href: "/journal", label: "Trade Journal", icon: FileText },
    ],
  },
  {
    title: "Governance",
    items: [
      { href: "/risk", label: "Risk Center", icon: ShieldAlert },
      { href: "/settings", label: "Settings", icon: Settings },
      { href: "/system", label: "System Monitor", icon: Cpu },
    ],
  },
];

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [authVerifying, setAuthVerifying] = useState(false);
  const [istClock, setIstClock] = useState<string>("--:--:-- IST");
  const [nowEpochMs, setNowEpochMs] = useState<number>(() => Date.now());
  const [notifOpen, setNotifOpen] = useState(false);
  const [notifications, setNotifications] = useState<InAppNotification[]>([]);
  const [scanningNotifs, setScanningNotifs] = useState(false);
  const lastAlertIdRef = useRef<string | null>(null);
  const notifMenuRef = useRef<HTMLDivElement | null>(null);
  const {
    theme,
    toggleTheme,
    soundMuted,
    toggleSound,
    desktopAlertsStatus,
    enableDesktopAlerts,
    setActiveProvenance,
    pushLiveAlert,
  } = useTerminal();

  const notifChannels = user ? ["system:health", `user:${user.id}:notifications`] : ["system:health"];
  const { lastMessage: notifStreamMsg } = useLiveStream(notifChannels);

  useEffect(() => {
    const updateClock = () => {
      const formatted = new Intl.DateTimeFormat("en-IN", {
        timeZone: "Asia/Kolkata",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
        hour12: false,
      }).format(new Date());
      setIstClock(`${formatted} IST`);
      setNowEpochMs(Date.now());
    };
    updateClock();
    const timer = setInterval(updateClock, 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    const syncAuth = () => {
      if (!active) return;
      const token = getStoredAccessToken();
      if (!token) {
        setUser(null);
        setAuthVerifying(false);
        return;
      }
      const cached = getCachedUserProfile<UserProfile>();
      if (cached) {
        setUser(cached);
        setAuthVerifying(false);
      } else {
        setAuthVerifying(true);
      }
      apiRequest<UserProfile>("/auth/me", { signal: controller.signal })
        .then((u) => {
          if (!active) return;
          setCachedUserProfile(u);
          setUser(u);
        })
        .catch((err) => {
          if (!active || (err instanceof ApiError && err.code === "ABORTED")) return;
          if (!getStoredAccessToken() || (err instanceof ApiError && err.status === 401)) {
            setUser(null);
          }
        })
        .finally(() => {
          if (active) setAuthVerifying(false);
        });
      apiRequest<InAppNotification[]>("/notifications?limit=20", { signal: controller.signal })
        .then((rows) => {
          if (active) setNotifications(rows);
        })
        .catch(() => { });
    };

    let retryTimer: number | null = null;
    const fetchHealth = () => {
      apiRequest<SystemHealth>("/system/health", { signal: controller.signal })
        .then((res) => {
          if (!active) return;
          setHealth(res);
          if (retryTimer !== null) {
            window.clearTimeout(retryTimer);
            retryTimer = null;
          }
        })
        .catch((err) => {
          if (!active || (err instanceof ApiError && err.code === "ABORTED")) return;
          if (retryTimer === null) {
            retryTimer = window.setTimeout(() => {
              retryTimer = null;
              if (active) fetchHealth();
            }, 3000);
          }
        });
    };

    fetchHealth();
    const healthPoll = window.setInterval(fetchHealth, 30000);
    syncAuth();
    const unsub = subscribeAuthChanges(syncAuth);
    return () => {
      active = false;
      controller.abort();
      window.clearInterval(healthPoll);
      if (retryTimer !== null) window.clearTimeout(retryTimer);
      unsub();
    };
  }, [pathname]);

  useEffect(() => {
    if (!notifStreamMsg) return;
    if (notifStreamMsg.channel === "system:health" && notifStreamMsg.event_type === "MODE_CHANGED") {
      const p = notifStreamMsg.payload;
      setHealth((prev) =>
        prev
          ? {
            ...prev,
            trading_mode: (p.trading_mode ?? prev.trading_mode) as SystemHealth["trading_mode"],
            live_execution_enabled: Boolean(p.live_execution_enabled ?? prev.live_execution_enabled),
          }
          : prev
      );
      return;
    }
    if (notifStreamMsg.channel === "system:health" && notifStreamMsg.event_type === "MARKET_SESSION_CHANGED") {
      const mktPayload = notifStreamMsg.payload as unknown as MarketSessionStatus;
      setHealth((prev) => (prev ? { ...prev, market_session: mktPayload } : prev));
      return;
    }
    if (notifStreamMsg.event_type !== "NOTIFICATION") return;
    const p = notifStreamMsg.payload;
    if (typeof p.id !== "string") return;
    const incoming: InAppNotification = {
      id: p.id,
      event_type: String(p.event_type ?? "INFO"),
      severity: String(p.severity ?? "INFO"),
      title: String(p.title ?? "Notification"),
      message: String(p.message ?? ""),
      payload: p.payload && typeof p.payload === "object" ? (p.payload as Record<string, unknown>) : {},
      is_read: false,
      sent_at: String(p.sent_at ?? new Date().toISOString()),
    };
    if (lastAlertIdRef.current !== incoming.id) {
      lastAlertIdRef.current = incoming.id;
      const targetHref = getNotificationHref(incoming);
      pushLiveAlert({
        title: incoming.title,
        body: incoming.message,
        severity: incoming.severity,
        event_type: incoming.event_type,
        href: targetHref,
        onOpen: () => {
          void markNotificationRead(incoming.id);
        },
      });
    }
    setNotifications((prev) => (prev.some((n) => n.id === incoming.id) ? prev : [incoming, ...prev]));
  }, [notifStreamMsg, pushLiveAlert]);

  async function markNotificationRead(id: string) {
    setNotifications((prev) => prev.map((n) => (n.id === id ? { ...n, is_read: true } : n)));
    try {
      await apiRequest(`/notifications/${id}/read`, { method: "POST" });
    } catch {
      // ignore transient error
    }
  }

  function openNotification(n: InAppNotification) {
    if (!n.is_read) {
      void markNotificationRead(n.id);
    }
    setNotifOpen(false);
    router.push(getNotificationHref(n));
  }

  async function markAllNotificationsRead() {
    try {
      await apiRequest("/notifications/read-all", { method: "POST" });
      setNotifications((prev) => prev.map((n) => ({ ...n, is_read: true })));
    } catch {
      // ignore transient error
    }
  }

  async function scanTradeSuggestionsNow() {
    setScanningNotifs(true);
    try {
      const res = await apiRequest<{ notifications_emitted: number }>("/notifications/scan-now", {
        method: "POST",
      });
      const rows = await apiRequest<InAppNotification[]>("/notifications?limit=25");
      setNotifications(rows);
      if (res.notifications_emitted === 0) {
        pushLiveAlert({
          title: "Watchlist Scan Complete",
          body: "No new qualifying setups above alert threshold yet.",
          severity: "INFO",
          event_type: "SCAN_INFO",
        });
      }
    } catch {
      // ignore transient error
    } finally {
      setScanningNotifs(false);
    }
  }

  useEffect(() => {
    if (!sidebarOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setSidebarOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [sidebarOpen]);

  useEffect(() => {
    if (!notifOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNotifOpen(false);
    };
    const onPointerDown = (e: MouseEvent) => {
      if (notifMenuRef.current && !notifMenuRef.current.contains(e.target as Node)) {
        setNotifOpen(false);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    window.addEventListener("mousedown", onPointerDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      window.removeEventListener("mousedown", onPointerDown);
    };
  }, [notifOpen]);

  async function handleLogout() {
    try {
      await apiRequest("/auth/logout", { method: "POST" });
    } catch {
      // clear local session regardless
    } finally {
      clearStoredTokens();
      router.push("/login");
    }
  }

  const mode = health?.trading_mode ?? "PAPER";
  const provenanceLabel: "LIVE" | "PAPER" | "BACKTEST" | "DELAYED" =
    mode === "LIVE_APPROVAL_REQUIRED"
      ? "LIVE"
      : mode === "PAPER"
        ? "PAPER"
        : mode === "BACKTEST"
          ? "BACKTEST"
          : "DELAYED";

  useEffect(() => {
    setActiveProvenance(provenanceLabel);
  }, [provenanceLabel, setActiveProvenance]);

  const mkt = health?.market_session;
  const formatRemaining = (targetIso?: string | null): string => {
    if (!targetIso) return "";
    const diffSec = Math.max(0, Math.floor((new Date(targetIso).getTime() - nowEpochMs) / 1000));
    if (!Number.isFinite(diffSec) || diffSec <= 0) return "";
    const hrs = Math.floor(diffSec / 3600);
    const mins = Math.floor((diffSec % 3600) / 60);
    const secs = diffSec % 60;
    if (hrs > 0) return `${hrs}h ${String(mins).padStart(2, "0")}m`;
    return `${mins}m ${String(secs).padStart(2, "0")}s`;
  };
  const mktCountdown = mkt
    ? mkt.is_open
      ? formatRemaining(mkt.next_close_ist)
      : formatRemaining(mkt.next_open_ist)
    : "";
  const mktToneClass = !mkt
    ? "bg-slate-100 border-slate-300 text-slate-700 dark:bg-slate-800 dark:border-slate-700 dark:text-slate-300"
    : mkt.is_open
      ? "bg-emerald-50 border-emerald-200 text-emerald-800 dark:bg-emerald-950/60 dark:border-emerald-700/60 dark:text-emerald-300"
      : mkt.state === "PRE_OPEN"
        ? "bg-amber-50 border-amber-200 text-amber-800 dark:bg-amber-950/60 dark:border-amber-700/60 dark:text-amber-300"
        : mkt.after_hours_override
          ? "bg-sky-50 border-sky-200 text-sky-800 dark:bg-sky-950/60 dark:border-sky-700/60 dark:text-sky-300"
          : "bg-rose-50 border-rose-200 text-rose-800 dark:bg-rose-950/60 dark:border-rose-700/60 dark:text-rose-300";
  const mktLabel = !mkt
    ? "MARKET STATUS"
    : mkt.is_open
      ? `MARKET OPEN${mktCountdown ? ` · Closes ${mktCountdown}` : ""}`
      : mkt.state === "PRE_OPEN"
        ? `PRE-OPEN${mktCountdown ? ` · Opens ${mktCountdown}` : ""}`
        : mkt.after_hours_override
          ? "MARKET CLOSED · OVERRIDE"
          : `${mkt.state === "WEEKEND" ? "WEEKEND CLOSED" : mkt.state === "HOLIDAY" ? "HOLIDAY CLOSED" : "MARKET CLOSED"}${mktCountdown ? ` · Opens ${mktCountdown}` : ""}`;
  const mktTitle = mkt
    ? `${mkt.reason} | Paused services: ${mkt.paused_services.length > 0 ? mkt.paused_services.join(", ") : "None"} | Next Open: ${mkt.next_open_ist}`
    : "Loading NSE session status";

  return (
    <div className="min-h-screen bg-terminal-bg text-terminal-text flex flex-col">
      {/* Top Status Bar */}
      <header className="h-12 border-b border-terminal-border bg-terminal-panel/95 backdrop-blur px-3 flex items-center justify-between gap-2 sticky top-0 z-40 shadow-panel">
        <div className="flex items-center gap-2.5 min-w-0">
          <button
            type="button"
            onClick={() => setSidebarOpen((v) => !v)}
            className="lg:hidden p-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel text-terminal-secondary hover:bg-terminal-surface hover:text-terminal-text transition-colors"
            aria-label="Toggle navigation"
            aria-expanded={sidebarOpen}
          >
            {sidebarOpen ? (
              <X className="w-4 h-4" aria-hidden="true" />
            ) : (
              <Menu className="w-4 h-4" aria-hidden="true" />
            )}
          </button>
          <Link
            href="/dashboard"
            className="flex items-center gap-2 font-bold tracking-tight text-xs sm:text-sm text-terminal-text truncate"
          >
            <span
              className={`w-2 h-2 rounded-full ring-2 shrink-0 ${mkt?.is_open
                  ? "bg-emerald-600 ring-emerald-100 dark:ring-emerald-500/25"
                  : mkt?.state === "PRE_OPEN"
                    ? "bg-amber-500 ring-amber-100 dark:ring-amber-500/25"
                    : "bg-rose-500 ring-rose-100 dark:ring-rose-500/25"
                }`}
              aria-hidden="true"
            />
            <span className="truncate">AI OPTIONS INTELLIGENCE</span>
          </Link>
          <ModeBadge mode={mode} className="hidden sm:inline-flex" />
          <ProvenanceBadge label={provenanceLabel} className="hidden md:inline-flex" />
          <Link
            href="/system"
            title={mktTitle}
            className={`inline-flex items-center gap-1.5 px-2 py-0.5 rounded border text-[10px] font-mono font-semibold whitespace-nowrap transition-opacity hover:opacity-90 ${mktToneClass}`}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${mkt?.is_open ? "bg-emerald-500 animate-pulse" : mkt?.state === "PRE_OPEN" ? "bg-amber-500" : "bg-rose-500"
                }`}
              aria-hidden="true"
            />
            <span>{mktLabel}</span>
          </Link>
        </div>

        <div className="flex items-center gap-2 sm:gap-3 text-xs font-mono shrink-0">
          <span className="hidden xl:inline text-terminal-muted tabular-nums">{istClock}</span>
          <button
            type="button"
            onClick={toggleTheme}
            aria-label="Toggle theme"
            title={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}
            className="p-1.5 rounded-md border border-terminal-border bg-terminal-surface/60 hover:bg-terminal-surface text-terminal-secondary transition-colors"
          >
            {theme === "dark" ? (
              <Sun className="w-3.5 h-3.5 text-amber-400" aria-hidden="true" />
            ) : (
              <Moon className="w-3.5 h-3.5" aria-hidden="true" />
            )}
          </button>
          <button
            type="button"
            onClick={toggleSound}
            aria-label="Toggle alert sound"
            title={soundMuted ? "Unmute live trade alert sounds" : "Mute live trade alert sounds"}
            className="p-1.5 rounded-md border border-terminal-border bg-terminal-surface/60 hover:bg-terminal-surface text-terminal-secondary transition-colors"
          >
            {soundMuted ? (
              <VolumeX className="w-3.5 h-3.5 text-terminal-muted" aria-hidden="true" />
            ) : (
              <Volume2 className="w-3.5 h-3.5 text-sky-600 dark:text-sky-400" aria-hidden="true" />
            )}
          </button>
          <span
            className={`hidden md:inline-flex items-center px-2 py-0.5 rounded border font-medium ${health?.live_execution_enabled
                ? "bg-amber-50 border-amber-200 text-amber-800"
                : "bg-emerald-50 border-emerald-200 text-emerald-800"
              }`}
          >
            LIVE EXEC: {health?.live_execution_enabled ? "ENABLED" : "LOCKED"}
          </span>
          <Link
            href="/risk"
            className="inline-flex items-center gap-1 px-2.5 py-1 rounded-md bg-rose-50 border border-rose-200 text-rose-700 font-semibold hover:bg-rose-100 transition-colors"
            title="Emergency Risk Center & Kill Switch"
          >
            <AlertOctagon className="w-3.5 h-3.5" aria-hidden="true" />
            <span className="hidden sm:inline">KILL SWITCH</span>
          </Link>
          {user ? (
            <div
              ref={notifMenuRef}
              className="flex items-center gap-1.5 pl-2 border-l border-terminal-border relative"
            >
              <button
                type="button"
                onClick={() => {
                  const next = !notifOpen;
                  setNotifOpen(next);
                  if (next && getStoredAccessToken()) {
                    apiRequest<InAppNotification[]>("/notifications?limit=25")
                      .then(setNotifications)
                      .catch(() => { });
                  }
                }}
                aria-label="Toggle notifications"
                aria-expanded={notifOpen}
                aria-controls="notifications-popover"
                className="relative p-1.5 rounded-md border border-transparent hover:border-terminal-border hover:bg-terminal-surface text-terminal-secondary transition-colors"
              >
                <Bell className="w-3.5 h-3.5" aria-hidden="true" />
                {notifications.some((n) => !n.is_read) && (
                  <span className="absolute -top-0.5 -right-0.5 min-w-[14px] h-[14px] px-1 rounded-full bg-rose-600 text-white text-[9px] font-bold flex items-center justify-center tabular-nums">
                    {notifications.filter((n) => !n.is_read).length}
                  </span>
                )}
              </button>
              {notifOpen && (
                <div
                  id="notifications-popover"
                  role="region"
                  aria-label="Alerts and Trade Suggestions"
                  className="absolute right-0 top-9 w-96 max-w-[calc(100vw-2rem)] max-h-[28rem] overflow-y-auto rounded-lg border border-terminal-border bg-terminal-panel shadow-panel-md p-3 z-50 space-y-2 font-sans"
                >
                  <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-terminal-border pb-2">
                    <span className="text-xs font-semibold text-terminal-text">
                      Alerts &amp; Trade Suggestions
                    </span>
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        disabled={scanningNotifs}
                        onClick={scanTradeSuggestionsNow}
                        className="text-[10px] font-mono font-semibold px-1.5 py-0.5 rounded border border-sky-200 bg-sky-50 hover:bg-sky-100 text-sky-800 disabled:opacity-60"
                      >
                        {scanningNotifs ? "Scanning..." : "Scan Now"}
                      </button>
                      {notifications.some((n) => !n.is_read) && (
                        <button
                          type="button"
                          onClick={markAllNotificationsRead}
                          className="text-[10px] font-mono text-sky-700 hover:underline"
                        >
                          Mark all read
                        </button>
                      )}
                      <button
                        type="button"
                        onClick={() => setNotifOpen(false)}
                        className="text-[11px] text-terminal-muted hover:text-terminal-text ml-1"
                      >
                        Close
                      </button>
                    </div>
                  </div>
                  {desktopAlertsStatus !== "granted" && desktopAlertsStatus !== "unsupported" && (
                    <div className="flex items-center justify-between gap-2 rounded-md border border-amber-200 bg-amber-50/80 px-2.5 py-1.5 text-[11px]">
                      <span className="text-amber-900">Enable desktop push popups for setups</span>
                      <button
                        type="button"
                        onClick={() => void enableDesktopAlerts()}
                        className="px-2 py-0.5 rounded bg-amber-700 hover:bg-amber-800 text-white font-semibold shrink-0"
                      >
                        Allow
                      </button>
                    </div>
                  )}
                  {notifications.length === 0 ? (
                    <div className="text-xs text-terminal-muted py-4 text-center">
                      No notifications yet. Click Scan Now or run AI Scanner.
                    </div>
                  ) : (
                    notifications.map((n) => (
                      <div
                        key={n.id}
                        className={`rounded-md border p-2.5 text-xs space-y-1 transition-colors hover:border-sky-400 ${n.is_read
                            ? "border-terminal-border bg-terminal-bg text-terminal-muted"
                            : "border-sky-200 bg-sky-50/70 text-terminal-text"
                          }`}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <button
                            type="button"
                            onClick={() => openNotification(n)}
                            className="flex-1 text-left space-y-1"
                          >
                            <div className="font-semibold leading-snug">{n.title}</div>
                            <div className="text-[11px] leading-snug text-terminal-secondary">
                              {n.message}
                            </div>
                          </button>
                          {!n.is_read && (
                            <button
                              type="button"
                              onClick={() => void markNotificationRead(n.id)}
                              className="text-[10px] font-mono text-sky-700 hover:underline shrink-0"
                            >
                              Mark read
                            </button>
                          )}
                        </div>
                        <button
                          type="button"
                          onClick={() => openNotification(n)}
                          className="w-full flex items-center justify-between text-[10px] font-mono text-terminal-muted pt-0.5"
                        >
                          <span className="tabular-nums">
                            {n.event_type} ·{" "}
                            {new Intl.DateTimeFormat("en-IN", {
                              timeZone: "Asia/Kolkata",
                              hour: "2-digit",
                              minute: "2-digit",
                              hour12: false,
                            }).format(new Date(n.sent_at))}{" "}
                            IST
                          </span>
                          <span className="text-sky-700 hover:underline font-semibold">Open →</span>
                        </button>
                      </div>
                    ))
                  )}
                </div>
              )}
              <span className="hidden sm:inline-flex items-center px-2 py-0.5 rounded bg-terminal-surface text-terminal-secondary border border-terminal-border">
                {user.username} ({user.role})
              </span>
              <button
                type="button"
                onClick={handleLogout}
                className="p-1.5 rounded-md border border-transparent hover:border-terminal-border hover:bg-terminal-surface text-terminal-muted hover:text-terminal-text transition-colors"
                title="Logout"
                aria-label="Logout"
              >
                <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
              </button>
            </div>
          ) : authVerifying ? (
            <span className="px-2.5 py-1 rounded-md border border-terminal-border bg-terminal-surface text-terminal-muted font-mono text-[11px]">
              Session…
            </span>
          ) : (
            <Link
              href={pathname && pathname !== "/login" ? `/login?next=${encodeURIComponent(pathname)}` : "/login"}
              className="px-2.5 py-1 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-sans font-semibold transition-colors"
            >
              Sign In
            </Link>
          )}
        </div>
      </header>

      <div className="flex flex-1 min-h-0 relative">
        {sidebarOpen && (
          <button
            type="button"
            aria-label="Close navigation"
            className="fixed inset-0 top-12 z-20 bg-slate-900/40 backdrop-blur-[1px] lg:hidden cursor-default"
            onClick={() => setSidebarOpen(false)}
          />
        )}

        {/* Sidebar */}
        <aside
          aria-label="Terminal Navigation"
          className={`${sidebarOpen ? "fixed inset-y-12 left-0 z-30 block shadow-panel-md" : "hidden"
            } lg:block lg:sticky lg:top-12 lg:h-[calc(100vh-3rem)] w-56 shrink-0 border-r border-terminal-border bg-terminal-panel overflow-y-auto`}
        >
          <nav className="p-2.5 space-y-4">
            {NAV_GROUPS.map((group) => (
              <div key={group.title}>
                <div className="px-2.5 pb-1 text-[10px] font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                  {group.title}
                </div>
                <div className="space-y-0.5">
                  {group.items.map((item) => {
                    const Icon = item.icon;
                    const isActive = pathname === item.href;
                    return (
                      <Link
                        key={item.href}
                        href={item.href}
                        onClick={() => setSidebarOpen(false)}
                        aria-current={isActive ? "page" : undefined}
                        className={`flex items-center gap-2.5 px-2.5 py-1.5 rounded-md text-xs transition-colors motion-reduce:transition-none ${isActive
                            ? "bg-sky-50 text-sky-800 font-semibold border border-sky-200 border-l-2 border-l-sky-600 shadow-panel"
                            : "text-terminal-secondary font-medium border border-transparent hover:text-terminal-text hover:bg-terminal-surface"
                          }`}
                      >
                        <Icon
                          className={`w-3.5 h-3.5 shrink-0 ${isActive ? "text-sky-700" : "text-terminal-muted"
                            }`}
                          aria-hidden="true"
                        />
                        <span>{item.label}</span>
                      </Link>
                    );
                  })}
                </div>
              </div>
            ))}
          </nav>
        </aside>

        {/* Main Workspace */}
        <main className="flex-1 min-w-0 p-4 md:p-5 overflow-y-auto">
          <div className="max-w-[1600px] mx-auto">{children}</div>
        </main>
      </div>
    </div>
  );
}
