"use client";

import React, {
  memo,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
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
  Rows2,
  Rows3,
  Radio,
  Radar,
  Search,
  Settings,
  ShieldAlert,
  ShieldCheck,
  Sun,
  Table2,
  Target,
  TrendingUp,
  Volume2,
  Waves,
  Gauge,
  VolumeX,
  X,
} from "lucide-react";
import {
  ApiError,
  apiRequest,
  clearStoredTokens,
  describeApiError,
  getAccessTokenExpiryMs,
  getCachedUserProfile,
  getStoredAccessToken,
  refreshAccessToken,
  setCachedUserProfile,
  subscribeAuthChanges,
  subscribeSessionExpired,
} from "@/lib/api";
import { usePolling, useNow } from "@/lib/polling";
import { useLiveStream, type LiveStreamMessage } from "@/hooks/useLiveStream";
import { ModeBadge } from "@/components/common/ProvenanceBadge";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { Button, PanelError, StaleChip, StatusPill, IconButton, Backdrop } from "@/components/common/ui";
import { KillSwitchContext, useTerminal, type KillSwitchState } from "@/components/common/TerminalProvider";
import type { MarketSessionStatus, SystemHealth, TradingMode, UserProfile } from "@/types/trading";
import { RiskStatusSchema, apiRequestParsed } from "@/lib/schemas";

/* Kill-switch state (H2): the context + useKillSwitch hook live in
   TerminalProvider; AppShell owns the /risk/status polling that fills it.
   Re-exported here so both import paths work. */
export { useKillSwitch } from "@/components/common/TerminalProvider";
export type { KillSwitchState } from "@/components/common/TerminalProvider";

interface RiskStatusResponse {
  kill_switch_active: boolean;
  profile_tier?: string;
  open_positions: number;
  max_simultaneous_positions: number;
  daily_lockout_triggered: boolean;
  weekly_lockout_triggered: boolean;
  drawdown_ladder?: { trading_halted?: boolean };
}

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

