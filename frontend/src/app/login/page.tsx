"use client";

import React, { useState } from "react";
import { useRouter } from "next/navigation";
import { Lock, ShieldCheck } from "lucide-react";
import { ApiError, apiRequest, setStoredTokens } from "@/lib/api";
import type { TokenResponse, UserProfile } from "@/types/trading";

export default function LoginPage() {
  const router = useRouter();
  const [mode, setMode] = useState<"login" | "bootstrap">("login");
  const [identifier, setIdentifier] = useState("");
  const [password, setPassword] = useState("");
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
          identifier,
          password,
          mfa_code: mfaCode.trim() ? mfaCode.trim() : undefined,
        }),
      });
      setStoredTokens(res.access_token, res.refresh_token);
      router.push("/dashboard");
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
    <div className="min-h-screen bg-terminal-bg flex items-center justify-center p-4">
      <div className="w-full max-w-md rounded-xl border border-terminal-border bg-terminal-panel p-6 shadow-2xl space-y-5">
        <div className="flex items-center justify-between border-b border-terminal-border pb-4">
          <div>
            <div className="flex items-center gap-2 text-sm font-semibold text-white">
              <ShieldCheck className="w-4 h-4 text-emerald-400" />
              <span>AI OPTIONS INTELLIGENCE</span>
            </div>
            <p className="text-xs text-terminal-muted mt-1">
              NSE F&amp;O Semi-Automated Trading Terminal
            </p>
          </div>
          <span className="text-[10px] font-mono px-2 py-0.5 rounded border border-sky-500/40 bg-sky-500/15 text-sky-300">
            PAPER DEFAULT
          </span>
        </div>

        <div className="flex gap-1 bg-terminal-bg p-1 rounded border border-terminal-border text-xs">
          <button
            type="button"
            onClick={() => {
              setMode("login");
              setError(null);
            }}
            className={`flex-1 py-1.5 rounded font-medium ${
              mode === "login" ? "bg-terminal-surface text-white" : "text-terminal-muted"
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
            className={`flex-1 py-1.5 rounded font-medium ${
              mode === "bootstrap" ? "bg-terminal-surface text-white" : "text-terminal-muted"
            }`}
          >
            First-Time Setup
          </button>
        </div>

        {error && (
          <div className="text-xs rounded border border-rose-500/40 bg-rose-500/10 text-rose-200 px-3 py-2">
            {error}
          </div>
        )}
        {info && (
          <div className="text-xs rounded border border-sky-500/40 bg-sky-500/10 text-sky-200 px-3 py-2">
            {info}
          </div>
        )}

        {mode === "login" ? (
          <form onSubmit={handleLogin} className="space-y-3">
            <div>
              <label className="block text-xs text-slate-300 mb-1">Username or Email</label>
              <input
                type="text"
                required
                value={identifier}
                onChange={(e) => setIdentifier(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="admin_trader"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-300 mb-1">Password</label>
              <input
                type="password"
                required
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="••••••••••••"
              />
            </div>
            {(needsMfa || mfaCode) && (
              <div>
                <label className="block text-xs text-slate-300 mb-1">MFA TOTP Code</label>
                <input
                  type="text"
                  inputMode="numeric"
                  maxLength={6}
                  value={mfaCode}
                  onChange={(e) => setMfaCode(e.target.value)}
                  className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm font-mono text-white focus:outline-none focus:border-sky-500"
                  placeholder="123456"
                />
              </div>
            )}
            <button
              type="submit"
              disabled={submitting}
              className="w-full flex items-center justify-center gap-2 rounded bg-sky-600 hover:bg-sky-500 disabled:opacity-60 text-white text-sm font-medium py-2 transition-colors"
            >
              <Lock className="w-4 h-4" />
              <span>{submitting ? "Authenticating..." : "Sign In to Terminal"}</span>
            </button>
          </form>
        ) : (
          <form onSubmit={handleBootstrap} className="space-y-3">
            <div>
              <label className="block text-xs text-slate-300 mb-1">Email</label>
              <input
                type="email"
                required
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="trader@example.com"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-300 mb-1">Username</label>
              <input
                type="text"
                required
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="primary_trader"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-300 mb-1">Full Name</label>
              <input
                type="text"
                required
                value={fullName}
                onChange={(e) => setFullName(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="Primary Trader"
              />
            </div>
            <div>
              <label className="block text-xs text-slate-300 mb-1">Password (min 12 chars)</label>
              <input
                type="password"
                required
                minLength={12}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="w-full rounded border border-terminal-border bg-terminal-bg px-3 py-2 text-sm text-white focus:outline-none focus:border-sky-500"
                placeholder="Minimum 12 characters"
              />
            </div>
            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded bg-emerald-600 hover:bg-emerald-500 disabled:opacity-60 text-white text-sm font-medium py-2 transition-colors"
            >
              {submitting ? "Initializing..." : "Initialize Primary Admin"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
