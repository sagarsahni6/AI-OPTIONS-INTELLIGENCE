"use client";

import React, { Suspense, useState } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import { Eye, EyeOff, Lock, ShieldCheck } from "lucide-react";
import { ApiError, apiRequest, setCachedUserProfile, setStoredTokens } from "@/lib/api";
import type { TokenResponse, UserProfile } from "@/types/trading";

function LoginFormContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const rawNext = searchParams.get("next") || "";
  const nextPath =
    rawNext.startsWith("/") && !rawNext.startsWith("//") && !rawNext.startsWith("/login")
      ? rawNext
      : "/dashboard";
  const [mode, setMode] = useState<"login" | "bootstrap">("login");
  const [identifier, setIdentifier] = useState("");
  const [password, setPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [mfaCode, setMfaCode] = useState("");
  const [email, setEmail] = useState("");
  const [username, setUsername] = useState("");
  const [fullName, setFullName] = useState("");
  const [needsMfa, setNeedsMfa] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function handleLogin(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    setSubmitting(true);
    try {
      const res = await apiRequest<TokenResponse>("/auth/login", {
        method: "POST",
        body: JSON.stringify({
          identifier: identifier.trim(),
          password,
          mfa_code: mfaCode.trim() ? mfaCode.trim() : undefined,
        }),
      });
      setCachedUserProfile(res.user);
      setStoredTokens(res.access_token, res.refresh_token);
      router.push(nextPath);
    } catch (err) {
      if (err instanceof ApiError && err.code === "MFA_REQUIRED") {
        setNeedsMfa(true);
        setInfo("Enter the 6-digit TOTP verification code from your authenticator app.");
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
    setSubmitting(true);
    try {
      await apiRequest<UserProfile>("/auth/bootstrap", {
        method: "POST",
        body: JSON.stringify({
          email,
          username,
          full_name: fullName,
          password,
        }),
      });
      setInfo("Primary admin created. Sign in with your new credentials.");
      setIdentifier(username);
      setMode("login");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Initialization failed");
    } finally {
      setSubmitting(false);
    }
  }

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

        <div className="flex gap-1 bg-terminal-surface p-1 rounded-lg border border-terminal-border text-xs">
          <button
            type="button"
            onClick={() => {
              setMode("login");
              setError(null);
            }}
            className={`flex-1 py-1.5 rounded-md font-semibold transition-colors ${
              mode === "login"
                ? "bg-terminal-panel text-terminal-text shadow-panel"
                : "text-terminal-muted hover:text-terminal-text"
            }`}
          >
            Sign In
          </button>
          <button
            type="button"
            onClick={() => {
              setMode("bootstrap");
              setError(null);
            }}
            className={`flex-1 py-1.5 rounded-md font-semibold transition-colors ${
              mode === "bootstrap"
                ? "bg-terminal-panel text-terminal-text shadow-panel"
                : "text-terminal-muted hover:text-terminal-text"
            }`}
          >
            First-Time Setup
          </button>
        </div>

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
          <form onSubmit={handleLogin} className="space-y-3.5">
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
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                className="terminal-input w-full py-2 text-sm"
                placeholder="admin_trader"
              />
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
                  type={showPassword ? "text" : "password"}
                  autoComplete="current-password"
                  required
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="terminal-input w-full py-2 pr-9 text-sm"
                  placeholder="••••••••••••"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  className="absolute inset-y-0 right-0 px-2.5 flex items-center text-terminal-muted hover:text-terminal-text"
                  aria-label="Toggle password visibility"
                >
                  {showPassword ? (
                    <EyeOff className="w-4 h-4" aria-hidden="true" />
                  ) : (
                    <Eye className="w-4 h-4" aria-hidden="true" />
                  )}
                </button>
              </div>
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
                  id="login-mfa"
                  name="otp"
                  type="text"
                  autoComplete="one-time-code"
                  inputMode="numeric"
                  maxLength={6}
                  value={mfaCode}
                  onChange={(e) => setMfaCode(e.target.value)}
                  className="terminal-input w-full py-2 text-sm font-mono"
                  placeholder="123456"
                />
              </div>
            )}
            <button
              type="submit"
              disabled={submitting}
              className="w-full flex items-center justify-center gap-2 rounded-md bg-sky-700 hover:bg-sky-800 disabled:opacity-60 text-white text-sm font-semibold py-2.5 transition-colors shadow-panel"
            >
              <Lock className="w-4 h-4" aria-hidden="true" />
              <span>{submitting ? "Authenticating..." : "Sign In to Terminal"}</span>
            </button>
          </form>
        ) : (
          <form onSubmit={handleBootstrap} className="space-y-3">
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
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className="terminal-input w-full py-2 text-sm"
                placeholder="trader@example.com"
              />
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
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="terminal-input w-full py-2 text-sm"
                placeholder="primary_trader"
              />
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
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="terminal-input w-full py-2 text-sm"
                placeholder="Primary Trader"
              />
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
                  type={showPassword ? "text" : "password"}
                  autoComplete="new-password"
                  required
                  minLength={12}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="terminal-input w-full py-2 pr-9 text-sm"
                  placeholder="Minimum 12 characters"
                />
                <button
                  type="button"
                  onClick={() => setShowPassword((v) => !v)}
                  className="absolute inset-y-0 right-0 px-2.5 flex items-center text-terminal-muted hover:text-terminal-text"
                  aria-label="Toggle password visibility"
                >
                  {showPassword ? (
                    <EyeOff className="w-4 h-4" aria-hidden="true" />
                  ) : (
                    <Eye className="w-4 h-4" aria-hidden="true" />
                  )}
                </button>
              </div>
            </div>
            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded-md bg-emerald-700 hover:bg-emerald-800 disabled:opacity-60 text-white text-sm font-semibold py-2.5 transition-colors shadow-panel"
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
