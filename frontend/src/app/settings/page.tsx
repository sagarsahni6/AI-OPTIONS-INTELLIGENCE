"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface ModelProfileRow {
  profile_name: string;
  provider: string;
  model_id: string;
  temperature: string;
  max_tokens: number;
  is_active: boolean;
}

interface AIHealth {
  provider: string;
  base_url: string;
  api_key_configured: boolean;
  circuit_breaker_open: boolean;
  status: string;
}

const PROFILES = [
  "PRIMARY_REASONING",
  "FAST_ANALYTICAL",
  "INDEPENDENT_REVIEWER",
  "FALLBACK",
];

export default function SettingsPage() {
  const [aiHealth, setAiHealth] = useState<AIHealth | null>(null);
  const [profiles, setProfiles] = useState<ModelProfileRow[]>([]);
  const [selectedProfile, setSelectedProfile] = useState(PROFILES[0]);
  const [modelId, setModelId] = useState("");
  const [mfaSecret, setMfaSecret] = useState<string | null>(null);
  const [mfaCode, setMfaCode] = useState("");
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) return;
    apiRequest<AIHealth>("/ai/health").then(setAiHealth).catch(() => {});
    apiRequest<{ profiles: ModelProfileRow[] }>("/ai/models")
      .then((res) => setProfiles(res.profiles))
      .catch(() => {});
  }, []);

  async function saveModelConfig(e: React.FormEvent) {
    e.preventDefault();
    setMessage(null);
    try {
      await apiRequest("/ai/models/config", {
        method: "PUT",
        body: JSON.stringify({
          profile_name: selectedProfile,
          model_id: modelId,
          temperature: "0.10",
          max_tokens: 1200,
        }),
      });
      const res = await apiRequest<{ profiles: ModelProfileRow[] }>("/ai/models");
      setProfiles(res.profiles);
      setMessage(`Updated ${selectedProfile} -> ${modelId}`);
      setModelId("");
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "Failed to save profile");
    }
  }

  async function startMfaSetup() {
    setMessage(null);
    try {
      const res = await apiRequest<{ secret: string }>("/auth/mfa/setup", { method: "POST" });
      setMfaSecret(res.secret);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "MFA setup error");
    }
  }

  async function verifyMfa(e: React.FormEvent) {
    e.preventDefault();
    try {
      await apiRequest("/auth/mfa/verify", {
        method: "POST",
        body: JSON.stringify({ code: mfaCode }),
      });
      setMessage("TOTP MFA enabled on your account.");
      setMfaSecret(null);
      setMfaCode("");
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "MFA verification failed");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <h1 className="text-lg font-semibold text-white">Model, Broker &amp; Security Settings</h1>
          <p className="text-xs text-terminal-muted">
            NVIDIA NIM model profiles, TOTP MFA enrollment, and compliance configuration
          </p>
        </div>

        {message && (
          <div className="rounded border border-sky-500/40 bg-sky-500/10 text-sky-200 px-3 py-2 text-xs">
            {message}
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-sm font-semibold text-white">Hosted NVIDIA NIM Routing</h2>
              <span className="text-[11px] font-mono text-amber-300">
                {aiHealth?.status || "CHECK LOGIN"}
              </span>
            </div>
            <div className="text-xs font-mono text-terminal-muted">
              Endpoint: {aiHealth?.base_url || "https://integrate.api.nvidia.com/v1"}
            </div>

            <form onSubmit={saveModelConfig} className="space-y-2.5 text-xs">
              <div>
                <label className="block text-slate-300 mb-1">Model Profile</label>
                <select
                  value={selectedProfile}
                  onChange={(e) => setSelectedProfile(e.target.value)}
                  className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-white font-mono"
                >
                  {PROFILES.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label className="block text-slate-300 mb-1">Active NIM Model ID</label>
                <input
                  type="text"
                  required
                  value={modelId}
                  onChange={(e) => setModelId(e.target.value)}
                  placeholder="e.g. model ID returned from GET /v1/models"
                  className="w-full rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 text-white font-mono"
                />
              </div>
              <button
                type="submit"
                className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-white font-medium"
              >
                Save Model Profile
              </button>
            </form>

            {profiles.length > 0 && (
              <div className="border-t border-terminal-border pt-2 space-y-1 text-xs font-mono">
                {profiles.map((p) => (
                  <div key={p.profile_name} className="flex justify-between">
                    <span className="text-terminal-muted">{p.profile_name}</span>
                    <span className="text-sky-300">{p.model_id}</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-3">
            <h2 className="text-sm font-semibold text-white">TOTP Multi-Factor Authentication</h2>
            <p className="text-xs text-terminal-muted">
              Protect account sessions and live approval confirmations with an authenticator app.
            </p>
            <button
              type="button"
              onClick={startMfaSetup}
              className="px-3 py-1.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-medium"
            >
              Generate MFA Secret
            </button>
            {mfaSecret && (
              <form onSubmit={verifyMfa} className="space-y-2 text-xs pt-2 border-t border-terminal-border">
                <div className="font-mono bg-terminal-bg p-2 rounded border border-terminal-border text-amber-300">
                  Secret: {mfaSecret}
                </div>
                <div className="flex gap-2">
                  <input
                    type="text"
                    required
                    maxLength={6}
                    value={mfaCode}
                    onChange={(e) => setMfaCode(e.target.value)}
                    placeholder="Enter 6-digit code"
                    className="flex-1 rounded border border-terminal-border bg-terminal-bg px-2.5 py-1.5 font-mono text-white"
                  />
                  <button
                    type="submit"
                    className="px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 text-white font-medium"
                  >
                    Verify &amp; Enable
                  </button>
                </div>
              </form>
            )}
          </div>
        </div>
      </div>
    </AppShell>
  );
}
