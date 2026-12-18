"use client";

/**
 * Alert sound + desktop notifications (UI/UX audit M30).
 *
 * Urgency is tiered — critical / warning / info — with a distinct chime per
 * tier. Desktop notifications dedupe by `tag` and critical alerts use
 * `requireInteraction` so they stay on screen until the operator acts.
 */

const SOUND_STORAGE_KEY = "ai_options_alert_sound";

export type AlertUrgency = "critical" | "warning" | "info";

const CRITICAL_EVENTS = new Set([
  "STOP_LOSS_TRIGGERED",
  "DAILY_RISK_LOCKOUT",
  "WEEKLY_RISK_LOCKOUT",
  "KILL_SWITCH",
  "KILL_SWITCH_ACTIVATED",
  "BROKER_DISCONNECTED",
  "LIVE_ORDER_REJECTED",
]);

const WARNING_EVENTS = new Set([
  "APPROVAL_EXPIRED",
  "TRADE_APPROVAL_PENDING",
  "MARKET_DATA_STALE",
  "OPPORTUNITY_REJECTED",
  "MARGIN_WARNING",
  "SESSION_EXPIRING",
]);

/** Map an event/severity pair to an urgency tier. */
export function alertUrgency(eventType?: string, severity?: string): AlertUrgency {
  if (severity === "CRITICAL" || (eventType && CRITICAL_EVENTS.has(eventType))) {
    return "critical";
  }
  if (severity === "WARNING" || severity === "HIGH" || (eventType && WARNING_EVENTS.has(eventType))) {
    return "warning";
  }
  return "info";
}

let sharedAudioCtx: AudioContext | null = null;

function getAudioContext(): AudioContext | null {
  if (typeof window === "undefined") return null;
  if (sharedAudioCtx) return sharedAudioCtx;
  const Ctor =
    window.AudioContext ||
    (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
  if (!Ctor) return null;
  try {
    sharedAudioCtx = new Ctor();
    return sharedAudioCtx;
  } catch {
    return null;
  }
}

export function isAlertSoundMuted(): boolean {
  if (typeof window === "undefined") return false;
  return window.localStorage.getItem(SOUND_STORAGE_KEY) === "muted";
}

export function setAlertSoundMuted(muted: boolean): void {
  if (typeof window === "undefined") return;
  window.localStorage.setItem(SOUND_STORAGE_KEY, muted ? "muted" : "enabled");
}

const CHIME_PATTERNS: Record<AlertUrgency, { notes: number[]; type: OscillatorType; step: number }> = {
  // Critical: three descending urgent tones.
  critical: { notes: [880, 659.25, 880], type: "triangle", step: 0.13 },
  // Warning: two-tone attention chime.
  warning: { notes: [659.25, 880], type: "triangle", step: 0.11 },
  // Info: soft single rising pair.
  info: { notes: [587.33, 880], type: "sine", step: 0.1 },
};

export function playAlertChime(eventType?: string, severity?: string): void {
  if (typeof window === "undefined" || isAlertSoundMuted()) return;
  const ctx = getAudioContext();
  if (!ctx) return;

  try {
    if (ctx.state === "suspended") {
      void ctx.resume();
    }
    const now = ctx.currentTime;
    const pattern = CHIME_PATTERNS[alertUrgency(eventType, severity)];

    pattern.notes.forEach((freq, idx) => {
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = pattern.type;
      osc.frequency.setValueAtTime(freq, now + idx * pattern.step);
      gain.gain.setValueAtTime(0.001, now + idx * pattern.step);
      gain.gain.exponentialRampToValueAtTime(0.08, now + idx * pattern.step + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.001, now + idx * pattern.step + 0.18);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * pattern.step);
      osc.stop(now + idx * pattern.step + 0.19);
    });
  } catch {
    // Ignore browser autoplay restrictions when user hasn't interacted yet.
  }
}

export function getDesktopNotificationStatus(): NotificationPermission | "unsupported" {
  if (typeof window === "undefined" || !("Notification" in window)) {
    return "unsupported";
  }
  return Notification.permission;
}

export async function requestDesktopNotificationPermission(): Promise<
  NotificationPermission | "unsupported"
> {
  if (typeof window === "undefined" || !("Notification" in window)) {
    return "unsupported";
  }
  try {
    return await Notification.requestPermission();
  } catch {
    return Notification.permission;
  }
}

export interface DesktopNotificationOptions {
  /** Dedupe key: a new notification with the same tag replaces the old one. */
  tag?: string;
  urgency?: AlertUrgency;
  /** Keep the notification on screen until dismissed (critical alerts). */
  requireInteraction?: boolean;
}

export function triggerDesktopNotification(
  title: string,
  body: string,
  onClick?: () => void,
  options?: DesktopNotificationOptions
): void {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;
  const urgency = options?.urgency ?? "info";
  try {
    const notif = new Notification(title, {
      body,
      tag: options?.tag,
      requireInteraction: options?.requireInteraction ?? urgency === "critical",
      silent: isAlertSoundMuted(),
    });
    if (onClick) {
      notif.onclick = () => {
        try {
          window.focus();
          notif.close();
          onClick();
        } catch {
          // ignore focus/navigation failures
        }
      };
    }
  } catch {
    // Ignore environments blocking Notification constructor.
  }
}
