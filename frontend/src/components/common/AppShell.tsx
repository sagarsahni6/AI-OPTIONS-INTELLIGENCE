"use client";

import React, { useEffect, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import {
  Activity,
  AlertOctagon,
  BarChart3,
  Bot,
  Briefcase,
  CheckSquare,
  Cpu,
  FileText,
  FlaskConical,
  LayoutDashboard,
  LineChart,
  ListOrdered,
  LogOut,
  Menu,
  Radio,
  Radar,
  Settings,
  ShieldAlert,
  Table2,
  X,
} from "lucide-react";
import { apiRequest, clearStoredTokens, getStoredAccessToken } from "@/lib/api";
import { ModeBadge, ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import type { SystemHealth, UserProfile } from "@/types/trading";

interface NavItem {
  href: string;
  label: string;
  icon: React.ComponentType<{ className?: string }>;
}

const NAV_ITEMS: NavItem[] = [
  { href: "/dashboard", label: "Overview", icon: LayoutDashboard },
  { href: "/market", label: "Live Market", icon: LineChart },
  { href: "/watchlist", label: "Watchlist", icon: Radio },
  { href: "/option-chain", label: "Option Chain", icon: Table2 },
  { href: "/ai-scanner", label: "AI Scanner", icon: Radar },
  { href: "/strategy-lab", label: "Strategy Lab", icon: FlaskConical },
  { href: "/agents", label: "AI Agents", icon: Bot },
  { href: "/approvals", label: "Approvals", icon: CheckSquare },
  { href: "/positions", label: "Positions", icon: Briefcase },
  { href: "/orders", label: "Order Book", icon: ListOrdered },
  { href: "/paper-trading", label: "Paper Trading", icon: Activity },
  { href: "/backtesting", label: "Backtesting", icon: BarChart3 },
  { href: "/journal", label: "Trade Journal", icon: FileText },
  { href: "/risk", label: "Risk Center", icon: ShieldAlert },
  { href: "/settings", label: "Settings", icon: Settings },
  { href: "/system", label: "System Monitor", icon: Cpu },
];

export function AppShell({ children }: { children: React.ReactNode }) {
  const pathname = usePathname();
  const router = useRouter();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const [health, setHealth] = useState<SystemHealth | null>(null);
  const [user, setUser] = useState<UserProfile | null>(null);
  const [istClock, setIstClock] = useState<string>("--:--:-- IST");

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
    };
    updateClock();
    const timer = setInterval(updateClock, 1000);
    return () => clearInterval(timer);
  }, []);

  useEffect(() => {
    let active = true;
    apiRequest<SystemHealth>("/system/health")
      .then((res) => {
        if (active) setHealth(res);
      })
      .catch(() => {});

    if (getStoredAccessToken()) {
      apiRequest<UserProfile>("/auth/me")
        .then((u) => {
          if (active) setUser(u);
        })
        .catch(() => {});
    }
    return () => {
      active = false;
    };
  }, [pathname]);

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

  return (
    <div className="min-h-screen bg-terminal-bg text-terminal-text flex flex-col">
      {/* Top Status Bar */}
      <header className="h-12 border-b border-terminal-border bg-terminal-panel px-3 flex items-center justify-between gap-2 sticky top-0 z-30">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => setSidebarOpen((v) => !v)}
            className="lg:hidden p-1.5 rounded border border-terminal-border hover:bg-terminal-surface"
            aria-label="Toggle navigation"
          >
            {sidebarOpen ? <X className="w-4 h-4" /> : <Menu className="w-4 h-4" />}
          </button>
          <Link href="/dashboard" className="flex items-center gap-2 font-semibold tracking-tight text-sm">
            <span className="w-2 h-2 rounded-full bg-emerald-400" />
            <span>AI OPTIONS INTELLIGENCE</span>
          </Link>
          <ModeBadge mode={mode} />
          <ProvenanceBadge
            label={
              mode === "LIVE_APPROVAL_REQUIRED"
                ? "LIVE"
                : mode === "PAPER"
                  ? "PAPER"
                  : mode === "BACKTEST"
                    ? "BACKTEST"
                    : "DELAYED"
            }
          />
        </div>

        <div className="flex items-center gap-3 text-xs font-mono">
          <span className="hidden sm:inline text-terminal-muted tabular-nums">{istClock}</span>
          <span
            className={`hidden md:inline px-2 py-0.5 rounded border ${
              health?.live_execution_enabled
                ? "bg-amber-500/15 border-amber-500/40 text-amber-300"
                : "bg-terminal-surface border-terminal-border text-emerald-300"
            }`}
          >
            LIVE EXEC: {health?.live_execution_enabled ? "ENABLED" : "LOCKED"}
          </span>
          <Link
            href="/risk"
            className="inline-flex items-center gap-1 px-2 py-1 rounded bg-rose-500/15 border border-rose-500/40 text-rose-300 hover:bg-rose-500/25 transition-colors"
          >
            <AlertOctagon className="w-3.5 h-3.5" />
            <span className="hidden sm:inline">KILL SWITCH</span>
          </Link>
          {user ? (
            <div className="flex items-center gap-2 pl-2 border-l border-terminal-border">
              <span className="hidden sm:inline text-slate-300">
                {user.username} ({user.role})
              </span>
              <button
                type="button"
                onClick={handleLogout}
                className="p-1.5 rounded hover:bg-terminal-surface text-terminal-muted hover:text-white"
                title="Logout"
              >
                <LogOut className="w-3.5 h-3.5" />
              </button>
            </div>
          ) : (
            <Link
              href="/login"
              className="px-2.5 py-1 rounded bg-sky-600 hover:bg-sky-500 text-white font-sans font-medium"
            >
              Sign In
            </Link>
          )}
        </div>
      </header>

      <div className="flex flex-1 min-h-0">
        {/* Sidebar */}
        <aside
          className={`${
            sidebarOpen ? "fixed inset-y-12 left-0 z-20 block" : "hidden"
          } lg:block w-52 shrink-0 border-r border-terminal-border bg-terminal-panel overflow-y-auto`}
        >
          <nav className="p-2 space-y-0.5">
            {NAV_ITEMS.map((item) => {
              const Icon = item.icon;
              const isActive = pathname === item.href;
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  onClick={() => setSidebarOpen(false)}
                  className={`flex items-center gap-2.5 px-2.5 py-1.5 rounded text-xs font-medium transition-colors ${
                    isActive
                      ? "bg-sky-500/15 text-sky-300 border border-sky-500/30"
                      : "text-slate-400 hover:text-slate-100 hover:bg-terminal-surface"
                  }`}
                >
                  <Icon className="w-3.5 h-3.5 shrink-0" />
                  <span>{item.label}</span>
                </Link>
              );
            })}
          </nav>
        </aside>

        {/* Main Workspace */}
        <main className="flex-1 min-w-0 p-4 overflow-y-auto">{children}</main>
      </div>
    </div>
  );
}
