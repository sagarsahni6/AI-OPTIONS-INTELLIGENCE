import React from "react";
import Link from "next/link";
import { AlertCircle, CheckCircle2, Info, LogIn } from "lucide-react";

export type NoticeTone = "info" | "warning" | "error" | "success";

const NOTICE_STYLES: Record<NoticeTone, string> = {
  info: "border-sky-200 bg-sky-50 text-sky-900 dark:border-sky-700/70 dark:bg-sky-950/55 dark:text-sky-100",
  warning: "border-amber-200 bg-amber-50 text-amber-900 dark:border-amber-700/70 dark:bg-amber-950/55 dark:text-amber-100",
  error: "border-rose-200 bg-rose-50 text-rose-900 dark:border-rose-700/70 dark:bg-rose-950/55 dark:text-rose-100",
  success: "border-emerald-200 bg-emerald-50 text-emerald-900 dark:border-emerald-700/70 dark:bg-emerald-950/55 dark:text-emerald-100",
};

const NOTICE_ICON_TONE: Record<NoticeTone, string> = {
  info: "text-sky-700 dark:text-sky-300",
  warning: "text-amber-700 dark:text-amber-300",
  error: "text-rose-700 dark:text-rose-300",
  success: "text-emerald-700 dark:text-emerald-300",
};

/** Consistent light-mode page header with title, provenance badge slot, and actions. */
export function PageHeader({
  title,
  subtitle,
  badge,
  actions,
}: {
  title: string;
  subtitle: string;
  badge?: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 border-b border-terminal-border pb-3.5">
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <h1 className="text-lg font-semibold tracking-tight text-terminal-text">{title}</h1>
          {badge}
        </div>
        <p className="text-xs text-terminal-muted mt-0.5">{subtitle}</p>
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}

/** Semantic status/auth notice banner with optional direct Sign In or Risk Center link. */
export function NoticeBanner({
  message,
  tone = "warning",
  showSignIn = false,
}: {
  message: string;
  tone?: NoticeTone;
  showSignIn?: boolean;
}) {
  const Icon = tone === "success" ? CheckCircle2 : tone === "info" ? Info : AlertCircle;
  const needsAuthLink = showSignIn || message.includes("/login");
  const needsRiskLink =
    message.includes("/risk") ||
    message.includes("R07_POSITION_SIZE") ||
    message.includes("R11_OPEN_EXPOSURE");

  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${NOTICE_STYLES[tone]}`}
    >
      <div className="flex items-center gap-2 min-w-0">
        <Icon className={`w-4 h-4 shrink-0 ${NOTICE_ICON_TONE[tone]}`} aria-hidden="true" />
        <span className="font-medium">{message}</span>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        {needsRiskLink && (
          <Link
            href="/risk"
            className="inline-flex items-center gap-1 rounded-md bg-amber-700 hover:bg-amber-800 px-2.5 py-1 text-[11px] font-semibold text-white transition-colors"
          >
            <span>Open Risk Center</span>
          </Link>
        )}
        {needsAuthLink && (
          <Link
            href="/login"
            className="inline-flex items-center gap-1 rounded-md bg-sky-700 hover:bg-sky-800 px-2.5 py-1 text-[11px] font-semibold text-white transition-colors"
          >
            <LogIn className="w-3 h-3" aria-hidden="true" />
            <span>Sign In</span>
          </Link>
        )}
      </div>
    </div>
  );
}

/** Centered empty-state card for unpopulated tables and panels. */
export function EmptyState({
  icon: Icon,
  title,
  description,
  action,
}: {
  icon?: React.ComponentType<{ className?: string }>;
  title: string;
  description?: string;
  action?: React.ReactNode;
}) {
  return (
    <div className="terminal-card p-8 text-center flex flex-col items-center justify-center gap-2">
      {Icon && (
        <div className="w-9 h-9 rounded-full bg-terminal-surface border border-terminal-border flex items-center justify-center text-terminal-muted">
          <Icon className="w-4 h-4" aria-hidden="true" />
        </div>
      )}
      <div className="text-sm font-semibold text-terminal-text">{title}</div>
      {description && <p className="text-xs text-terminal-muted max-w-md">{description}</p>}
      {action && <div className="mt-1">{action}</div>}
    </div>
  );
}

/** Returns high-contrast emerald/rose/neutral text color for INR or numeric P&L values. */
export function pnlTone(value: string | number | null | undefined): string {
  const num = Number(value);
  if (!Number.isFinite(num) || num === 0) return "text-terminal-text";
  return num > 0 ? "text-emerald-700 dark:text-emerald-400" : "text-rose-700 dark:text-rose-400";
}