// Canonical labels aligned to each page's H1 (M2).
const NAV_GROUPS: NavGroup[] = [
  {
    title: "Markets",
    items: [
      { href: "/dashboard", label: "Overview Terminal", icon: LayoutDashboard },
      { href: "/market", label: "Live Market & Charts", icon: LineChart },
      { href: "/watchlist", label: "Eligible F&O Watchlist", icon: Radio },
      { href: "/option-chain", label: "Options Chain & Greeks", icon: Table2 },
      { href: "/gex", label: "GEX Visualizer", icon: Waves },
    ],
  },
  {
    title: "Intelligence",
    items: [
      { href: "/ai-scanner", label: "AI Market Scanner", icon: Radar },
      { href: "/strategy-lab", label: "Strategy Lab", icon: FlaskConical },
      { href: "/strategy-generator", label: "POP Strategy Generator", icon: Target },
      { href: "/shadow-evidence", label: "Shadow Evidence", icon: ShieldCheck },
      { href: "/regime-lab", label: "Regime Lab", icon: Gauge },
      { href: "/agents", label: "AI Agent Command", icon: Bot },
    ],
  },
  {
    title: "Execution",
    items: [
      { href: "/equity-delivery", label: "Equity Delivery (CNC)", icon: TrendingUp },
      { href: "/approvals", label: "Trade Approvals", icon: CheckSquare },
      { href: "/positions", label: "Open Positions", icon: Briefcase },
      { href: "/orders", label: "Order Book", icon: ListOrdered },
      { href: "/paper-trading", label: "Paper Trading", icon: Activity },
      { href: "/portfolio", label: "Portfolio Greeks & Heat Map", icon: Flame },
      { href: "/backtesting", label: "Backtesting Lab", icon: BarChart3 },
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

const ALL_NAV_ITEMS: NavItem[] = NAV_GROUPS.flatMap((g) => g.items);

/** Prefix-aware active matching (M1): /positions/123 still highlights Positions. */
function isNavActive(pathname: string | null, href: string): boolean {
  if (!pathname) return false;
  return pathname === href || pathname.startsWith(`${href}/`);
}

/** Trap Tab inside a container while active; Escape closes. Returns focus on close. */
function useFocusTrap(
  containerRef: React.RefObject<HTMLElement | null>,
  active: boolean,
  onEscape: () => void
) {
  const returnFocusRef = useRef<HTMLElement | null>(null);
  useEffect(() => {
    if (!active) return;
    returnFocusRef.current = document.activeElement as HTMLElement | null;
    const container = containerRef.current;
    const focusables = () =>
      container
        ? Array.from(
            container.querySelectorAll<HTMLElement>(
              'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
            )
          )
        : [];
    const first = focusables()[0];
    first?.focus();

    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        onEscape();
        return;
      }
      if (e.key !== "Tab") return;
      const items = focusables();
      if (items.length === 0) return;
      const firstEl = items[0];
      const lastEl = items[items.length - 1];
      if (e.shiftKey && document.activeElement === firstEl) {
        e.preventDefault();
        lastEl.focus();
      } else if (!e.shiftKey && document.activeElement === lastEl) {
        e.preventDefault();
        firstEl.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      window.removeEventListener("keydown", onKeyDown);
      returnFocusRef.current?.focus?.();
    };
  }, [active, containerRef, onEscape]);
}

/** Isolated 1s IST clock leaf (H39) — only this node re-renders per second. */
const IstClock = memo(function IstClock({ className = "" }: { className?: string }) {
  const now = useNow(1000);
  if (now === null) {
    return (
      <span className={`tabular-nums ${className}`} aria-label="Current time loading">
        --:--:-- IST
      </span>
    );
  }
  const formatted = new Intl.DateTimeFormat("en-IN", {
    timeZone: "Asia/Kolkata",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  }).format(new Date(now));
  return (
    <span className={`tabular-nums ${className}`} aria-label={`Current time ${formatted} IST`}>
      {formatted} IST
    </span>
  );
});

/** Market-session pill with its own countdown leaf (H39). */
const MarketPill = memo(function MarketPill({
  mkt,
  healthKnown,
}: {
  mkt: MarketSessionStatus | undefined;
  healthKnown: boolean;
}) {
  const now = useNow(1000);
  const formatRemaining = (targetIso?: string | null): string => {
    if (!targetIso || now === null) return "";
    const diffSec = Math.max(0, Math.floor((new Date(targetIso).getTime() - now) / 1000));
    if (!Number.isFinite(diffSec) || diffSec <= 0) return "";
    const hrs = Math.floor(diffSec / 3600);
    const mins = Math.floor((diffSec % 3600) / 60);
    const secs = diffSec % 60;
    if (hrs > 0) return `${hrs}h ${String(mins).padStart(2, "0")}m`;
    return `${mins}m ${String(secs).padStart(2, "0")}s`;
  };
  const countdown = mkt
    ? mkt.is_open
      ? formatRemaining(mkt.next_close_ist)
      : formatRemaining(mkt.next_open_ist)
    : "";
  const toneClass = !mkt
    ? "bg-warn-bg border-warn-border text-warn"
    : mkt.is_open
      ? "bg-profit-bg border-profit-border text-profit"
      : mkt.state === "PRE_OPEN"
        ? "bg-warn-bg border-warn-border text-warn"
        : mkt.after_hours_override
          ? "bg-info-bg border-info-border text-info"
          : "bg-loss-bg border-loss-border text-loss";
  const label = !mkt
    ? healthKnown
      ? "MARKET STATUS UNKNOWN"
      : "MARKET STATUS…"
    : mkt.is_open
      ? `MARKET OPEN${countdown ? ` · Closes ${countdown}` : ""}`
      : mkt.state === "PRE_OPEN"
        ? `PRE-OPEN${countdown ? ` · Opens ${countdown}` : ""}`
        : mkt.after_hours_override
          ? "MARKET CLOSED · OVERRIDE"
          : `${mkt.state === "WEEKEND" ? "WEEKEND CLOSED" : mkt.state === "HOLIDAY" ? "HOLIDAY CLOSED" : "MARKET CLOSED"}${countdown ? ` · Opens ${countdown}` : ""}`;
  const title = mkt
    ? `${mkt.reason} | Paused services: ${mkt.paused_services.length > 0 ? mkt.paused_services.join(", ") : "None"} | Next Open: ${mkt.next_open_ist}`
    : "Market session status has not loaded yet";
  return (
    <Link
      href="/system"
      title={title}
      aria-label={label}
      className={`inline-flex items-center gap-1.5 px-2 min-h-[32px] rounded border text-data font-mono font-semibold whitespace-nowrap transition-opacity hover:opacity-90 min-w-0 ${toneClass}`}
    >
      <span
        className={`w-1.5 h-1.5 rounded-full shrink-0 ${
          mkt?.is_open ? "bg-profit-solid animate-pulse motion-reduce:animate-none" : mkt?.state === "PRE_OPEN" ? "bg-warn-solid" : "bg-loss-solid"
        }`}
        aria-hidden="true"
      />
      <span className="truncate">{label}</span>
    </Link>
  );
});

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [healthUpdatedAt, setHealthUpdatedAt] = useState<number | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [authVerifying, setAuthVerifying] = useState(false);
  const [notifOpen, setNotifOpen] = useState(false);
  const [notifications, setNotifications] = useState<InAppNotification[]>([]);
  const [notifError, setNotifError] = useState<string | null>(null);
  const [scanningNotifs, setScanningNotifs] = useState(false);
  const [killSheetOpen, setKillSheetOpen] = useState(false);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [sessionState, setSessionState] = useState<"ok" | "expiring" | "expired">("ok");
  const [sessionBusy, setSessionBusy] = useState(false);
  const lastAlertIdRef = useRef<string | null>(null);
  const notifMenuRef = useRef<HTMLDivElement | null>(null);
  const bellRef = useRef<HTMLButtonElement | null>(null);
  const hamburgerRef = useRef<HTMLButtonElement | null>(null);
  const drawerRef = useRef<HTMLElement | null>(null);
  const wasSignedInRef = useRef(false);
  const {
    theme,
    toggleTheme,
    density,
    toggleDensity,
    soundMuted,
    toggleSound,
    desktopAlertsStatus,
    enableDesktopAlerts,
    pushLiveAlert,
  } = useTerminal();

  /* ---------------- Kill-switch state (H1/H2) ---------------- */
  const [killStatus, setKillStatus] = useState<{
    active: boolean | null;
    dailyLockout: boolean;
    weeklyLockout: boolean;
    drawdownHalted: boolean;
    openPositions: number | null;
    maxPositions: number | null;
    profileTier: string | null;
    updatedAt: number | null;
    error: string | null;
  }>({
    active: null,
    dailyLockout: false,
    weeklyLockout: false,
    drawdownHalted: false,
    openPositions: null,
    maxPositions: null,
    profileTier: null,
    updatedAt: null,
    error: null,
  });

  const refreshKillStatus = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      // Schema-validated: a missing/mistyped kill_switch_active must
      // surface as an error (state stays unknown), never as "inactive".
      const res = await apiRequestParsed<RiskStatusResponse>("/risk/status", RiskStatusSchema);
      setKillStatus({
        active: res.kill_switch_active,
        dailyLockout: res.daily_lockout_triggered,
        weeklyLockout: res.weekly_lockout_triggered,
        drawdownHalted: Boolean(res.drawdown_ladder?.trading_halted),
        openPositions: typeof res.open_positions === "number" ? res.open_positions : null,
        maxPositions:
          typeof res.max_simultaneous_positions === "number" ? res.max_simultaneous_positions : null,
        profileTier: typeof res.profile_tier === "string" ? res.profile_tier : null,
        updatedAt: Date.now(),
        error: null,
      });
    } catch (err) {
      if (err instanceof ApiError && err.code === "ABORTED") return;
      setKillStatus((prev) => ({
        ...prev,
        error: describeApiError(err, "Kill-switch status could not be refreshed.").message,
      }));
    }
  }, []);

  usePolling(refreshKillStatus, 15_000, { enabled: Boolean(user) });

  const killSwitchValue = useMemo<KillSwitchState>(
    () => ({ ...killStatus, refresh: refreshKillStatus }),
    [killStatus, refreshKillStatus]
  );

  /* ---------------- Health + auth: once per session (H40) ---------------- */
  const fetchHealth = useCallback(async () => {
    try {
      const res = await apiRequest<SystemHealth>("/system/health");
      if (
        typeof res?.trading_mode !== "string" ||
        !res.trading_mode ||
        typeof res?.live_execution_enabled !== "boolean"
      ) {
        if (!getStoredAccessToken() && res?.status === "ok") {
          setHealthError(null);
          return;
        }
        setHealthError("System health returned an unexpected shape — mode shown may be stale.");
        return;
      }
      setHealth(res);
      setHealthUpdatedAt(Date.now());
      setHealthError(null);
    } catch (err) {
      if (err instanceof ApiError && err.code === "ABORTED") return;
      setHealthError(describeApiError(err, "System health could not be loaded.").message);
    }
  }, []);

  // Health is reference data (D3 polling diet); the 10s kill-switch poll above stays.
  usePolling(fetchHealth, 60_000);

  const fetchNotifications = useCallback(async () => {
    if (!getStoredAccessToken()) return;
    try {
      const rows = await apiRequest<InAppNotification[]>("/notifications?limit=25");
      setNotifications(rows);
      setNotifError(null);
    } catch (err) {
      if (err instanceof ApiError && err.code === "ABORTED") return;
      setNotifError(describeApiError(err, "Notifications could not be loaded.").message);
    }
  }, []);

  useEffect(() => {
    let active = true;
    const syncAuth = () => {
      if (!active) return;
      const token = getStoredAccessToken();
      if (!token) {
        setUser(null);
        setAuthVerifying(false);
        if (wasSignedInRef.current) setSessionState("expired");
        return;
      }
      const cached = getCachedUserProfile<UserProfile>();
      if (cached) {
        setUser(cached);
        wasSignedInRef.current = true;
        setAuthVerifying(false);
      } else {
        setAuthVerifying(true);
      }
      const requestToken = token;
      apiRequest<UserProfile>("/auth/me")
        .then((u) => {
          if (!active) return;
          // A logout (or account switch) in another tab may have
          // replaced the token while this request was in flight; a
          // late response must not resurrect the old session (M10).
          if (getStoredAccessToken() !== requestToken) return;
          setCachedUserProfile(u);
          setUser(u);
          wasSignedInRef.current = true;
          setSessionState("ok");
        })
        .catch((err) => {
          if (!active || (err instanceof ApiError && err.code === "ABORTED")) return;
          if (getStoredAccessToken() !== requestToken) return;
          if (!getStoredAccessToken() || (err instanceof ApiError && err.status === 401)) {
            setUser(null);
          }
        })
        .finally(() => {
          if (active && getStoredAccessToken() === requestToken) setAuthVerifying(false);
        });
      void fetchNotifications();
    };

    syncAuth();
    const unsub = subscribeAuthChanges(syncAuth);
    const unsubExpired = subscribeSessionExpired(() => {
      if (active && wasSignedInRef.current) setSessionState("expired");
    });
    return () => {
      active = false;
      unsub();
      unsubExpired();
    };
  }, [fetchNotifications]);

  /* ---------------- Session-expiry warning (M32) ---------------- */
  const checkSessionExpiry = useCallback(() => {
    if (!getStoredAccessToken()) return;
    const expiry = getAccessTokenExpiryMs();
    if (expiry === null) return;
    const remaining = expiry - Date.now();
    if (remaining <= 0) {
      setSessionState("expired");
    } else if (remaining < 5 * 60_000) {
      setSessionState((prev) => (prev === "expired" ? prev : "expiring"));
    } else {
      setSessionState((prev) => (prev === "expiring" ? "ok" : prev));
    }
  }, []);

  usePolling(checkSessionExpiry, 20_000, { enabled: Boolean(user) });

  async function handleStaySignedIn() {
    setSessionBusy(true);
    try {
      const refreshed = await refreshAccessToken();
      if (refreshed) {
        setSessionState("ok");
      } else {
        setSessionState("expired");
      }
    } finally {
      setSessionBusy(false);
    }
  }

  /* ---------------- Live stream (shared socket) ---------------- */
  const notifChannels = user ? ["system:health", `user:${user.id}:notifications`] : ["system:health"];

  const handleStreamMessage = useCallback(
    (msg: LiveStreamMessage) => {
      if (msg.channel === "system:health" && msg.event_type === "MODE_CHANGED") {
        const p = msg.payload;
        setHealth((prev) =>
          prev
            ? {
                ...prev,
                trading_mode: (p.trading_mode ?? prev.trading_mode) as SystemHealth["trading_mode"],
                live_execution_enabled: Boolean(p.live_execution_enabled ?? prev.live_execution_enabled),
              }
            : prev
        );
        setHealthUpdatedAt(Date.now());
        return;
      }
      if (msg.channel === "system:health" && msg.event_type === "MARKET_SESSION_CHANGED") {
        const mktPayload = msg.payload as unknown as MarketSessionStatus;
        setHealth((prev) => (prev ? { ...prev, market_session: mktPayload } : prev));
        setHealthUpdatedAt(Date.now());
        return;
      }
      if (msg.event_type === "KILL_SWITCH" || msg.event_type === "KILL_SWITCH_ACTIVATED") {
        void refreshKillStatus();
      }
      if (msg.event_type !== "NOTIFICATION") return;
      const p = msg.payload;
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
    },
    [pushLiveAlert, refreshKillStatus]
  );

  useLiveStream(notifChannels, { onMessage: handleStreamMessage });

  async function markNotificationRead(id: string) {
    setNotifications((prev) => prev.map((n) => (n.id === id ? { ...n, is_read: true } : n)));
    try {
      await apiRequest(`/notifications/${id}/read`, { method: "POST" });
    } catch (err) {
      setNotifError(describeApiError(err, "Could not mark the notification as read.").message);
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
      setNotifError(null);
    } catch (err) {
      setNotifError(describeApiError(err, "Could not mark all notifications as read.").message);
    }
  }

  async function scanTradeSuggestionsNow() {
    setScanningNotifs(true);
    setNotifError(null);
    try {
      const res = await apiRequest<{ notifications_emitted: number }>("/notifications/scan-now", {
        method: "POST",
      });
      await fetchNotifications();
      if (res.notifications_emitted === 0) {
        pushLiveAlert({
          title: "Watchlist Scan Complete",
          body: "No new qualifying setups above alert threshold yet.",
          severity: "INFO",
          event_type: "SCAN_INFO",
        });
      }
    } catch (err) {
      setNotifError(describeApiError(err, "The watchlist scan failed.").message);
    } finally {
      setScanningNotifs(false);
    }
  }

  /* ---------------- Focus management (M34/M35) ---------------- */
  const closeSidebar = useCallback(() => setSidebarOpen(false), []);
  useFocusTrap(drawerRef, sidebarOpen, closeSidebar);
  const closeNotifications = useCallback(() => setNotifOpen(false), []);
  useFocusTrap(notifMenuRef, notifOpen, closeNotifications);

  useEffect(() => {
    if (!notifOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (notifMenuRef.current && !notifMenuRef.current.contains(e.target as Node)) {
        setNotifOpen(false);
      }
    };
    window.addEventListener("mousedown", onPointerDown);
    return () => window.removeEventListener("mousedown", onPointerDown);
  }, [notifOpen]);

  /* ---------------- Command palette (M5) ---------------- */
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        setPaletteOpen((v) => !v);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, []);

  async function handleLogout() {
    try {
      await apiRequest("/auth/logout", { method: "POST" });
    } catch {
      // Local session is cleared regardless; logout must not strand the user.
    } finally {
      wasSignedInRef.current = false;
      clearStoredTokens();
      router.push("/login");
    }
  }

  // Mode is honest: UNKNOWN until health arrives — never default to PAPER (C12/C13).
  const mode: TradingMode | "UNKNOWN" = health?.trading_mode ?? "UNKNOWN";
  const liveEnabled = health?.live_execution_enabled === true;
  const mkt = health?.market_session;
  const unreadCount = notifications.filter((n) => !n.is_read).length;
  const approvalsPending = notifications.filter(
    (n) => !n.is_read && n.event_type === "TRADE_APPROVAL_PENDING"
  ).length;
  const killActive = killStatus.active === true;
  const anyHalt = killActive || killStatus.dailyLockout || killStatus.weeklyLockout || killStatus.drawdownHalted;
  const signInHref =
    pathname && pathname !== "/login" ? `/login?next=${encodeURIComponent(pathname)}` : "/login";

  const liveExecPill = (
    <span
      className={`inline-flex items-center px-2 min-h-[32px] rounded border font-medium text-data shrink-0 ${
        !health
          ? "bg-warn-bg border-warn-border text-warn"
          : liveEnabled
            ? "bg-live-bg border-live-border text-live font-bold"
            : "bg-profit-bg border-profit-border text-profit"
      }`}
      title={
        !health
          ? "Live-execution state could not be confirmed yet"
          : liveEnabled
            ? "Live execution is enabled: approved trades place real broker orders"
            : "Live execution is locked: no real orders can be placed"
      }
    >
      LIVE EXEC: {!health ? "UNKNOWN" : liveEnabled ? "ENABLED" : "LOCKED"}
    </span>
  );

  // Active risk-tier badge (A6): visible on every page; honest "TIER …"
  // until /risk/status answers — never assume STANDARD.
  const tierPill = user ? (
    <span
      className="inline-flex items-center px-2 min-h-[32px] rounded border border-terminal-border bg-terminal-surface/60 text-terminal-secondary font-medium text-data shrink-0"
      title={
        killStatus.profileTier === "SMALL_ACCOUNT"
          ? "Small-account risk tier: 2% per trade, 100-pt wing cap, tighter stops (change in Risk Center)"
          : killStatus.profileTier === "STANDARD"
            ? "Standard risk tier: 0.5% per trade (change in Risk Center)"
            : "Risk tier could not be confirmed yet"
      }
    >
      TIER:{" "}
      {killStatus.profileTier === "SMALL_ACCOUNT"
        ? "SMALL ACCOUNT"
        : killStatus.profileTier === "STANDARD"
          ? "STANDARD"
          : "…"}
    </span>
  ) : null;

  const killButton = (
    <Button
      variant={killActive ? "live" : "danger-outline"}
      className="shrink-0"
      onClick={() => setKillSheetOpen(true)}
      aria-haspopup="dialog"
      title="Emergency kill switch — halt new entries and review open risk"
    >
      <AlertOctagon className="w-4 h-4" aria-hidden="true" />
      {killActive && (
        <span className="w-2 h-2 rounded-full bg-terminal-panel animate-pulse motion-reduce:animate-none" aria-hidden="true" />
      )}
      <span className="sm:hidden">{killActive ? "HALTED" : "KILL"}</span>
      <span className="hidden sm:inline">{killActive ? "KILL SWITCH ACTIVE" : "KILL SWITCH"}</span>
    </Button>
  );

  return (
    <KillSwitchContext.Provider value={killSwitchValue}>
      <div className="min-h-screen bg-terminal-bg text-terminal-text flex flex-col">
        {/* Skip link (M35) */}
        <a
          href="#main-content"
          className="sr-only focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-[80] focus:px-3 focus:py-2 focus:rounded-md focus:bg-info-solid focus:text-white focus:text-xs focus:font-semibold"
        >
          Skip to main content
        </a>

        {/* Sticky shell header + persistent safety banners */}
        <div className="sticky top-0 z-40">
          <header className="border-b border-terminal-border bg-terminal-panel/95 backdrop-blur px-3 shadow-panel">
            {/* Row 1 */}
            <div className="min-h-12 flex items-center justify-between gap-2 py-1">
              <div className="flex items-center gap-2 min-w-0">
                <IconButton label="Toggle navigation" variant="outline" ref={hamburgerRef} onClick={() => setSidebarOpen((v) => !v)} aria-expanded={sidebarOpen}>
                  {sidebarOpen ? (
                    <X className="w-4 h-4" aria-hidden="true" />
                  ) : (
                    <Menu className="w-4 h-4" aria-hidden="true" />
                  )}
                </IconButton>
                <Link
                  href="/dashboard"
                  className="flex items-center gap-2 font-bold tracking-tight text-xs sm:text-sm text-terminal-text truncate min-h-[40px]"
                >
                  <span
                    className={`w-2 h-2 rounded-full ring-2 shrink-0 ${
                      mkt?.is_open
                        ? "bg-profit-solid ring-profit-border ring-profit/25"
                        : mkt?.state === "PRE_OPEN"
                          ? "bg-warn-solid ring-warn-border ring-warn/25"
                          : "bg-loss-solid ring-loss-border ring-loss/25"
                    }`}
                    aria-hidden="true"
                  />
                  <span className="truncate hidden sm:inline">AI OPTIONS INTELLIGENCE</span>
                  <span className="sm:hidden">AIOI</span>
                </Link>
                {/* Mode visible at every viewport — never hide PAPER vs LIVE (C12). */}
                <ModeBadge mode={mode} className="shrink-0" />
                <span className="hidden sm:inline-flex min-w-0">
                  <MarketPill mkt={mkt} healthKnown={health !== null} />
                </span>
                <span className="hidden lg:inline-flex">
                  <StaleChip updatedAt={healthUpdatedAt} staleAfterMs={90_000} warnAfterMs={45_000} />
                </span>
              </div>

              <div className="flex items-center gap-1.5 sm:gap-2 text-xs font-mono shrink-0">
                <IstClock className="hidden xl:inline text-terminal-muted" />
                <Button variant="outline" className="bg-terminal-surface/60" onClick={() => setPaletteOpen(true)} title="Command palette (Ctrl/⌘ K)">
                  <Search className="w-3.5 h-3.5" aria-hidden="true" />
                  {/* Visible text first so the accessible name starts with
                      it (WCAG 2.5.3); sr-only suffix names the action. */}
                  <span className="hidden md:inline text-meta">Ctrl K</span>
                  <span className="sr-only">Open command palette</span>
                </Button>
                <IconButton label="Toggle theme" variant="outline" onClick={toggleTheme} aria-pressed={theme === "dark"} title={theme === "dark" ? "Switch to light mode" : "Switch to dark mode"}>
                  {theme === "dark" ? (
                    <Sun className="w-4 h-4 text-warn" aria-hidden="true" />
                  ) : (
                    <Moon className="w-4 h-4" aria-hidden="true" />
                  )}
                </IconButton>
                <IconButton
                  label={density === "compact" ? "Table density: compact. Switch to comfortable" : "Table density: comfortable. Switch to compact"}
                  variant="outline"
                  className="hidden sm:inline-flex"
                  onClick={toggleDensity}
                  aria-pressed={density === "compact"}
                >
                  {density === "compact" ? (
                    <Rows3 className="w-4 h-4 text-info" aria-hidden="true" />
                  ) : (
                    <Rows2 className="w-4 h-4" aria-hidden="true" />
                  )}
                </IconButton>
                <IconButton label={soundMuted ? "Unmute alert sound" : "Mute alert sound"} variant="outline" onClick={toggleSound} aria-pressed={soundMuted}>
                  {soundMuted ? (
                    <VolumeX className="w-4 h-4 text-terminal-muted" aria-hidden="true" />
                  ) : (
                    <Volume2 className="w-4 h-4 text-info" aria-hidden="true" />
                  )}
                </IconButton>
                <span className="hidden sm:inline-flex">{liveExecPill}</span>
                <span className="hidden sm:inline-flex">{tierPill}</span>
                {killButton}
                {user ? (
                  <div className="flex items-center gap-1 pl-2 border-l border-terminal-border relative">
                    <div ref={notifMenuRef} className="relative">
                      <IconButton label={`Notifications${unreadCount > 0 ? `, ${unreadCount} unread` : ""}`} variant="outline" className="relative" ref={bellRef} onClick={() => {
                          const next = !notifOpen;
                          setNotifOpen(next);
                          if (next) void fetchNotifications();
                        }} aria-expanded={notifOpen} aria-haspopup="dialog" aria-controls="notifications-popover">
                        <Bell className="w-4 h-4" aria-hidden="true" />
                        {unreadCount > 0 && (
                          <span className="absolute -top-0.5 -right-0.5 min-w-[16px] h-[16px] px-1 rounded-full bg-loss-solid text-white text-meta font-bold flex items-center justify-center tabular-nums">
                            {unreadCount}
                          </span>
                        )}
                      </IconButton>
                      {notifOpen && (
                        <div
                          id="notifications-popover"
                          role="dialog"
                          aria-label="Alerts and trade suggestions"
                          className="absolute right-0 top-[44px] w-96 max-w-[calc(100vw-2rem)] max-h-[28rem] overflow-y-auto rounded-lg border border-terminal-border bg-terminal-panel shadow-panel-md p-3 z-50 space-y-2 font-sans"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-terminal-border pb-2">
                            <span className="text-xs font-semibold text-terminal-text">
                              Alerts &amp; Trade Suggestions
                            </span>
                            <div className="flex items-center gap-1.5">
                              <Button variant="outline" className="text-data font-mono" disabled={scanningNotifs} onClick={scanTradeSuggestionsNow}>
                                {scanningNotifs ? "Scanning..." : "Scan Now"}
                              </Button>
                              {unreadCount > 0 && (
                                <Button variant="ghost" className="text-data font-mono" onClick={markAllNotificationsRead}>
                                  Mark all read
                                </Button>
                              )}
                              <Button variant="ghost" className="text-data" onClick={() => setNotifOpen(false)}>
                                Close
                              </Button>
                            </div>
                          </div>
                          {notifError && <PanelError message={notifError} onRetry={() => void fetchNotifications()} />}
                          {desktopAlertsStatus !== "granted" && desktopAlertsStatus !== "unsupported" && (
                            <div className="flex items-center justify-between gap-2 rounded-md border border-warn-border bg-warn-bg px-2.5 py-1.5 text-data">
                              <span className="text-warn">Enable desktop push popups for setups</span>
                              <Button variant="ghost" className="shrink-0" onClick={() => void enableDesktopAlerts()}>
                                Allow
                              </Button>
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
                                className={`rounded-md border p-2.5 text-xs space-y-1 transition-colors hover:border-info-solid ${
                                  n.is_read
                                    ? "border-terminal-border bg-terminal-bg text-terminal-muted"
                                    : "border-info-border bg-info-bg text-terminal-text"
                                }`}
                              >
                                <div className="flex items-start justify-between gap-2">
                                  <Button variant="card" className="flex-1 border-transparent shadow-none" onClick={() => openNotification(n)} aria-label={`Open: ${n.title}`}>
                                    <span className="block font-semibold leading-snug">{n.title}</span>
                                    <span className="block text-data leading-snug text-terminal-secondary">
                                      {n.message}
                                    </span>
                                    <span className="block text-meta font-mono text-terminal-muted tabular-nums">
                                      {n.event_type} ·{" "}
                                      {new Intl.DateTimeFormat("en-IN", {
                                        timeZone: "Asia/Kolkata",
                                        hour: "2-digit",
                                        minute: "2-digit",
                                        hour12: false,
                                      }).format(new Date(n.sent_at))}{" "}
                                      IST · Open →
                                    </span>
                                  </Button>
                                  {!n.is_read && (
                                    <Button variant="ghost" className="text-data font-mono shrink-0" onClick={() => void markNotificationRead(n.id)}>
                                      Mark read
                                    </Button>
                                  )}
                                </div>
                              </div>
                            ))
                          )}
                        </div>
                      )}
                    </div>
                    <span className="hidden sm:inline-flex items-center px-2 py-0.5 rounded bg-terminal-surface text-terminal-secondary border border-terminal-border">
                      {user.username} ({user.role})
                    </span>
                    <IconButton label="Logout" variant="outline" onClick={handleLogout}>
                      <LogOut className="w-4 h-4" aria-hidden="true" />
                    </IconButton>
                  </div>
                ) : authVerifying ? (
                  <span className="px-2.5 min-h-[40px] inline-flex items-center rounded-md border border-terminal-border bg-terminal-surface text-terminal-muted font-mono text-data">
                    Session…
                  </span>
                ) : (
                  <Link
                    href={signInHref}
                    className="inline-flex items-center px-3 min-h-[40px] rounded-md bg-info-solid hover:bg-info-solid-hover text-white font-sans font-semibold transition-colors"
                  >
                    Sign In
                  </Link>
                )}
              </div>
            </div>

            {/* Row 2 (mobile only, H38): market + live-exec + freshness + clock */}
            <div className="sm:hidden flex items-center gap-2 pb-2 overflow-x-auto">
              <MarketPill mkt={mkt} healthKnown={health !== null} />
              {liveExecPill}
              {tierPill}
              <StaleChip updatedAt={healthUpdatedAt} staleAfterMs={90_000} warnAfterMs={45_000} />
              <IstClock className="text-terminal-muted text-data font-mono" />
            </div>
          </header>

          {/* Full-width LIVE banner (C12) */}
          {liveEnabled && (
            <div
              role="alert"
              className="min-h-7 flex items-center justify-center gap-2 bg-loss-solid text-white text-data sm:text-xs font-bold tracking-wide px-3 py-1 text-center"
            >
              <AlertOctagon className="w-3.5 h-3.5 shrink-0" aria-hidden="true" />
              <span>LIVE — real orders can be placed</span>
            </div>
          )}

          {/* Global kill-switch / lockout banner (H2) */}
          {user && anyHalt && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1 bg-loss-solid text-white text-data sm:text-xs font-semibold px-3 py-1.5 text-center"
            >
              <span>
                {killActive
                  ? "KILL SWITCH ACTIVE — new entries are halted"
                  : "TRADING HALTED — a risk lockout is in effect"}
                {killStatus.dailyLockout ? " · Daily loss lockout" : ""}
                {killStatus.weeklyLockout ? " · Weekly loss lockout" : ""}
                {killStatus.drawdownHalted ? " · Drawdown ladder halt" : ""}
              </span>
              <Link href="/risk" className="underline underline-offset-2 font-bold">
                Open Risk Center
              </Link>
            </div>
          )}
          {user && killStatus.error && killStatus.active === null && (
            <div
              role="status"
              className="flex items-center justify-center gap-2 bg-warn-bg text-warn text-data sm:text-xs font-semibold px-3 py-1.5 text-center"
            >
              <span>Kill-switch status unknown — {killStatus.error}</span>
              <Button variant="ghost" className="underline underline-offset-2" onClick={() => void refreshKillStatus()}>
                Retry
              </Button>
            </div>
          )}

          {/* Health failure is visible, never silently defaulted (C13) */}
          {healthError && (
            <div
              role="status"
              className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1 bg-warn-bg text-warn text-data sm:text-xs font-semibold px-3 py-1.5 text-center"
            >
              <span>System health unavailable — mode and market status may be stale. {healthError}</span>
              <Button variant="ghost" className="underline underline-offset-2" onClick={() => void fetchHealth()}>
                Retry
              </Button>
            </div>
          )}

          {/* Session banners (M32) */}
          {sessionState === "expiring" && user && (
            <div
              role="status"
              className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1 bg-warn-bg text-warn text-data sm:text-xs font-semibold px-3 py-1.5 text-center"
            >
              <span>Your session expires in under 5 minutes.</span>
              <Button variant="ghost" className="underline underline-offset-2" onClick={() => void handleStaySignedIn()} disabled={sessionBusy}>
                {sessionBusy ? "Refreshing…" : "Stay signed in"}
              </Button>
            </div>
          )}
          {sessionState === "expired" && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1 bg-loss-bg text-loss text-data sm:text-xs font-semibold px-3 py-1.5 text-center"
            >
              <span>Your session has expired. Sign in again — you will return to this page.</span>
              <Link href={signInHref} className="underline underline-offset-2 font-bold">
                Sign in again
              </Link>
            </div>
          )}
        </div>

        <div className="flex flex-1 min-h-0 relative">
          {sidebarOpen && (
            <Backdrop className="fixed z-30 lg:hidden" label="Close navigation" onClick={() => setSidebarOpen(false)} />
          )}

          {/* Sidebar / mobile drawer (focus-trapped, M35) */}
          <aside
            ref={drawerRef}
            aria-label="Terminal Navigation"
            className={`${
              sidebarOpen
                ? "fixed inset-y-0 left-0 z-40 block shadow-panel-md w-72 max-w-[85vw]"
                : "hidden"
            } lg:block lg:w-56 lg:shrink-0 border-r border-terminal-border bg-terminal-panel overflow-y-auto`}
          >
            <div className="lg:hidden flex items-center justify-between px-3 py-2 border-b border-terminal-border">
              <span className="text-xs font-bold tracking-tight">AI OPTIONS INTELLIGENCE</span>
              <IconButton label="Close navigation" variant="outline" onClick={() => setSidebarOpen(false)}>
                <X className="w-4 h-4" aria-hidden="true" />
              </IconButton>
            </div>
            <nav className="p-2.5 space-y-4" aria-label="Primary">
              {NAV_GROUPS.map((group) => (
                <div key={group.title}>
                  <div className="px-2.5 pb-1 text-data font-mono font-semibold uppercase tracking-wider text-terminal-muted">
                    {group.title}
                  </div>
                  <div className="space-y-0.5">
                    {group.items.map((item) => {
                      const Icon = item.icon;
                      const isActive = isNavActive(pathname, item.href);
                      const showApprovalsBadge = item.href === "/approvals" && approvalsPending > 0;
                      return (
                        <Link
                          key={item.href}
                          href={item.href}
                          onClick={() => setSidebarOpen(false)}
                          aria-current={isActive ? "page" : undefined}
                          className={`flex items-center gap-2.5 px-2.5 min-h-[40px] rounded-md text-xs transition-colors motion-reduce:transition-none ${
                            isActive
                              ? "bg-info-bg text-info font-semibold border border-info-border border-l-2 border-l-info-solid shadow-panel"
                              : "text-terminal-secondary font-medium border border-transparent hover:text-terminal-text hover:bg-terminal-surface"
                          }`}
                        >
                          <Icon
                            className={`w-4 h-4 shrink-0 ${isActive ? "text-info" : "text-terminal-muted"}`}
                            aria-hidden="true"
                          />
                          <span className="truncate">{item.label}</span>
                          {showApprovalsBadge && (
                            <>
                              <span className="ml-auto min-w-[18px] h-[18px] px-1 rounded-full bg-loss-solid text-white text-meta font-bold flex items-center justify-center tabular-nums">
                                {approvalsPending}
                              </span>
                              {/* Name-from-content: "Trade Approvals 4 pending"
                                  keeps visible text leading the name (WCAG 2.5.3). */}
                              <span className="sr-only">pending</span>
                            </>
                          )}
                        </Link>
                      );
                    })}
                  </div>
                </div>
              ))}
            </nav>
          </aside>

          {/* Main workspace */}
          <main id="main-content" tabIndex={-1} className="flex-1 min-w-0 p-4 md:p-5 overflow-y-auto outline-none">
            <div className="max-w-[1600px] mx-auto">{children}</div>
          </main>
        </div>

        <EmergencySheet
          open={killSheetOpen}
          onClose={() => setKillSheetOpen(false)}
          kill={killSwitchValue}
          signedIn={Boolean(user)}
          liveEnabled={liveEnabled}
          mode={mode}
        />
        <CommandPalette
          open={paletteOpen}
          onClose={() => setPaletteOpen(false)}
          onOpenKillSheet={() => {
            setPaletteOpen(false);
            setKillSheetOpen(true);
          }}
        />
      </div>
    </KillSwitchContext.Provider>
  );
}

