"use client";

import React from "react";
import Link from "next/link";
import { usePathname } from "next/navigation";
import { AlertCircle, CheckCircle2, Info, LogIn } from "lucide-react";

export type NoticeTone = "info" | "warning" | "error" | "success";

/**
 * Explicit notice action (H19). Callers declare the action; the banner no
 * longer infers links by string-matching the message text.
 */
export type NoticeAction =
  | { label: string; href: string }
  | { label: string; onClick: () => void };

const NOTICE_STYLES: Record<NoticeTone, string> = {
  info: "border-info-border bg-info-bg text-info",
  warning: "border-warn-border bg-warn-bg text-warn",
  error: "border-loss-border bg-loss-bg text-loss",
  success: "border-profit-border bg-profit-bg text-profit",
};

/** Consistent page header with title, provenance badge slot, and actions. */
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

/**
 * Status/auth notice banner. The tone is structured (pass the outcome's
 * real tone — failures are "error", never "info"), and any link/button is
 * declared explicitly via `action`. `showSignIn` is kept for backward
 * compatibility and renders a Sign In link that preserves the current
 * destination (`/login?next=…`). Technical error detail belongs in
 * `details`, shown behind a disclosure (M31).
 */
export function NoticeBanner({
  message,
  tone = "warning",
  showSignIn = false,
  action,
  details,
}: {
  message: string;
  tone?: NoticeTone;
  showSignIn?: boolean;
  action?: NoticeAction;
  details?: string;
}) {
  const pathname = usePathname();
  const Icon = tone === "success" ? CheckCircle2 : tone === "info" ? Info : AlertCircle;
  const signInHref =
    pathname && pathname !== "/login" ? `/login?next=${encodeURIComponent(pathname)}` : "/login";

  return (
    <div
      role={tone === "error" ? "alert" : "status"}
      className={`flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3.5 py-2.5 text-xs ${NOTICE_STYLES[tone]}`}
    >
      <div className="flex items-start gap-2 min-w-0">
        <Icon className="w-4 h-4 shrink-0 mt-px" aria-hidden="true" />
        <div className="min-w-0">
          <span className="font-medium">{message}</span>
          {details && (
            <details className="mt-1">
              <summary className="cursor-pointer text-[11px] font-semibold underline underline-offset-2">
                Details
              </summary>
              <p className="mt-1 text-[11px] font-mono break-words opacity-90">{details}</p>
            </details>
          )}
        </div>
      </div>
      <div className="flex items-center gap-2 shrink-0">
        {action &&
          ("href" in action ? (
            <Link
              href={action.href}
              className="inline-flex items-center gap-1 rounded-md bg-sky-700 hover:bg-sky-800 px-2.5 min-h-[40px] text-[11px] font-semibold text-white transition-colors"
            >
              <span>{action.label}</span>
            </Link>
          ) : (
            <button
              type="button"
              onClick={action.onClick}
              className="inline-flex items-center gap-1 rounded-md bg-sky-700 hover:bg-sky-800 px-2.5 min-h-[40px] text-[11px] font-semibold text-white transition-colors"
            >
              <span>{action.label}</span>
            </button>
          ))}
        {showSignIn && (
          <Link
            href={signInHref}
            className="inline-flex items-center gap-1 rounded-md bg-sky-700 hover:bg-sky-800 px-2.5 min-h-[40px] text-[11px] font-semibold text-white transition-colors"
          >
            <LogIn className="w-3.5 h-3.5" aria-hidden="true" />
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

/** Returns semantic profit/loss/neutral text color for INR or numeric P&L values. */
export function pnlTone(value: string | number | null | undefined): string {
  const num = Number(value);
  if (!Number.isFinite(num) || num === 0) return "text-terminal-text";
  return num > 0 ? "text-profit" : "text-loss";
}

// Re-export the shared primitives so pages can import everything terminal-UI
// from one module; the canonical definitions live in ./ui.
export {
  Button,
  StatusPill,
  StatCard,
  StaleChip,
  SkeletonRows,
  PanelError,
  PayoffRiskStrip,
  SectionHeader,
} from "@/components/common/ui";
export type { ButtonVariant, PillTone, StatTone, PayoffShock } from "@/components/common/ui";
