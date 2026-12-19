"use client";

import React, { useEffect, useId, useRef, useState } from "react";
import { AlertOctagon, ShieldAlert } from "lucide-react";

export type ConfirmTone = "danger" | "live" | "default";

export interface ConfirmActionProps {
  open: boolean;
  title: string;
  body: React.ReactNode;
  confirmLabel: string;
  cancelLabel?: string;
  tone?: ConfirmTone;
  busy?: boolean;
  /** When set, the user must tick this acknowledgement before confirming. */
  requireCheckboxLabel?: string;
  /** When set, the user must type this exact text (case-insensitive) before confirming. */
  requireText?: string;
  onConfirm: () => void;
  onCancel: () => void;
}

const TONE_STYLES: Record<
  ConfirmTone,
  { panel: string; iconWrap: string; confirm: string }
> = {
  danger: {
    panel: "border-loss-border",
    iconWrap: "bg-loss-bg border-loss-border text-loss",
    confirm: "bg-loss-solid hover:bg-loss-solid-hover focus-visible:outline-loss-solid",
  },
  live: {
    panel: "border-loss-solid ring-1 ring-loss-border",
    iconWrap: "bg-loss-solid border-loss-solid text-white",
    confirm: "bg-loss-solid hover:bg-loss-solid-hover focus-visible:outline-loss-solid",
  },
  default: {
    panel: "border-terminal-border",
    iconWrap: "bg-warn-bg border-warn-border text-warn",
    confirm: "bg-info-solid hover:bg-info-solid-hover focus-visible:outline-info-solid",
  },
};

/**
 * Accessible confirmation dialog for irreversible / live-money actions.
 * - role="dialog" + aria-modal, labelled by the title, described by the body.
 * - Escape and backdrop click cancel (ignored while busy).
 * - The safe (cancel) button receives focus first; Tab is trapped inside.
 * - Confirm stays disabled while busy or until the checkbox / typed-text gate passes.
 */
export function ConfirmAction({
  open,
  title,
  body,
  confirmLabel,
  cancelLabel = "Cancel",
  tone = "default",
  busy = false,
  requireCheckboxLabel,
  requireText,
  onConfirm,
  onCancel,
}: ConfirmActionProps) {
  const titleId = useId();
  const bodyId = useId();
  const panelRef = useRef<HTMLDivElement | null>(null);
  const cancelRef = useRef<HTMLButtonElement | null>(null);
  const prevFocusRef = useRef<HTMLElement | null>(null);
  const [checked, setChecked] = useState(false);
  const [typed, setTyped] = useState("");

  // Reset gates each time the dialog opens; focus the safe button first.
  // On close, focus returns to the control that opened the dialog (when
  // it is still mounted) instead of dropping to <body> (D4).
  useEffect(() => {
    if (!open) {
      const prev = prevFocusRef.current;
      prevFocusRef.current = null;
      if (prev && prev.isConnected) prev.focus();
      return;
    }
    if (document.activeElement instanceof HTMLElement) {
      prevFocusRef.current = document.activeElement;
    }
    setChecked(false);
    setTyped("");
    const t = window.setTimeout(() => cancelRef.current?.focus(), 0);
    return () => window.clearTimeout(t);
  }, [open]);

  // Escape cancels; Tab stays trapped inside the dialog.
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (!busy) onCancel();
        return;
      }
      if (e.key !== "Tab" || !panelRef.current) return;
      const focusables = panelRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [href], [tabindex]:not([tabindex="-1"])'
      );
      if (focusables.length === 0) return;
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      // Pull focus back inside if it somehow sits outside the panel
      // (e.g. on the backdrop), so Tab can never escape the modal.
      if (!panelRef.current.contains(document.activeElement)) {
        e.preventDefault();
        (e.shiftKey ? last : first).focus();
      } else if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first.focus();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [open, busy, onCancel]);

  if (!open) return null;

  const checkboxOk = !requireCheckboxLabel || checked;
  const textOk =
    !requireText || typed.trim().toUpperCase() === requireText.trim().toUpperCase();
  const confirmDisabled = busy || !checkboxOk || !textOk;
  const styles = TONE_STYLES[tone];
  const Icon = tone === "default" ? ShieldAlert : AlertOctagon;

  return (
    <div
      className="fixed inset-0 z-[70] flex items-end sm:items-center justify-center p-3 sm:p-4"
      role="presentation"
    >
      <button
        type="button"
        tabIndex={-1}
        aria-label="Cancel and close dialog"
        className="absolute inset-0 bg-scrim/50 backdrop-blur-[1px] cursor-default"
        onClick={() => {
          if (!busy) onCancel();
        }}
      />
      <div
        ref={panelRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={bodyId}
        className={`relative w-full max-w-md rounded-lg border bg-terminal-panel shadow-panel-md ${styles.panel}`}
      >
        <div className="flex items-start gap-3 px-4 pt-4">
          <div
            className={`w-9 h-9 shrink-0 rounded-full border flex items-center justify-center ${styles.iconWrap}`}
            aria-hidden="true"
          >
            <Icon className="w-[18px] h-[18px]" aria-hidden="true" />
          </div>
          <h2 id={titleId} className="text-sm font-semibold text-terminal-text pt-1.5">
            {title}
          </h2>
        </div>

        <div id={bodyId} className="px-4 pt-2.5 text-xs text-terminal-secondary space-y-3">
          {body}

          {requireCheckboxLabel && (
            <label className="flex items-start gap-2 rounded-md border border-terminal-border bg-terminal-bg px-3 py-2.5 cursor-pointer text-terminal-text">
              <input
                type="checkbox"
                checked={checked}
                disabled={busy}
                onChange={(e) => setChecked(e.target.checked)}
                className="mt-0.5 rounded border-terminal-border-strong text-loss focus:ring-loss"
              />
              <span className="font-medium">{requireCheckboxLabel}</span>
            </label>
          )}

          {requireText && (
            <div className="space-y-1.5">
              <label htmlFor={`${titleId}-type`} className="block font-medium text-terminal-text">
                Type <span className="font-mono font-bold">{requireText}</span> to confirm
              </label>
              <input
                id={`${titleId}-type`}
                type="text"
                value={typed}
                disabled={busy}
                onChange={(e) => setTyped(e.target.value)}
                autoComplete="off"
                autoCapitalize="characters"
                spellCheck={false}
                className="terminal-input w-full font-mono uppercase"
                placeholder={requireText}
              />
            </div>
          )}
        </div>

        <div className="flex flex-col-reverse sm:flex-row sm:justify-end gap-2 px-4 py-4">
          <button
            ref={cancelRef}
            type="button"
            disabled={busy}
            onClick={onCancel}
            className="px-3.5 py-2 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface disabled:opacity-50 text-xs font-semibold text-terminal-secondary shadow-panel transition-colors min-h-[40px]"
          >
            {cancelLabel}
          </button>
          <button
            type="button"
            disabled={confirmDisabled}
            onClick={onConfirm}
            className={`px-3.5 py-2 rounded-md disabled:opacity-50 disabled:cursor-not-allowed text-xs font-semibold text-white shadow-panel transition-colors min-h-[40px] ${styles.confirm}`}
          >
            {busy ? "Working…" : confirmLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