/* ------------------------------------------------------------------ */
/* Emergency kill-switch sheet (H1)                                    */
/* ------------------------------------------------------------------ */

function EmergencySheet({
  open,
  onClose,
  kill,
  signedIn,
  liveEnabled,
  mode,
}: {
  open: boolean;
  onClose: () => void;
  kill: KillSwitchState;
  signedIn: boolean;
  liveEnabled: boolean;
  mode: TradingMode | "UNKNOWN";
}) {
  const router = useRouter();
  const panelRef = useRef<HTMLDivElement | null>(null);
  const [reason, setReason] = useState("");
  const [confirmHalt, setConfirmHalt] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [haltedNote, setHaltedNote] = useState<string | null>(null);
  const close = useCallback(() => {
    if (!busy) onClose();
  }, [busy, onClose]);
  useFocusTrap(panelRef, open, close);

  const killRefreshRef = useRef(kill.refresh);
  killRefreshRef.current = kill.refresh;
  useEffect(() => {
    if (open) {
      setError(null);
      setHaltedNote(null);
      void killRefreshRef.current();
    }
  }, [open]);

  if (!open) return null;

  const reasonOk = reason.trim().length >= 3;

  async function handleHalt() {
    setBusy(true);
    setError(null);
    try {
      await apiRequest("/risk/kill-switch/activate", {
        method: "POST",
        body: JSON.stringify({ reason: reason.trim() }),
      });
      setConfirmHalt(false);
      setHaltedNote("Kill switch activated. New entries are halted and open orders were cancelled by the risk engine.");
      await kill.refresh();
    } catch (err) {
      setConfirmHalt(false);
      setError(describeApiError(err, "The kill switch could not be activated.").message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="fixed inset-0 z-[60] flex items-end sm:items-center justify-center p-3 sm:p-4" role="presentation">
      <Backdrop className="absolute" tabIndex={-1} aria-hidden="true" onClick={close} />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby="emergency-sheet-title"
        className="relative w-full max-w-lg rounded-lg border border-loss-border bg-terminal-panel shadow-panel-md max-h-[calc(100vh-2rem)] overflow-y-auto"
      >
        <div className="flex items-start justify-between gap-3 px-4 pt-4">
          <h2 id="emergency-sheet-title" className="text-sm font-semibold text-terminal-text flex items-center gap-2">
            <AlertOctagon className="w-4 h-4 text-loss" aria-hidden="true" />
            Emergency — Kill Switch
          </h2>
          <IconButton label="Close emergency panel" variant="outline" onClick={close}>
            <X className="w-4 h-4" aria-hidden="true" />
          </IconButton>
        </div>

        <div className="px-4 py-3 space-y-3 text-xs text-terminal-secondary">
          <div className="flex flex-wrap items-center gap-2">
            <ModeBadge mode={mode} />
            <StatusPill tone={liveEnabled ? "live" : "profit"}>
              LIVE EXEC: {liveEnabled ? "ENABLED" : "LOCKED"}
            </StatusPill>
            <StaleChip updatedAt={kill.updatedAt} staleAfterMs={30_000} warnAfterMs={15_000} />
          </div>

          {!signedIn ? (
            <PanelError message="Sign in to view or change kill-switch state." />
          ) : (
            <>
              <div className="rounded-md border border-terminal-border bg-terminal-bg px-3 py-2.5 space-y-1.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="font-semibold text-terminal-text">Kill switch</span>
                  {kill.active === null ? (
                    <StatusPill tone="warn">STATUS UNKNOWN</StatusPill>
                  ) : kill.active ? (
                    <StatusPill tone="live">ACTIVE — ENTRIES HALTED</StatusPill>
                  ) : (
                    <StatusPill tone="profit">INACTIVE</StatusPill>
                  )}
                </div>
                <div className="tabular-nums">
                  Open positions:{" "}
                  <span className="font-semibold text-terminal-text">
                    {kill.openPositions === null
                      ? "Unavailable"
                      : `${kill.openPositions}${kill.maxPositions !== null ? ` / ${kill.maxPositions}` : ""}`}
                  </span>
                </div>
                {(kill.dailyLockout || kill.weeklyLockout || kill.drawdownHalted) && (
                  <div className="text-loss font-medium">
                    Active halts:
                    {kill.dailyLockout ? " daily loss lockout" : ""}
                    {kill.weeklyLockout ? " weekly loss lockout" : ""}
                    {kill.drawdownHalted ? " drawdown ladder halt" : ""}
                  </div>
                )}
                {kill.error && <div className="text-warn">Last refresh failed: {kill.error}</div>}
              </div>

              {haltedNote && (
                <div role="status" className="rounded-md border border-profit-border bg-profit-bg text-profit px-3 py-2.5 font-medium">
                  {haltedNote}
                </div>
              )}
              {error && <PanelError message={error} onRetry={() => void kill.refresh()} />}

              {kill.active ? (
                <div className="space-y-2">
                  <p>
                    Trading is halted. Deactivation is done in the Risk Center so the full risk
                    picture is visible first.
                  </p>
                  <Button
                    variant="outline"
                    onClick={() => {
                      onClose();
                      router.push("/risk");
                    }}
                  >
                    Open Risk Center to deactivate
                  </Button>
                </div>
              ) : (
                <div className="space-y-2">
                  <label htmlFor="kill-reason" className="block font-medium text-terminal-text">
                    Reason for halting (recorded in the audit log)
                  </label>
                  <input
                    id="kill-reason"
                    type="text"
                    value={reason}
                    onChange={(e) => setReason(e.target.value)}
                    placeholder="e.g. Unexpected losses — pausing to review"
                    className="terminal-input w-full min-h-[40px]"
                    autoComplete="off"
                  />
                  <Button
                    variant="danger"
                    busy={busy}
                    disabled={!reasonOk || kill.active === null}
                    onClick={() => setConfirmHalt(true)}
                    className="w-full"
                  >
                    Halt new entries (activate kill switch)
                  </Button>
                  {!reasonOk && (
                    <p className="text-data text-terminal-muted">
                      Enter a short reason (3+ characters) to enable the halt button.
                    </p>
                  )}
                </div>
              )}

              <div className="rounded-md border border-terminal-border bg-terminal-bg px-3 py-2.5 space-y-2">
                <div className="font-semibold text-terminal-text">Square off open positions</div>
                <p>
                  There is no one-click square-off-all endpoint. Activating the kill switch cancels
                  open orders and blocks new entries, but open positions must be exited individually
                  so each exit is confirmed with its live price.
                </p>
                <div className="flex flex-wrap gap-2">
                  <Button
                    variant="outline"
                    onClick={() => {
                      onClose();
                      router.push("/positions");
                    }}
                  >
                    Go to Open Positions
                  </Button>
                  <Button
                    variant="outline"
                    onClick={() => {
                      onClose();
                      router.push("/risk");
                    }}
                  >
                    Open Risk Center
                  </Button>
                </div>
              </div>
            </>
          )}
        </div>
      </div>

      <ConfirmAction
        open={confirmHalt}
        title="Activate the kill switch?"
        tone="danger"
        confirmLabel="Yes, halt trading"
        busy={busy}
        requireCheckboxLabel="I understand this cancels open orders and blocks all new entries until deactivated in the Risk Center."
        body={
          <div className="space-y-2">
            <p>
              Mode: <span className="font-semibold">{mode}</span> · Live execution:{" "}
              <span className="font-semibold">{liveEnabled ? "ENABLED — real orders are affected" : "LOCKED"}</span>
            </p>
            <p>
              Open positions:{" "}
              <span className="font-semibold">
                {kill.openPositions === null ? "Unavailable" : kill.openPositions}
              </span>{" "}
              (positions are not auto-exited; exit them from Open Positions).
            </p>
            <p>
              Reason: <span className="font-semibold">{reason.trim() || "—"}</span>
            </p>
          </div>
        }
        onConfirm={() => void handleHalt()}
        onCancel={() => setConfirmHalt(false)}
      />
    </div>
  );
}

/* ------------------------------------------------------------------ */
/* Command palette (M5)                                                */
/* ------------------------------------------------------------------ */

function CommandPalette({
  open,
  onClose,
  onOpenKillSheet,
}: {
  open: boolean;
  onClose: () => void;
  onOpenKillSheet: () => void;
}) {
  const router = useRouter();
  const panelRef = useRef<HTMLDivElement | null>(null);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [query, setQuery] = useState("");
  const [activeIndex, setActiveIndex] = useState(0);
  const close = useCallback(() => onClose(), [onClose]);
  useFocusTrap(panelRef, open, close);

  useEffect(() => {
    if (open) {
      setQuery("");
      setActiveIndex(0);
      const t = window.setTimeout(() => inputRef.current?.focus(), 0);
      return () => window.clearTimeout(t);
    }
  }, [open ]);

  const results = useMemo(() => {
    const q = query.trim().toLowerCase();
    const routes = ALL_NAV_ITEMS.filter(
      (item) => !q || item.label.toLowerCase().includes(q) || item.href.includes(q)
    ).map((item) => ({ key: item.href, label: item.label, hint: item.href, action: () => router.push(item.href) }));
    const actions = [
      {
        key: "kill-switch",
        label: "Emergency kill switch",
        hint: "Halt new entries",
        action: onOpenKillSheet,
      },
    ].filter((a) => !q || a.label.toLowerCase().includes(q) || a.hint.toLowerCase().includes(q));
    return [...actions, ...routes];
  }, [query, router, onOpenKillSheet]);

  useEffect(() => {
    setActiveIndex(0);
  }, [results.length]);

  if (!open) return null;

  const runActive = () => {
    const target = results[activeIndex];
    if (!target) return;
    onClose();
    target.action();
  };

  return (
    <div className="fixed inset-0 z-[65] flex items-start justify-center p-3 pt-[12vh]" role="presentation">
      <Backdrop className="absolute" tabIndex={-1} aria-hidden="true" onClick={close} />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-label="Command palette"
        className="relative w-full max-w-lg rounded-lg border border-terminal-border bg-terminal-panel shadow-panel-md overflow-hidden"
      >
        <div className="flex items-center gap-2 border-b border-terminal-border px-3">
          <Search className="w-4 h-4 text-terminal-muted shrink-0" aria-hidden="true" />
          <input
            ref={inputRef}
            type="text"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "ArrowDown") {
                e.preventDefault();
                setActiveIndex((i) => Math.min(results.length - 1, i + 1));
              } else if (e.key === "ArrowUp") {
                e.preventDefault();
                setActiveIndex((i) => Math.max(0, i - 1));
              } else if (e.key === "Enter") {
                e.preventDefault();
                runActive();
              }
            }}
            placeholder="Jump to a page or action…"
            aria-label="Search pages and actions"
            role="combobox"
            aria-expanded="true"
            aria-controls="command-palette-list"
            aria-activedescendant={results[activeIndex] ? `palette-${results[activeIndex].key}` : undefined}
            className="w-full min-h-[44px] bg-transparent text-sm text-terminal-text placeholder:text-terminal-muted focus:outline-none"
          />
        </div>
        <ul id="command-palette-list" role="listbox" aria-label="Pages and actions" className="max-h-[50vh] overflow-y-auto p-1.5">
          {results.length === 0 ? (
            <li className="px-2.5 py-3 text-xs text-terminal-muted">No matching page or action.</li>
          ) : (
            results.map((r, i) => (
              <li
                key={r.key}
                id={`palette-${r.key}`}
                role="option"
                aria-selected={i === activeIndex}
                className={`rounded-md ${i === activeIndex ? "bg-info-bg" : ""}`}
              >
                <Button variant="ghost" className="w-full" onClick={() => {
                    onClose();
                    r.action();
                  }} onMouseEnter={() => setActiveIndex(i)}>
                  <span className="font-medium">{r.label}</span>
                  <span className="ml-auto font-mono text-meta text-terminal-muted">{r.hint}</span>
                </Button>
              </li>
            ))
          )}
        </ul>
        <div className="border-t border-terminal-border px-3 py-2 text-meta font-mono text-terminal-muted">
          ↑↓ navigate · Enter open · Esc close · Ctrl/⌘ K toggles this palette
        </div>
      </div>
    </div>
  );
}
