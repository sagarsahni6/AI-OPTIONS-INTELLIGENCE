"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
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

interface ComplianceStatus {
  live_execution_permitted: boolean;
  blockers: string[];
  checks: Array<{
    check_code: string;
    description: string;
    is_satisfied: boolean;
    evidence_note: string | null;
  }>;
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
  const [compliance, setCompliance] = useState<ComplianceStatus | null>(null);
  const [selectedProfile, setSelectedProfile] = useState(PROFILES[0]);
  const [modelId, setModelId] = useState("");
  const [discoveredModels, setDiscoveredModels] = useState<string[]>([]);
  const [syncingModels, setSyncingModels] = useState(false);
  const [tradingModeInput, setTradingModeInput] = useState<"PAPER" | "LIVE_APPROVAL_REQUIRED">("PAPER");
  const [brokerAdapterInput, setBrokerAdapterInput] = useState<"mock" | "angel_one">("mock");
  const [liveEnabledInput, setLiveEnabledInput] = useState(false);
  const [confirmModeSwitch, setConfirmModeSwitch] = useState(false);
  const [modeReason, setModeReason] = useState("Operator mode switch via Terminal UI");
  const [mfaSecret, setMfaSecret] = useState<string | null>(null);
  const [mfaCode, setMfaCode] = useState("");
  const [brokerConfigured, setBrokerConfigured] = useState(false);
  const [vaultClientMasked, setVaultClientMasked] = useState<string | null>(null);
  const [activeClientMasked, setActiveClientMasked] = useState<string | null>(null);
  const [verifyingBroker, setVerifyingBroker] = useState(false);
  const [apiKey, setApiKey] = useState("");
  const [clientId, setClientId] = useState("");
  const [pin, setPin] = useState("");
  const [totpSecret, setTotpSecret] = useState("");
  const [staticIp, setStaticIp] = useState("");
  const [evidenceNotes, setEvidenceNotes] = useState<Record<string, string>>({});
  const [tgEnabled, setTgEnabled] = useState(false);
  const [tgBotToken, setTgBotToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [tgWebhookSecret, setTgWebhookSecret] = useState("");
  const [tgTokenSet, setTgTokenSet] = useState(false);
  const [smartChaseEnabled, setSmartChaseEnabled] = useState(true);
  const [adaptiveLearningEnabled, setAdaptiveLearningEnabled] = useState(true);
  const [authenticated, setAuthenticated] = useState(true);
  const [message, setMessage] = useState<string | null>(null);

  useEffect(() => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) return;
    apiRequest<AIHealth>("/ai/health").then(setAiHealth).catch(() => {});
    apiRequest<{
      profiles: ModelProfileRow[];
      discovered_models?: Array<{ model_id: string }>;
    }>("/ai/models")
      .then((res) => {
        setProfiles(res.profiles);
        if (res.discovered_models) {
          setDiscoveredModels(res.discovered_models.map((m) => m.model_id));
        }
      })
      .catch(() => {});
    apiRequest<{
      trading_mode?: "PAPER" | "LIVE_APPROVAL_REQUIRED";
      broker_adapter?: "mock" | "angel_one";
      live_execution_enabled?: boolean;
    }>("/system/readiness")
      .then((r) => {
        if (r.trading_mode) setTradingModeInput(r.trading_mode);
        if (r.broker_adapter) setBrokerAdapterInput(r.broker_adapter);
        if (typeof r.live_execution_enabled === "boolean") {
          setLiveEnabledInput(r.live_execution_enabled);
        }
      })
      .catch(() => {});
    apiRequest<ComplianceStatus>("/compliance/status").then(setCompliance).catch(() => {});
    apiRequest<{
      configured: boolean;
      vault_client_id_masked?: string | null;
      active_client_id_masked?: string | null;
    }>("/compliance/broker-credentials")
      .then((r) => {
        setBrokerConfigured(r.configured);
        setVaultClientMasked(r.vault_client_id_masked ?? null);
        setActiveClientMasked(r.active_client_id_masked ?? null);
      })
      .catch(() => {});
    apiRequest<{
      telegram_enabled: boolean;
      telegram_bot_token_configured: boolean;
      telegram_chat_id: string;
      smart_limit_chase_enabled: boolean;
      adaptive_learning_enabled: boolean;
    }>("/system/integrations/settings")
      .then((cfg) => {
        setTgEnabled(cfg.telegram_enabled);
        setTgTokenSet(cfg.telegram_bot_token_configured);
        setTgChatId(cfg.telegram_chat_id || "");
        setSmartChaseEnabled(cfg.smart_limit_chase_enabled);
        setAdaptiveLearningEnabled(cfg.adaptive_learning_enabled);
      })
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

  async function saveBrokerCreds(e: React.FormEvent) {
    e.preventDefault();
    setMessage(null);
    try {
      await apiRequest("/compliance/broker-credentials", {
        method: "PUT",
        body: JSON.stringify({
          api_key: apiKey,
          client_id: clientId,
          password_or_pin: pin,
          totp_secret: totpSecret,
          static_ip_registered: staticIp,
        }),
      });
      const st = await apiRequest<{
        configured: boolean;
        vault_client_id_masked?: string | null;
        active_client_id_masked?: string | null;
      }>("/compliance/broker-credentials");
      setBrokerConfigured(st.configured);
      setVaultClientMasked(st.vault_client_id_masked ?? null);
      setActiveClientMasked(st.active_client_id_masked ?? null);
      setApiKey("");
      setClientId("");
      setPin("");
      setTotpSecret("");
      setMessage("Angel One SmartAPI credentials encrypted and stored server-side.");
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "Failed to save broker credentials");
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

  async function attestCompliance(checkCode: string, satisfied: boolean) {
    setMessage(null);
    const note = (evidenceNotes[checkCode] || "").trim() || (satisfied ? "Verified by admin" : "Reset pending review");
    try {
      await apiRequest("/compliance/attest", {
        method: "POST",
        body: JSON.stringify({
          check_code: checkCode,
          is_satisfied: satisfied,
          evidence_note: note,
        }),
      });
      const updated = await apiRequest<ComplianceStatus>("/compliance/status");
      setCompliance(updated);
      setMessage(`Compliance check ${checkCode} updated (${satisfied ? "VERIFIED" : "PENDING"}).`);
    } catch (err) {
      setMessage(err instanceof Error ? err.message : "Compliance attestation failed");
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Model, Broker & Security Settings"
          subtitle="NVIDIA NIM model profiles, encrypted SmartAPI storage, TOTP MFA, and SEBI/NSE compliance gate"
        />

        {!authenticated && (
          <NoticeBanner
            message="Sign in on /login to configure AI models, broker vault, MFA, and compliance checks."
            tone="warning"
          />
        )}

        {message && <NoticeBanner message={message} tone="info" />}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <div className="terminal-card p-4 space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-terminal-text">
                Hosted NVIDIA NIM Routing
              </h2>
              <span className="text-[11px] font-mono font-semibold px-2 py-0.5 rounded border border-amber-200 bg-amber-50 text-amber-800">
                {aiHealth?.status || "CHECK LOGIN"}
              </span>
            </div>
            <div className="text-xs font-mono text-terminal-muted">
              Endpoint: {aiHealth?.base_url || "https://integrate.api.nvidia.com/v1"}
            </div>

            <form onSubmit={saveModelConfig} className="space-y-2.5 text-xs">
              <div className="flex items-center justify-between gap-2 pb-1">
                <span className="text-[11px] font-mono text-terminal-muted">
                  Verified Catalog: {discoveredModels.length} model(s)
                </span>
                <button
                  type="button"
                  disabled={syncingModels}
                  onClick={async () => {
                    setSyncingModels(true);
                    setMessage(null);
                    try {
                      const res = await apiRequest<{
                        synced_count: number;
                        models: Array<{ model_id: string }>;
                      }>("/ai/models/sync", { method: "POST" });
                      setDiscoveredModels(res.models.map((m) => m.model_id));
                      setMessage(`Synced ${res.synced_count} verified NVIDIA NIM models.`);
                    } catch (err) {
                      setMessage(err instanceof Error ? err.message : "NIM model sync failed");
                    } finally {
                      setSyncingModels(false);
                    }
                  }}
                  className="px-2.5 py-1 rounded border border-sky-200 bg-sky-50 hover:bg-sky-100 text-[11px] font-semibold text-sky-800"
                >
                  {syncingModels ? "Syncing..." : "Sync NIM /v1/models"}
                </button>
              </div>
              {discoveredModels.length > 0 && (
                <div>
                  <label
                    htmlFor="settings-verified-model"
                    className="block font-medium text-terminal-secondary mb-1"
                  >
                    Quick Pick Verified Model
                  </label>
                  <select
                    id="settings-verified-model"
                    value={discoveredModels.includes(modelId) ? modelId : ""}
                    onChange={(e) => {
                      if (e.target.value) setModelId(e.target.value);
                    }}
                    className="terminal-input w-full font-mono"
                  >
                    <option value="">-- Choose from discovered NIM catalog --</option>
                    {discoveredModels.map((mid) => (
                      <option key={mid} value={mid}>
                        {mid}
                      </option>
                    ))}
                  </select>
                </div>
              )}
              <div>
                <label
                  htmlFor="settings-profile"
                  className="block font-medium text-terminal-secondary mb-1"
                >
                  Model Profile
                </label>
                <select
                  id="settings-profile"
                  value={selectedProfile}
                  onChange={(e) => setSelectedProfile(e.target.value)}
                  className="terminal-input w-full font-mono"
                >
                  {PROFILES.map((p) => (
                    <option key={p} value={p}>
                      {p}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label
                  htmlFor="settings-model-id"
                  className="block font-medium text-terminal-secondary mb-1"
                >
                  Active NIM Model ID
                </label>
                <input
                  id="settings-model-id"
                  type="text"
                  required
                  value={modelId}
                  onChange={(e) => setModelId(e.target.value)}
                  placeholder="Model ID from GET /v1/models"
                  className="terminal-input w-full font-mono"
                />
              </div>
              <button
                type="submit"
                className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-semibold shadow-panel transition-colors"
              >
                Save Model Profile
              </button>
            </form>

            {profiles.length > 0 && (
              <div className="border-t border-terminal-border pt-2.5 space-y-1.5 text-xs font-mono">
                {profiles.map((p) => {
                  const prov = (p as { provider?: string }).provider || "nvidia_nim";
                  return (
                    <div key={p.profile_name} className="flex justify-between gap-2">
                      <span className="text-terminal-muted">
                        {p.profile_name} <span className="text-[10px] text-emerald-700">[{prov}]</span>
                      </span>
                      <span className="text-sky-700 font-semibold">{p.model_id}</span>
                    </div>
                  );
                })}
              </div>
            )}
            <MLAndMultiProviderPanel
              selectedProfile={selectedProfile}
              onSaved={() => {
                setMessage("Multi-provider model profile updated.");
              }}
            />
          </div>

          <div className="terminal-card p-4 space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-terminal-text">
                Angel One SmartAPI Vault
              </h2>
              <span
                className={`text-[11px] font-mono font-semibold px-2 py-0.5 rounded border ${
                  brokerConfigured
                    ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                    : "bg-sky-50 border-sky-200 text-sky-800"
                }`}
              >
                {brokerConfigured ? "ENCRYPTED ON SERVER" : "USING .ENV"}
              </span>
            </div>
            <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono text-terminal-muted">
              <span>
                Active Client: {activeClientMasked ?? "N/A"}
                {vaultClientMasked ? ` · Vault: ${vaultClientMasked}` : ""}
              </span>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  disabled={verifyingBroker}
                  onClick={async () => {
                    setVerifyingBroker(true);
                    setMessage(null);
                    try {
                      const res = await apiRequest<{
                        authenticated: boolean;
                        client_id_masked?: string | null;
                        detail: string;
                      }>("/compliance/broker-credentials/verify", { method: "POST" });
                      setMessage(
                        `SmartAPI Verification (${res.client_id_masked ?? "N/A"}): ${res.detail}`
                      );
                    } catch (err) {
                      setMessage(err instanceof Error ? err.message : "Verification failed");
                    } finally {
                      setVerifyingBroker(false);
                    }
                  }}
                  className="px-2 py-1 rounded border border-sky-200 bg-sky-50 hover:bg-sky-100 text-sky-800 font-semibold"
                >
                  {verifyingBroker ? "Verifying..." : "Verify SmartAPI Login"}
                </button>
                {brokerConfigured && (
                  <button
                    type="button"
                    onClick={async () => {
                      setMessage(null);
                      try {
                        const res = await apiRequest<{ active_client_id_masked?: string | null }>(
                          "/compliance/broker-credentials",
                          { method: "DELETE" }
                        );
                        setBrokerConfigured(false);
                        setVaultClientMasked(null);
                        setActiveClientMasked(res.active_client_id_masked ?? null);
                        setMessage("Cleared DB Vault override; reverted to .env SmartAPI credentials.");
                      } catch (err) {
                        setMessage(err instanceof Error ? err.message : "Failed to clear vault");
                      }
                    }}
                    className="px-2 py-1 rounded border border-amber-200 bg-amber-50 hover:bg-amber-100 text-amber-800 font-semibold"
                  >
                    Use .env
                  </button>
                )}
              </div>
            </div>
            <form
              onSubmit={saveBrokerCreds}
              autoComplete="off"
              className="grid grid-cols-2 gap-2 text-xs font-mono"
            >
              <input
                type="password"
                required
                autoComplete="new-password"
                aria-label="SmartAPI Key"
                placeholder="SmartAPI Key"
                value={apiKey}
                onChange={(e) => setApiKey(e.target.value)}
                className="terminal-input"
              />
              <input
                type="text"
                required
                autoComplete="off"
                name="angel_client_code"
                aria-label="Client ID"
                placeholder="Client ID (e.g. AACI050181)"
                value={clientId}
                onChange={(e) => setClientId(e.target.value)}
                className="terminal-input"
              />
              <input
                type="password"
                required
                autoComplete="new-password"
                aria-label="PIN or Password"
                placeholder="PIN / Password"
                value={pin}
                onChange={(e) => setPin(e.target.value)}
                className="terminal-input"
              />
              <input
                type="password"
                required
                autoComplete="new-password"
                aria-label="TOTP Secret"
                placeholder="TOTP Secret"
                value={totpSecret}
                onChange={(e) => setTotpSecret(e.target.value)}
                className="terminal-input"
              />
              <input
                type="text"
                required
                autoComplete="off"
                aria-label="Whitelisted Static IPv4"
                placeholder="Whitelisted Static IPv4"
                value={staticIp}
                onChange={(e) => setStaticIp(e.target.value)}
                className="col-span-2 terminal-input"
              />
              <button
                type="submit"
                className="col-span-2 px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-sans font-semibold shadow-panel transition-colors"
              >
                Encrypt &amp; Store Credentials
              </button>
            </form>

            <div className="border-t border-terminal-border pt-3 space-y-2">
              <h3 className="text-xs font-semibold text-terminal-text">
                TOTP Multi-Factor Authentication
              </h3>
              <button
                type="button"
                onClick={startMfaSetup}
                className="px-3 py-1.5 rounded-md bg-emerald-700 hover:bg-emerald-800 text-white text-xs font-semibold shadow-panel transition-colors"
              >
                Generate MFA Secret
              </button>
              {mfaSecret && (
                <form onSubmit={verifyMfa} className="space-y-2 text-xs">
                  <div className="font-mono bg-amber-50 p-2 rounded border border-amber-200 text-amber-900">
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
                      className="flex-1 terminal-input font-mono"
                    />
                    <button
                      type="submit"
                      className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-semibold shadow-panel transition-colors"
                    >
                      Verify
                    </button>
                  </div>
                </form>
              )}
            </div>
          </div>
        </div>

        <div className="terminal-card p-4 space-y-3">
          <div className="flex items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-terminal-text">
                Execution Mode &amp; Broker Adapter Switcher
              </h2>
              <p className="text-xs text-terminal-muted">
                LIVE_APPROVAL_REQUIRED + angel_one requires Admin role, Vault credentials, and all SEBI/NSE checks verified.
              </p>
            </div>
            <span className="text-[11px] font-mono font-semibold px-2 py-0.5 rounded border border-sky-200 bg-sky-50 text-sky-800">
              {tradingModeInput} / {brokerAdapterInput.toUpperCase()}
            </span>
          </div>
          <div className="grid sm:grid-cols-4 gap-2.5 text-xs font-mono items-end">
            <label className="space-y-1">
              <span className="text-terminal-muted block font-sans">Trading Mode</span>
              <select
                aria-label="Runtime trading mode"
                value={tradingModeInput}
                onChange={(e) =>
                  setTradingModeInput(e.target.value as "PAPER" | "LIVE_APPROVAL_REQUIRED")
                }
                className="terminal-input w-full"
              >
                <option value="PAPER">PAPER</option>
                <option value="LIVE_APPROVAL_REQUIRED">LIVE_APPROVAL_REQUIRED</option>
              </select>
            </label>
            <label className="space-y-1">
              <span className="text-terminal-muted block font-sans">Broker Adapter</span>
              <select
                aria-label="Broker adapter"
                value={brokerAdapterInput}
                onChange={(e) => setBrokerAdapterInput(e.target.value as "mock" | "angel_one")}
                className="terminal-input w-full"
              >
                <option value="mock">mock (Simulated)</option>
                <option value="angel_one">angel_one (SmartAPI)</option>
              </select>
            </label>
            <label className="flex items-center gap-2 text-terminal-secondary pb-2 font-sans cursor-pointer">
              <input
                type="checkbox"
                checked={liveEnabledInput}
                onChange={(e) => setLiveEnabledInput(e.target.checked)}
              />
              <span>Enable Live Execution</span>
            </label>
            <label className="flex items-center gap-2 text-terminal-secondary pb-2 font-sans cursor-pointer">
              <input
                type="checkbox"
                checked={confirmModeSwitch}
                onChange={(e) => setConfirmModeSwitch(e.target.checked)}
              />
              <span>Confirm Switch</span>
            </label>
            <input
              type="text"
              aria-label="Mode switch audit reason"
              value={modeReason}
              onChange={(e) => setModeReason(e.target.value)}
              placeholder="Audit reason..."
              className="terminal-input sm:col-span-3"
            />
            <button
              type="button"
              onClick={async () => {
                setMessage(null);
                try {
                  const res = await apiRequest<{
                    trading_mode: string;
                    broker_adapter: string;
                    live_execution_enabled: boolean;
                  }>("/system/mode", {
                    method: "POST",
                    body: JSON.stringify({
                      trading_mode: tradingModeInput,
                      broker_adapter: brokerAdapterInput,
                      live_execution_enabled: liveEnabledInput,
                      confirmed: confirmModeSwitch,
                      reason: modeReason,
                    }),
                  });
                  setConfirmModeSwitch(false);
                  setMessage(
                    `Runtime updated -> ${res.trading_mode} (${res.broker_adapter}, live=${res.live_execution_enabled})`
                  );
                } catch (err) {
                  setMessage(err instanceof Error ? err.message : "Mode switch blocked");
                }
              }}
              className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-sans font-semibold shadow-panel"
            >
              Apply Execution Mode
            </button>
          </div>
        </div>

        <div className="terminal-card p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 className="text-sm font-semibold text-terminal-text">
                Institutional Automation, History Recorder &amp; Telegram Alerts
              </h2>
              <p className="text-xs text-terminal-muted">
                Configure Telegram one-tap paper exit / alert webhooks, Smart Mid-Price Limit Chaser, and Closed-Loop Learning.
              </p>
            </div>
            <span className="text-[10px] font-mono px-2 py-0.5 rounded border border-terminal-border bg-terminal-surface text-terminal-secondary">
              {tgEnabled && tgTokenSet ? "TELEGRAM ACTIVE" : "TELEGRAM OPTIONAL"}
            </span>
          </div>
          <div className="grid sm:grid-cols-4 gap-2.5 text-xs font-mono">
            <label className="space-y-1">
              <span className="text-[11px] text-terminal-muted block font-sans">
                Bot Token {tgTokenSet ? "(configured)" : ""}
              </span>
              <input
                type="password"
                value={tgBotToken}
                onChange={(e) => setTgBotToken(e.target.value)}
                placeholder="123456:ABC..."
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1">
              <span className="text-[11px] text-terminal-muted block font-sans">Telegram Chat ID</span>
              <input
                type="text"
                value={tgChatId}
                onChange={(e) => setTgChatId(e.target.value)}
                placeholder="-100..."
                className="terminal-input w-full"
              />
            </label>
            <label className="space-y-1 sm:col-span-2">
              <span className="text-[11px] text-terminal-muted block font-sans">Webhook Secret</span>
              <input
                type="password"
                value={tgWebhookSecret}
                onChange={(e) => setTgWebhookSecret(e.target.value)}
                placeholder="Optional X-Telegram-Bot-Api-Secret-Token"
                className="terminal-input w-full"
              />
            </label>
          </div>
          <div className="flex flex-wrap items-center gap-4 text-xs">
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={tgEnabled}
                onChange={(e) => setTgEnabled(e.target.checked)}
              />
              <span>Enable Telegram Alerts</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={smartChaseEnabled}
                onChange={(e) => setSmartChaseEnabled(e.target.checked)}
              />
              <span>Smart Mid-Price Limit Chaser</span>
            </label>
            <label className="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                type="checkbox"
                checked={adaptiveLearningEnabled}
                onChange={(e) => setAdaptiveLearningEnabled(e.target.checked)}
              />
              <span>Closed-Loop Self-Learning Calibration</span>
            </label>
          </div>
          <div className="flex flex-wrap gap-2 text-xs">
            <button
              type="button"
              onClick={async () => {
                setMessage(null);
                try {
                  const res = await apiRequest<{ telegram_enabled: boolean; telegram_bot_token_configured: boolean }>(
                    "/system/integrations/settings",
                    {
                      method: "PUT",
                      body: JSON.stringify({
                        telegram_enabled: tgEnabled,
                        telegram_bot_token: tgBotToken || undefined,
                        telegram_chat_id: tgChatId,
                        telegram_webhook_secret: tgWebhookSecret || undefined,
                        smart_limit_chase_enabled: smartChaseEnabled,
                        adaptive_learning_enabled: adaptiveLearningEnabled,
                      }),
                    }
                  );
                  setTgTokenSet(res.telegram_bot_token_configured);
                  setTgBotToken("");
                  setTgWebhookSecret("");
                  setMessage("Advanced integration settings saved cleanly.");
                } catch (err) {
                  setMessage(err instanceof Error ? err.message : "Failed to save integration settings");
                }
              }}
              className="px-3 py-1.5 rounded-md bg-sky-700 hover:bg-sky-800 text-white font-semibold"
            >
              Save Automation &amp; Telegram Settings
            </button>
            <button
              type="button"
              onClick={async () => {
                setMessage(null);
                try {
                  await apiRequest("/notifications/telegram/test", { method: "POST" });
                  setMessage("Test alert dispatched via Telegram.");
                } catch (err) {
                  setMessage(err instanceof Error ? err.message : "Telegram test failed");
                }
              }}
              className="px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-terminal-secondary font-semibold"
            >
              Send Test Telegram Alert
            </button>
            <button
              type="button"
              onClick={async () => {
                setMessage(null);
                try {
                  const res = await apiRequest<{ contracts_saved: number }>("/market/history/record-now", {
                    method: "POST",
                  });
                  setMessage(`Recorded ${res.contracts_saved} live option-chain bars into history.`);
                } catch (err) {
                  setMessage(err instanceof Error ? err.message : "History recording failed");
                }
              }}
              className="px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-terminal-secondary font-semibold"
            >
              Capture Option History Snapshot
            </button>
            <button
              type="button"
              onClick={async () => {
                setMessage(null);
                try {
                  const res = await apiRequest<{ synced_expiries_added: number }>(
                    "/intel/events/sync-expiry-calendar",
                    { method: "POST" }
                  );
                  setMessage(`Synced ${res.synced_expiries_added} NSE expiry calendar events.`);
                } catch (err) {
                  setMessage(err instanceof Error ? err.message : "Calendar sync failed");
                }
              }}
              className="px-3 py-1.5 rounded-md border border-terminal-border-strong bg-terminal-panel hover:bg-terminal-surface text-terminal-secondary font-semibold"
            >
              Sync NSE Expiry Calendar
            </button>
          </div>
        </div>

        {compliance && (
          <div className="terminal-card p-4 space-y-3">
            <div className="flex items-center justify-between gap-2">
              <h2 className="text-sm font-semibold text-terminal-text">
                SEBI / NSE Compliance Gate (NSE/INSP/77559)
              </h2>
              <span
                className={`text-xs font-mono font-semibold px-2 py-0.5 rounded border ${
                  compliance.live_execution_permitted
                    ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                    : "bg-rose-50 border-rose-200 text-rose-800"
                }`}
              >
                {compliance.live_execution_permitted ? "LIVE PERMITTED" : "LIVE LOCKED"}
              </span>
            </div>
            <div className="grid sm:grid-cols-2 gap-2.5 text-xs">
              {compliance.checks.map((chk) => (
                <div
                  key={chk.check_code}
                  className="rounded-md border border-terminal-border bg-terminal-bg p-3 space-y-2"
                >
                  <div className="flex justify-between font-mono font-semibold">
                    <span className="text-terminal-text">{chk.check_code}</span>
                    <span className={chk.is_satisfied ? "text-emerald-700" : "text-amber-700"}>
                      {chk.is_satisfied ? "VERIFIED" : "PENDING"}
                    </span>
                  </div>
                  <p className="text-terminal-muted">{chk.description}</p>
                  <div className="flex items-center gap-1.5 pt-1">
                    <input
                      type="text"
                      value={evidenceNotes[chk.check_code] ?? chk.evidence_note ?? ""}
                      onChange={(e) =>
                        setEvidenceNotes((prev) => ({ ...prev, [chk.check_code]: e.target.value }))
                      }
                      placeholder="Verification evidence note..."
                      aria-label={`Evidence for ${chk.check_code}`}
                      className="terminal-input flex-1 text-[11px] font-mono"
                    />
                    <button
                      type="button"
                      onClick={() => attestCompliance(chk.check_code, !chk.is_satisfied)}
                      className={`px-2 py-1 rounded text-[11px] font-semibold text-white shrink-0 ${
                        chk.is_satisfied
                          ? "bg-amber-700 hover:bg-amber-800"
                          : "bg-emerald-700 hover:bg-emerald-800"
                      }`}
                    >
                      {chk.is_satisfied ? "Revoke" : "Verify"}
                    </button>
                  </div>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </AppShell>
  );
}

interface MLArtifactInfo {
  model_active: boolean;
  model_version?: string;
  oos_roc_auc?: number | null;
  brier_score?: number | null;
  sample_count?: number | null;
}

interface HealthExtended {
  providers?: Record<string, boolean>;
  two_tier_fast_mode?: boolean;
  model_health?: Record<string, { latency_ms?: number; failures?: number; calls?: number }>;
  ml_status?: Record<string, MLArtifactInfo>;
}

function MLAndMultiProviderPanel({
  selectedProfile,
  onSaved,
}: {
  selectedProfile: string;
  onSaved: () => void;
}) {
  const [extHealth, setExtHealth] = useState<HealthExtended | null>(null);
  const [trainingMl, setTrainingMl] = useState(false);
  const [mlNote, setMlNote] = useState<string | null>(null);
  const [providerChoice, setProviderChoice] = useState<string>("nvidia_nim");
  const [overrideModelId, setOverrideModelId] = useState<string>("");

  useEffect(() => {
    apiRequest<HealthExtended>("/ai/health")
      .then(setExtHealth)
      .catch(() => {});
  }, []);

  const trainMl = async () => {
    setTrainingMl(true);
    setMlNote(null);
    try {
      const res = await apiRequest<Record<string, unknown>>("/ai/ml/train", { method: "POST" });
      setMlNote(`Walk-forward training completed: ${JSON.stringify(res)}`);
      const refreshed = await apiRequest<HealthExtended>("/ai/health");
      setExtHealth(refreshed);
    } catch (err) {
      setMlNote(err instanceof Error ? err.message : "ML training failed");
    } finally {
      setTrainingMl(false);
    }
  };

  const assignProviderModel = async () => {
    if (!overrideModelId.trim()) return;
    setMlNote(null);
    try {
      await apiRequest("/ai/models/config", {
        method: "PUT",
        body: JSON.stringify({
          profile_name: selectedProfile,
          provider: providerChoice,
          model_id: overrideModelId.trim(),
        }),
      });
      setOverrideModelId("");
      onSaved();
    } catch (err) {
      setMlNote(err instanceof Error ? err.message : "Provider model update failed");
    }
  };

  return (
    <div className="border-t border-terminal-border pt-3 space-y-2.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-terminal-text">Multi-Provider &amp; LightGBM Meta-Models</span>
        {extHealth?.two_tier_fast_mode && (
          <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-emerald-50 border border-emerald-200 text-emerald-800">
            TWO-TIER FAST MODE
          </span>
        )}
      </div>

      {extHealth?.providers && (
        <div className="flex flex-wrap gap-1.5 text-[10px] font-mono">
          {Object.entries(extHealth.providers).map(([prov, ok]) => (
            <span
              key={prov}
              className={`px-1.5 py-0.5 rounded border ${
                ok
                  ? "bg-emerald-50 border-emerald-200 text-emerald-800"
                  : "bg-slate-50 border-slate-200 text-slate-500"
              }`}
            >
              {prov}: {ok ? "READY" : "OFF"}
            </span>
          ))}
        </div>
      )}

      <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5">
        <select
          aria-label="Provider"
          value={providerChoice}
          onChange={(e) => setProviderChoice(e.target.value)}
          className="terminal-input font-mono text-[11px]"
        >
          <option value="nvidia_nim">nvidia_nim</option>
          <option value="gemini">gemini</option>
          <option value="openai">openai</option>
          <option value="anthropic">anthropic</option>
          <option value="openrouter">openrouter</option>
        </select>
        <input
          type="text"
          value={overrideModelId}
          onChange={(e) => setOverrideModelId(e.target.value)}
          placeholder="Provider model ID..."
          className="terminal-input font-mono text-[11px]"
        />
        <button
          type="button"
          onClick={() => void assignProviderModel()}
          className="px-2 py-1 rounded border border-sky-300 bg-sky-50 hover:bg-sky-100 text-sky-900 font-semibold text-[11px]"
        >
          Route {selectedProfile}
        </button>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
        <div className="text-[11px] font-mono text-terminal-muted space-y-0.5">
          {extHealth?.ml_status
            ? Object.entries(extHealth.ml_status).map(([name, info]) => (
                <div key={name}>
                  {name}: {info.model_active ? "ACTIVE" : "UNTRAINED"}
                  {typeof info.oos_roc_auc === "number" ? ` · OOS AUC ${info.oos_roc_auc.toFixed(3)}` : ""}
                  {typeof info.sample_count === "number" ? ` · n=${info.sample_count}` : ""}
                </div>
              ))
            : "Checking LightGBM artifacts..."}
        </div>
        <button
          type="button"
          disabled={trainingMl}
          onClick={() => void trainMl()}
          className="px-2.5 py-1 rounded bg-emerald-700 hover:bg-emerald-800 text-white text-[11px] font-semibold disabled:opacity-50"
        >
          {trainingMl ? "Training..." : "Train & Walk-Forward ML"}
        </button>
      </div>
      {mlNote && <div className="text-[11px] font-mono text-sky-800 break-words">{mlNote}</div>}
    </div>
  );
}
