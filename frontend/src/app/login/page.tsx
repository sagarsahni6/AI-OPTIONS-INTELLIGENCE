"use client";

import React, { Suspense, useEffect, useRef, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Eye, EyeOff, Lock, ShieldCheck } from "lucide-react";
import { ApiError, apiRequest, setCachedUserProfile, setStoredTokens } from "@/lib/api";
import type { TokenResponse, UserProfile } from "@/types/trading";

/** Set once this browser has seen a successful sign-in or an ALREADY_BOOTSTRAPPED
 * response, so the first-time setup tab stops being offered (M29). The backend
 * has no setup-status endpoint, so this is a browser-local signal only. */
const ADMIN_EXISTS_KEY = "aioi_admin_exists";

interface FieldErrors {
  identifier?: string;
  password?: string;
  mfa?: string;
  email?: string;
  username?: string;
  fullName?: string;
  setupPassword?: string;
  confirmPassword?: string;
}

function passwordStrength(pw: string): { score: number; label: string } {
  let score = 0;
  if (pw.length >= 12) score++;
  if (pw.length >= 16) score++;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) score++;
  if (/\d/.test(pw)) score++;
  if (/[^A-Za-z0-9]/.test(pw)) score++;
  const label = score <= 1 ? "Weak" : score === 2 ? "Fair" : score === 3 ? "Good" : "Strong";
  return { score, label };
}

function FieldErrorText({ id, message }: { id: string; message?: string }) {
  if (!message) return null;
  return (
    <p id={id} role="alert" className="mt-1 text-xs font-medium text-rose-700 dark:text-rose-300">
      {message}
    </p>
  );
}

function PasswordToggle({
  shown,
  onToggle,
  controlsId,
  label,
}: {
  shown: boolean;
  onToggle: () => void;
  controlsId: string;
  label: string;
}) {
  return (
    <button
      type="button"
      onClick={onToggle}
      aria-pressed={shown}
      aria-controls={controlsId}
      aria-label={shown ? `Hide ${label}` : `Show ${label}`}
      className="absolute inset-y-0 right-0 w-11 min-h-[44px] flex items-center justify-center text-terminal-muted hover:text-terminal-text"
    >
      {shown ? <EyeOff className="w-4 h-4" aria-hidden="true" /> : <Eye className="w-4 h-4" aria-hidden="true" />}
    </button>
  );
}

function LoginFormContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const rawNext = searchParams.get("next") || "";
  const nextPath =
    rawNext.startsWith("/") && !rawNext.startsWith("//") && !rawNext.startsWith("/login")
      ? rawNext
      : "/dashboard";
  const [mode, setMode] = useState<"login" | "bootstrap">("login");
  const [adminExists, setAdminExists] = useState(false);
  // Per-form state (L11): sign-in and setup passwords are independent.
  const [identifier, setIdentifier] = useState("");
  const [loginPassword, setLoginPassword] = useState("");
  const [showLoginPassword, setShowLoginPassword] = useState(false);
  const [mfaCode, setMfaCode] = useState("");
  const [needsMfa, setNeedsMfa] = useState(false);
  const [mfaFailures, setMfaFailures] = useState(0);
  const [email, setEmail] = useState("");
  const [username, setUsername] = useState("");
  const [fullName, setFullName] = useState("");
  const [setupPassword, setSetupPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showSetupPassword, setShowSetupPassword] = useState(false);
  const [showConfirmPassword, setShowConfirmPassword] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({});
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const mfaInputRef = useRef<HTMLInputElement | null>(null);
  const loginTabRef = useRef<HTMLButtonElement | null>(null);
  const setupTabRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    try {
      if (window.localStorage.getItem(ADMIN_EXISTS_KEY) === "1") setAdminExists(true);
    } catch {
      // Storage unavailable; bootstrap tab stays visible and the backend
      // still rejects it with ALREADY_BOOTSTRAPPED once an admin exists.
    }
  }, []);

  // H28: move focus to the MFA field as soon as the step appears.
  useEffect(() => {
    if (needsMfa) mfaInputRef.current?.focus();
  }, [needsMfa]);

  function markAdminExists() {
    setAdminExists(true);
    try {
      window.localStorage.setItem(ADMIN_EXISTS_KEY, "1");
    } catch {
      // Non-fatal: the tab may reappear next visit; backend still guards.
    }
  }

  function switchMode(next: "login" | "bootstrap") {
    setMode(next);
    setError(null);
    setFieldErrors({});
  }

  function onTabKeyDown(e: React.KeyboardEvent) {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    e.preventDefault();
    if (mode === "login" && !adminExists) {
      switchMode("bootstrap");
      setupTabRef.current?.focus();
    } else {
      switchMode("login");
      loginTabRef.current?.focus();
    }
  }

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    const errors: FieldErrors = {};
    if (identifier.trim().length < 3) errors.identifier = "Enter your username or email (at least 3 characters).";
    if (loginPassword.length < 8) errors.password = "Password must be at least 8 characters.";
    if (needsMfa && !/^\d{6}$/.test(mfaCode.trim()))
      errors.mfa = "Enter the 6-digit code from your authenticator app.";
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) return;

    setSubmitting(true);
    try {
      const res = await apiRequest<TokenResponse>("/auth/login", {
        method: "POST",
        body: JSON.stringify({
          identifier: identifier.trim(),
          password: loginPassword,
          mfa_code: mfaCode.trim() ? mfaCode.trim() : undefined,
        }),
      });
      markAdminExists();
      setCachedUserProfile(res.user);
      setStoredTokens(res.access_token, res.refresh_token);
      router.push(nextPath);
    } catch (err) {
      if (err instanceof ApiError && err.code === "MFA_REQUIRED") {
        setNeedsMfa(true);
        setInfo("This account has MFA enabled. Enter the 6-digit TOTP code from your authenticator app.");
      } else if (err instanceof ApiError && err.code === "INVALID_MFA_CODE") {
        setNeedsMfa(true);
        setMfaFailures((n) => n + 1);
        setFieldErrors({
          mfa: "That code was not accepted. Codes rotate every 30 seconds — enter the current one and check your device clock is in sync.",
        });
      } else if (err instanceof ApiError && err.status === 429) {
        setError("Too many sign-in attempts. Wait a minute, then try again.");
      } else if (err instanceof ApiError && err.status === 401) {
        setFieldErrors({ password: "Sign-in failed. Check your username/email and password." });
      } else {
        setError(err instanceof Error ? err.message : "Login failed");
      }
    } finally {
      setSubmitting(false);
    }
  }

  async function handleBootstrap(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    const errors: FieldErrors = {};
    if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email.trim())) errors.email = "Enter a valid email address.";
    if (!/^[a-zA-Z0-9_.-]{3,64}$/.test(username.trim()))
      errors.username = "Username must be 3–64 characters: letters, digits, dot, dash or underscore.";
    if (fullName.trim().length < 2) errors.fullName = "Enter your full name (at least 2 characters).";
    if (setupPassword.length < 12) errors.setupPassword = "Password must be at least 12 characters.";
    if (confirmPassword !== setupPassword) errors.confirmPassword = "Passwords do not match.";
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) return;

    setSubmitting(true);
    try {
      await apiRequest<UserProfile>("/auth/bootstrap", {
        method: "POST",
        body: JSON.stringify({
          email: email.trim(),
          username: username.trim(),
          full_name: fullName.trim(),
          password: setupPassword,
        }),
      });
      markAdminExists();
      setInfo("Primary admin created. Sign in with your new credentials.");
      setIdentifier(username.trim());
      setLoginPassword("");
      setSetupPassword("");
      setConfirmPassword("");
      switchMode("login");
    } catch (err) {
      if (err instanceof ApiError && err.code === "ALREADY_BOOTSTRAPPED") {
        markAdminExists();
        setInfo("This system is already initialized — an admin account exists. Sign in instead.");
        switchMode("login");
      } else if (err instanceof ApiError && err.status === 429) {
        setError("Too many attempts. Wait a minute, then try again.");
      } else {
        setError(err instanceof Error ? err.message : "Initialization failed");
      }
    } finally {
      setSubmitting(false);
    }
  }

  const strength = passwordStrength(setupPassword);

  return (
    <div className="min-h-screen bg-terminal-bg bg-[radial-gradient(ellipse_at_top,_rgba(2,132,199,0.08),_transparent_55%)] flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-xl border border-terminal-border bg-terminal-panel p-6 shadow-panel-md space-y-5">
        <div className="flex items-start justify-between gap-3 border-b border-terminal-border pb-4">
          <div>
            <div className="flex items-center gap-2 text-sm font-bold text-terminal-text tracking-tight">
              <ShieldCheck className="w-4 h-4 text-emerald-700 shrink-0" aria-hidden="true" />
              <span>AI OPTIONS INTELLIGENCE</span>
            </div>
            <p className="text-xs text-terminal-muted mt-1">
              NSE F&amp;O Semi-Automated Trading Terminal
            </p>
          </div>
          <span className="text-[10px] font-mono font-semibold px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800 shrink-0">
            PAPER DEFAULT
          </span>
        </div>

        {!adminExists && (
          <div
            role="tablist"
            aria-label="Sign in or first-time setup"
            onKeyDown={onTabKeyDown}
            className="flex gap-1 bg-terminal-surface p-1 rounded-lg border border-terminal-border text-xs"
          >
            <button
              ref={loginTabRef}
              type="button"
              role="tab"
              id="login-tab-signin"
              aria-selected={mode === "login"}
              aria-controls="login-panel-signin"
              onClick={() => switchMode("login")}
              className={`flex-1 min-h-[40px] rounded-md font-semibold transition-colors ${
                mode === "login"
                  ? "bg-terminal-panel text-terminal-text shadow-panel"
                  : "text-terminal-muted hover:text-terminal-text"
              }`}
            >
              Sign In
            </button>
            <button
              ref={setupTabRef}
              type="button"
              role="tab"
              id="login-tab-setup"
              aria-selected={mode === "bootstrap"}
              aria-controls="login-panel-setup"
              onClick={() => switchMode("bootstrap")}
              className={`flex-1 min-h-[40px] rounded-md font-semibold transition-colors ${
                mode === "bootstrap"
                  ? "bg-terminal-panel text-terminal-text shadow-panel"
                  : "text-terminal-muted hover:text-terminal-text"
              }`}
            >
              First-Time Setup
            </button>
          </div>
        )}

        {error && (
          <div
            role="alert"
            className="text-xs rounded-md border border-rose-200 bg-rose-50 text-rose-800 px-3 py-2 font-medium"
          >
            {error}
          </div>
        )}
        {info && (
          <div
            role="status"
            className="text-xs rounded-md border border-sky-200 bg-sky-50 text-sky-900 px-3 py-2 font-medium"
          >
            {info}
          </div>
        )}

        {mode === "login" ? (
          <form
            onSubmit={handleLogin}
            noValidate
            role={adminExists ? undefined : "tabpanel"}
            id="login-panel-signin"
            aria-labelledby={adminExists ? undefined : "login-tab-signin"}
            aria-label={adminExists ? "Sign in" : undefined}
            className="space-y-3.5"
          >
            <div>
              <label
                htmlFor="login-identifier"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Username or Email
              </label>
              <input
                id="login-identifier"
                name="username"
                type="text"
                autoComplete="username"
                required
                aria-invalid={fieldErrors.identifier ? true : undefined}
                aria-describedby={fieldErrors.identifier ? "login-identifier-error" : undefined}
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                className="terminal-input w-full py-2 text-sm min-h-[44px]"
                placeholder="admin_trader"
              />
              <FieldErrorText id="login-identifier-error" message={fieldErrors.identifier} />
            </div>
            <div>
              <label
                htmlFor="login-password"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Password
              </label>
              <div className="relative">
                <input
                  id="login-password"
                  name="password"
                  type={showLoginPassword ? "text" : "password"}
                  autoComplete="current-password"
                  required
                  aria-invalid={fieldErrors.password ? true : undefined}
                  aria-describedby={fieldErrors.password ? "login-password-error" : undefined}
                  value={loginPassword}
                  onChange={(e) => setLoginPassword(e.target.value)}
                  className="terminal-input w-full py-2 pr-11 text-sm min-h-[44px]"
                  placeholder="••••••••••••"
                />
                <PasswordToggle
                  shown={showLoginPassword}
                  onToggle={() => setShowLoginPassword((v) => !v)}
                  controlsId="login-password"
                  label="password"
                />
              </div>
              <FieldErrorText id="login-password-error" message={fieldErrors.password} />
            </div>
            {(needsMfa || mfaCode) && (
              <div>
                <label
                  htmlFor="login-mfa"
                  className="block text-xs font-medium text-terminal-secondary mb-1"
                >
                  MFA TOTP Code
                </label>
                <input
                  ref={mfaInputRef}
                  id="login-mfa"
                  name="otp"
                  type="text"
                  autoComplete="one-time-code"
                  inputMode="numeric"
                  pattern="[0-9]*"
                  maxLength={6}
                  aria-invalid={fieldErrors.mfa ? true : undefined}
                  aria-describedby={fieldErrors.mfa ? "login-mfa-error login-mfa-help" : "login-mfa-help"}
                  value={mfaCode}
                  onChange={(e) => setMfaCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                  className="terminal-input w-full py-2 text-sm font-mono min-h-[44px]"
                  placeholder="123456"
                />
                <FieldErrorText id="login-mfa-error" message={fieldErrors.mfa} />
                <p id="login-mfa-help" className="mt-1 text-xs text-terminal-muted">
                  Backup codes are not supported by this terminal. If you lost your authenticator,
                  ask an admin to reset MFA for your account.
                  {mfaFailures >= 3 &&
                    " Repeated failures can trigger a temporary rate limit — wait a minute before retrying."}
                </p>
              </div>
            )}
            <button
              type="submit"
              disabled={submitting}
              className="w-full flex items-center justify-center gap-2 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-white text-sm font-semibold min-h-[44px] transition-colors shadow-panel"
            >
              <Lock className="w-4 h-4" aria-hidden="true" />
              <span>{submitting ? "Authenticating..." : needsMfa ? "Verify & Sign In" : "Sign In to Terminal"}</span>
            </button>
          </form>
        ) : (
          <form
            onSubmit={handleBootstrap}
            noValidate
            role="tabpanel"
            id="login-panel-setup"
            aria-labelledby="login-tab-setup"
            className="space-y-3"
          >
            <p className="text-xs text-terminal-muted">
              Creates the first ADMIN account. This only works before any user exists; afterwards
              the server rejects setup and this tab disappears on this browser.
            </p>
            <div>
              <label
                htmlFor="setup-email"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Email
              </label>
              <input
                id="setup-email"
                name="email"
                type="email"
                autoComplete="email"
                required
                aria-invalid={fieldErrors.email ? true : undefined}
                aria-describedby={fieldErrors.email ? "setup-email-error" : undefined}
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className="terminal-input w-full py-2 text-sm min-h-[44px]"
                placeholder="trader@example.com"
              />
              <FieldErrorText id="setup-email-error" message={fieldErrors.email} />
            </div>
            <div>
              <label
                htmlFor="setup-username"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Username
              </label>
              <input
                id="setup-username"
                name="username"
                type="text"
                autoComplete="username"
                required
                aria-invalid={fieldErrors.username ? true : undefined}
                aria-describedby={fieldErrors.username ? "setup-username-error" : undefined}
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="terminal-input w-full py-2 text-sm min-h-[44px]"
                placeholder="primary_trader"
              />
              <FieldErrorText id="setup-username-error" message={fieldErrors.username} />
            </div>
            <div>
              <label
                htmlFor="setup-fullname"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Full Name
              </label>
              <input
                id="setup-fullname"
                name="fullName"
                type="text"
                autoComplete="name"
                required
                aria-invalid={fieldErrors.fullName ? true : undefined}
                aria-describedby={fieldErrors.fullName ? "setup-fullname-error" : undefined}
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="terminal-input w-full py-2 text-sm min-h-[44px]"
                placeholder="Primary Trader"
              />
              <FieldErrorText id="setup-fullname-error" message={fieldErrors.fullName} />
            </div>
            <div>
              <label
                htmlFor="setup-password"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Password (min 12 chars)
              </label>
              <div className="relative">
                <input
                  id="setup-password"
                  name="password"
                  type={showSetupPassword ? "text" : "password"}
                  autoComplete="new-password"
                  required
                  minLength={12}
                  aria-invalid={fieldErrors.setupPassword ? true : undefined}
                  aria-describedby={`setup-password-strength${fieldErrors.setupPassword ? " setup-password-error" : ""}`}
                  value={setupPassword}
                  onChange={(e) => setSetupPassword(e.target.value)}
                  className="terminal-input w-full py-2 pr-11 text-sm min-h-[44px]"
                  placeholder="Minimum 12 characters"
                />
                <PasswordToggle
                  shown={showSetupPassword}
                  onToggle={() => setShowSetupPassword((v) => !v)}
                  controlsId="setup-password"
                  label="setup password"
                />
              </div>
              <div id="setup-password-strength" className="mt-1.5">
                <div
                  role="progressbar"
                  aria-label="Password strength"
                  aria-valuemin={0}
                  aria-valuemax={5}
                  aria-valuenow={strength.score}
                  aria-valuetext={`${strength.label} (${strength.score} of 5)`}
                  className="h-1.5 rounded bg-terminal-surface border border-terminal-border overflow-hidden"
                >
                  <div
                    className={`h-full transition-all ${
                      strength.score <= 1
                        ? "bg-rose-500"
                        : strength.score === 2
                          ? "bg-amber-500"
                          : "bg-emerald-600"
                    }`}
                    style={{ width: `${(strength.score / 5) * 100}%` }}
                  />
                </div>
                <p className="mt-1 text-xs text-terminal-muted">
                  Strength: {setupPassword ? strength.label : "—"} · Use 12+ characters with mixed
                  case, digits and symbols.
                </p>
              </div>
              <FieldErrorText id="setup-password-error" message={fieldErrors.setupPassword} />
            </div>
            <div>
              <label
                htmlFor="setup-confirm-password"
                className="block text-xs font-medium text-terminal-secondary mb-1"
              >
                Confirm Password
              </label>
              <div className="relative">
                <input
                  id="setup-confirm-password"
                  name="confirmPassword"
                  type={showConfirmPassword ? "text" : "password"}
                  autoComplete="new-password"
                  required
                  aria-invalid={fieldErrors.confirmPassword ? true : undefined}
                  aria-describedby={fieldErrors.confirmPassword ? "setup-confirm-error" : undefined}
                  value={confirmPassword}
                  onChange={(e) => setConfirmPassword(e.target.value)}
                  className="terminal-input w-full py-2 pr-11 text-sm min-h-[44px]"
                  placeholder="Repeat the password"
                />
                <PasswordToggle
                  shown={showConfirmPassword}
                  onToggle={() => setShowConfirmPassword((v) => !v)}
                  controlsId="setup-confirm-password"
                  label="confirm password"
                />
              </div>
              <FieldErrorText id="setup-confirm-error" message={fieldErrors.confirmPassword} />
            </div>
            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded-md bg-emerald-700 hover:bg-emerald-800 disabled:opacity-60 text-white text-sm font-semibold min-h-[44px] transition-colors shadow-panel"
            >
              {submitting ? "Initializing..." : "Initialize Primary Admin"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}

export default function LoginPage() {
  return (
    <Suspense
      fallback={
        <div className="min-h-screen bg-terminal-bg flex items-center justify-center p-4 text-xs font-mono text-terminal-muted">
          Loading sign-in terminal...
        </div>
      }
    >
      <LoginFormContent />
    </Suspense>
  );
}
