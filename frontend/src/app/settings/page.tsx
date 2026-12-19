"use client";

import React, { useCallback, useEffect, useMemo, useState } from "react";
import Link from "next/link";
import { AppShell } from "@/components/common/AppShell";
import { ConfirmAction } from "@/components/common/ConfirmAction";
import { NoticeBanner, PageHeader } from "@/components/common/TerminalUI";
import { Button, PanelError, SectionHeader, StatusPill } from "@/components/common/ui";
import { ApiError, apiRequest, getStoredAccessToken } from "@/lib/api";
import { formatInr } from "@/lib/format";
import { isOutcomeUnknownError } from "@/lib/outcomes";
import { useNow, usePolling } from "@/lib/polling";
import QRCode from "qrcode";
import type { UserProfile } from "@/types/trading";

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
    verified_at: string | null;
  }>;
}

interface SystemConfiguration {
  trading_mode: string;
  live_execution_enabled: boolean;
  broker_adapter: string;
  initial_capital_inr: string;
  default_risk_per_trade_pct: string;
  max_risk_per_trade_pct: string;
  daily_loss_limit_pct: string;
}

type TradingModeInput = "PAPER" | "LIVE_APPROVAL_REQUIRED";
type BrokerInput = "mock" | "angel_one";

interface ModeState {
  /** Raw server value — may be OFFLINE/BACKTEST, which this page cannot select. */
  tradingMode: string;
  brokerAdapter: string;
  liveEnabled: boolean;
}

const PROFILES = [
  "PRIMARY_REASONING",
  "FAST_ANALYTICAL",
  "INDEPENDENT_REVIEWER",
  "FALLBACK",
];

const DEFAULT_REASONS = new Set([
  "operator mode switch via terminal ui",
  "operator mode switch",
]);

const SECTION_NAV = [
  { id: "settings-models", label: "AI Models" },
  { id: "settings-broker", label: "Broker Vault & MFA" },
  { id: "settings-automation", label: "Automation & Telegram" },
  { id: "settings-compliance", label: "Compliance Gate" },
  { id: "settings-danger-zone", label: "Danger Zone: Live Execution" },
];

function isValidIpv4(value: string): boolean {
  const parts = value.trim().split(".");
  if (parts.length !== 4) return false;
  return parts.every(
    (p) =>
      /^\d{1,3}$/.test(p) &&
      Number(p) >= 0 &&
      Number(p) <= 255 &&
      // Reject leading zeros ("010") — ambiguous across parsers.
      String(Number(p)) === p
  );
}

function formatIstDateTime(iso: string | null | undefined): string {
  if (!iso) return "Unavailable";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Unavailable";
  return (
    new Intl.DateTimeFormat("en-IN", {
      timeZone: "Asia/Kolkata",
      day: "2-digit",
      month: "short",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    }).format(d) + " IST"
  );
}

function SignedOutSectionBanner() {
  return (
    <div
      role="alert"
      className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-warn-border bg-warn-bg text-warn px-3 py-2 text-xs font-medium"
    >
      <span>Signed out — this section is disabled. Sign in to make changes.</span>
      <Link href="/login?next=/settings" className="font-semibold underline shrink-0">
        Sign in →
      </Link>
    </div>
  );
}

export default function SettingsPage() {
  const [authenticated, setAuthenticated] = useState<boolean | null>(() =>
    typeof window === "undefined" ? null : Boolean(getStoredAccessToken())
  );
  const [profile, setProfile] = useState<UserProfile | null>(null);
  const [sectionErrors, setSectionErrors] = useState<Record<string, string>>({});
  const [sectionNotices, setSectionNotices] = useState<Record<string, string>>({});

  const [aiHealth, setAiHealth] = useState<AIHealth | null>(null);
  const [profiles, setProfiles] = useState<ModelProfileRow[]>([]);
  const [compliance, setCompliance] = useState<ComplianceStatus | null>(null);
  const [selectedProfile, setSelectedProfile] = useState(PROFILES[0]);
  const [modelId, setModelId] = useState("");
  const [temperature, setTemperature] = useState("0.10");
  const [maxTokens, setMaxTokens] = useState("1200");
  const [modelFieldError, setModelFieldError] = useState<string | null>(null);
  const [savingModel, setSavingModel] = useState(false);
  const [discoveredModels, setDiscoveredModels] = useState<string[]>([]);
  const [syncingModels, setSyncingModels] = useState(false);

  const [currentMode, setCurrentMode] = useState<ModeState | null>(null);
  const [tradingModeInput, setTradingModeInput] = useState<TradingModeInput>("PAPER");
  const [brokerAdapterInput, setBrokerAdapterInput] = useState<BrokerInput>("mock");
  const [liveEnabledInput, setLiveEnabledInput] = useState(false);
  const [modeReason, setModeReason] = useState("");
  const [modeReasonError, setModeReasonError] = useState<string | null>(null);
  const [systemConfig, setSystemConfig] = useState<SystemConfiguration | null>(null);
  const [stepUpCode, setStepUpCode] = useState("");
  const [stepUpVerifiedUntil, setStepUpVerifiedUntil] = useState<number | null>(null);
  const [stepUpError, setStepUpError] = useState<string | null>(null);
  const [verifyingStepUp, setVerifyingStepUp] = useState(false);
  const [showStepUp, setShowStepUp] = useState(false);
  const [modeConfirmOpen, setModeConfirmOpen] = useState(false);
  const [applyingMode, setApplyingMode] = useState(false);
  const now = useNow(1000);

  const [mfaSecret, setMfaSecret] = useState<string | null>(null);
  const [mfaUri, setMfaUri] = useState<string | null>(null);
  const [mfaQrDataUrl, setMfaQrDataUrl] = useState<string | null>(null);
  const [mfaSecretHidden, setMfaSecretHidden] = useState(false);
  const [mfaExpiresAt, setMfaExpiresAt] = useState<number | null>(null);
  const [mfaCode, setMfaCode] = useState("");
  const [mfaCurrentCode, setMfaCurrentCode] = useState("");
  const [needsCurrentCode, setNeedsCurrentCode] = useState(false);
  const [mfaError, setMfaError] = useState<string | null>(null);
  const [mfaBusy, setMfaBusy] = useState(false);
  const [copiedWhat, setCopiedWhat] = useState<string | null>(null);

  const [brokerConfigured, setBrokerConfigured] = useState(false);
  const [vaultClientMasked, setVaultClientMasked] = useState<string | null>(null);
  const [activeClientMasked, setActiveClientMasked] = useState<string | null>(null);
  const [verifyingBroker, setVerifyingBroker] = useState(false);
  const [savingBroker, setSavingBroker] = useState(false);
  const [apiKey, setApiKey] = useState("");
  const [clientId, setClientId] = useState("");
  const [pin, setPin] = useState("");
  const [totpSecret, setTotpSecret] = useState("");
  const [staticIp, setStaticIp] = useState("");
  const [staticIpError, setStaticIpError] = useState<string | null>(null);
  const [brokerMfaCode, setBrokerMfaCode] = useState("");
  const [brokerMfaError, setBrokerMfaError] = useState<string | null>(null);
  const [vaultDeleteOpen, setVaultDeleteOpen] = useState(false);
  const [vaultDeleteMfaCode, setVaultDeleteMfaCode] = useState("");
  const [vaultDeleteBusy, setVaultDeleteBusy] = useState(false);
  const [vaultDeleteError, setVaultDeleteError] = useState<string | null>(null);

  const [evidenceNotes, setEvidenceNotes] = useState<Record<string, string>>({});
  const [evidenceErrors, setEvidenceErrors] = useState<Record<string, string>>({});
  const [pendingAttest, setPendingAttest] = useState<{ checkCode: string; satisfied: boolean } | null>(null);
  const [attestingCode, setAttestingCode] = useState<string | null>(null);

  const [tgEnabled, setTgEnabled] = useState(false);
  const [tgDelivery, setTgDelivery] = useState<{
    telegram_warning: string | null;
    telegram_webhook_registered: boolean;
    pending_deliveries: number;
    dead_deliveries: number;
    last_delivered_at: string | null;
    last_error: string | null;
  } | null>(null);
  const [tgBotToken, setTgBotToken] = useState("");
  const [tgChatId, setTgChatId] = useState("");
  const [tgWebhookSecret, setTgWebhookSecret] = useState("");
  const [tgTokenSet, setTgTokenSet] = useState(false);
  const [tgDeliveryError, setTgDeliveryError] = useState<string | null>(null);
  const [smartChaseEnabled, setSmartChaseEnabled] = useState(true);
  const [adaptiveLearningEnabled, setAdaptiveLearningEnabled] = useState(true);
  const [automationBusy, setAutomationBusy] = useState<string | null>(null);

  const setSectionError = useCallback((section: string, message: string | null) => {
    setSectionErrors((prev) => {
      const next = { ...prev };
      if (message) next[section] = message;
      else delete next[section];
      return next;
    });
  }, []);

  const loadReadiness = useCallback(async () => {
    try {
      const r = await apiRequest<{
        trading_mode?: string;
        broker_adapter?: string;
        live_execution_enabled?: boolean;
      }>("/system/readiness");
      if (
        typeof r.trading_mode !== "string" ||
        !r.trading_mode ||
        typeof r.broker_adapter !== "string" ||
        typeof r.live_execution_enabled !== "boolean"
      ) {
        // Never fabricate PAPER/mock/live-off from a malformed payload (L7).
        setSectionError("mode", "Readiness returned an unexpected shape — current mode is unknown.");
        return;
      }
      const state: ModeState = {
        tradingMode: r.trading_mode,
        brokerAdapter: r.broker_adapter,
        liveEnabled: r.live_execution_enabled,
      };
      setCurrentMode(state);
      if (state.tradingMode === "PAPER" || state.tradingMode === "LIVE_APPROVAL_REQUIRED") {
        setTradingModeInput(state.tradingMode);
      }
      if (state.brokerAdapter === "mock" || state.brokerAdapter === "angel_one") {
        setBrokerAdapterInput(state.brokerAdapter);
      }
      setLiveEnabledInput(state.liveEnabled);
    } catch (e) {
      setSectionError("mode", e instanceof Error ? e.message : "Could not load current execution mode");
    }
  }, [setSectionError]);

  const refreshTgDelivery = useCallback(async () => {
    try {
      const r = await apiRequest<{
        telegram_warning: string | null;
        telegram_webhook_registered: boolean;
        pending_deliveries: number;
        dead_deliveries: number;
        last_delivered_at: string | null;
        last_error: string | null;
      }>("/notifications/channels/status");
      setTgDelivery(r);
      setTgDeliveryError(null);
    } catch (e) {
      setTgDeliveryError(
        e instanceof Error ? e.message : "Telegram delivery status could not be loaded"
      );
    }
  }, []);

  const setSectionNotice = useCallback((section: string, message: string | null) => {
    setSectionNotices((prev) => {
      const next = { ...prev };
      if (message) next[section] = message;
      else delete next[section];
      return next;
    });
  }, []);

  const loadCompliance = useCallback(async () => {
    const updated = await apiRequest<ComplianceStatus>("/compliance/status");
    setCompliance(updated);
    return updated;
  }, []);

  useEffect(() => {
    const hasToken = Boolean(getStoredAccessToken());
    setAuthenticated(hasToken);
    if (!hasToken) return;

    apiRequest<UserProfile>("/auth/me")
      .then(setProfile)
      .catch((e) => setSectionError("account", e instanceof Error ? e.message : "Could not load your profile"));
    apiRequest<AIHealth>("/ai/health")
      .then(setAiHealth)
      .catch((e) => setSectionError("models", e instanceof Error ? e.message : "AI health check failed"));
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
      .catch((e) => setSectionError("models", e instanceof Error ? e.message : "Could not load model profiles"));
    void loadReadiness();
    apiRequest<SystemConfiguration>("/system/configuration")
      .then(setSystemConfig)
      .catch((e) => setSectionError("mode", e instanceof Error ? e.message : "Could not load capital/risk configuration"));
    loadCompliance().catch((e) =>
      setSectionError("compliance", e instanceof Error ? e.message : "Could not load compliance status")
    );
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
      .catch((e) => setSectionError("broker", e instanceof Error ? e.message : "Could not load broker vault status"));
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
      .catch((e) => setSectionError("automation", e instanceof Error ? e.message : "Could not load automation settings"));
    void refreshTgDelivery();
  }, [loadCompliance, setSectionError, loadReadiness, refreshTgDelivery]);

  // Delivery counts must not freeze at page load (M4).
  usePolling(refreshTgDelivery, 30_000);

  // Prefill temperature/max-tokens from the selected profile's saved values.
  useEffect(() => {
    const row = profiles.find((p) => p.profile_name === selectedProfile);
    if (row) {
      setTemperature(String(row.temperature));
      setMaxTokens(String(row.max_tokens));
    }
  }, [profiles, selectedProfile]);

  // Auto-hide the MFA secret after 60s (H27).
  useEffect(() => {
    if (!mfaSecret || mfaExpiresAt === null) return;
    const t = window.setTimeout(() => setMfaSecretHidden(true), Math.max(0, mfaExpiresAt - Date.now()));
    return () => window.clearTimeout(t);
  }, [mfaSecret, mfaExpiresAt]);

  // Render the otpauth QR locally (A8); the data URL never leaves the page
  // and is cleared with the secret when it auto-hides.
  useEffect(() => {
    if (!mfaUri || mfaSecretHidden) {
      setMfaQrDataUrl(null);
      return;
    }
    let cancelled = false;
    QRCode.toDataURL(mfaUri, { width: 192, margin: 1 })
      .then((url) => {
        if (!cancelled) setMfaQrDataUrl(url);
      })
      .catch(() => {
        if (!cancelled) setMfaQrDataUrl(null);
      });
    return () => {
      cancelled = true;
    };
  }, [mfaUri, mfaSecretHidden]);

  const pendingMode: ModeState = useMemo(
    () => ({ tradingMode: tradingModeInput, brokerAdapter: brokerAdapterInput, liveEnabled: liveEnabledInput }),
    [tradingModeInput, brokerAdapterInput, liveEnabledInput]
  );
  const modeChanged =
    currentMode !== null &&
    (pendingMode.tradingMode !== currentMode.tradingMode ||
      pendingMode.brokerAdapter !== currentMode.brokerAdapter ||
      pendingMode.liveEnabled !== currentMode.liveEnabled);
  const isLiveTransition = pendingMode.tradingMode === "LIVE_APPROVAL_REQUIRED" || pendingMode.liveEnabled;

  const modeValidationErrors = useMemo(() => {
    const errors: string[] = [];
    if (pendingMode.tradingMode === "LIVE_APPROVAL_REQUIRED" && pendingMode.brokerAdapter === "mock") {
      errors.push("LIVE_APPROVAL_REQUIRED cannot run on the mock broker — select angel_one.");
    }
    if (pendingMode.liveEnabled && pendingMode.tradingMode !== "LIVE_APPROVAL_REQUIRED") {
      errors.push("Live execution can only be enabled in LIVE_APPROVAL_REQUIRED mode.");
    }
    if (pendingMode.liveEnabled && pendingMode.brokerAdapter === "mock") {
      errors.push("Live execution cannot use the mock broker.");
    }
    return errors;
  }, [pendingMode]);

  const unverifiedChecks = useMemo(
    () => (compliance?.checks ?? []).filter((c) => !c.is_satisfied),
    [compliance]
  );
  const liveBlockers = useMemo(() => {
    const blockers: string[] = [];
    if (isLiveTransition) {
      if (unverifiedChecks.length > 0) {
        blockers.push(
          `${unverifiedChecks.length} compliance check(s) unverified: ${unverifiedChecks.map((c) => c.check_code).join(", ")}`
        );
      }
      if (!brokerConfigured && !activeClientMasked) {
        blockers.push("No Angel One credentials found in the vault or .env (active client unavailable).");
      }
      if (profile && profile.role !== "ADMIN") {
        blockers.push(`Your role is ${profile.role}; only ADMIN may enable live execution.`);
      }
      if (profile && !profile.mfa_enabled) {
        blockers.push("MFA is not enabled on your account — enable TOTP first.");
      }
    }
    return blockers;
  }, [isLiveTransition, unverifiedChecks, brokerConfigured, activeClientMasked, profile]);

  const capitalAtRisk = useMemo(() => {
    if (!systemConfig) return null;
    const capital = Number(systemConfig.initial_capital_inr);
    const maxRiskPct = Number(systemConfig.max_risk_per_trade_pct);
    const dailyPct = Number(systemConfig.daily_loss_limit_pct);
    if (!Number.isFinite(capital)) return null;
    return {
      capital,
      perTradeMax: Number.isFinite(maxRiskPct) ? (capital * maxRiskPct) / 100 : null,
      dailyLimit: Number.isFinite(dailyPct) ? (capital * dailyPct) / 100 : null,
      maxRiskPct,
      dailyPct,
    };
  }, [systemConfig]);

  const stepUpValid = stepUpVerifiedUntil !== null && now !== null && now < stepUpVerifiedUntil;

  function validateModeReason(): boolean {
    const reason = modeReason.trim();
    if (reason.length < 3) {
      setModeReasonError("An audit reason is required (at least 3 characters).");
      return false;
    }
    if (isLiveTransition && (reason.length < 10 || DEFAULT_REASONS.has(reason.toLowerCase()))) {
      setModeReasonError("LIVE transitions need a specific, non-default reason (at least 10 characters) for the audit trail.");
      return false;
    }
    setModeReasonError(null);
    return true;
  }

  function handleApplyModeClick() {
    if (!validateModeReason()) return;
    if (modeValidationErrors.length > 0) return;
    if (isLiveTransition && !stepUpValid) {
      setShowStepUp(true);
      setStepUpError(null);
      return;
    }
    setModeConfirmOpen(true);
  }

  async function verifyStepUp() {
    const code = stepUpCode.trim();
    if (!/^\d{6}$/.test(code)) {
      setStepUpError("Enter the 6-digit TOTP code from your authenticator app.");
      return;
    }
    setVerifyingStepUp(true);
    setStepUpError(null);
    try {
      const res = await apiRequest<{ verified: boolean; expires_in_seconds: number }>("/auth/mfa/step-up", {
        method: "POST",
        body: JSON.stringify({ code }),
      });
      setStepUpVerifiedUntil(Date.now() + (res.expires_in_seconds || 300) * 1000);
      setModeConfirmOpen(true);
    } catch (err) {
      if (err instanceof ApiError && err.code === "MFA_NOT_INITIALIZED") {
        setStepUpError("MFA is not enabled on this account. Enable TOTP in the Broker Vault & section first.");
      } else if (err instanceof ApiError && err.code === "INVALID_MFA_CODE") {
        setStepUpError("That code was not accepted. Enter the current 6-digit (codes rotate every 30 seconds).");
      } else {
        setStepUpError(err instanceof Error ? err.message : "MFA step-up verification failed");
      }
    } finally {
      setVerifyingStepUp(false);
    }
  }

  async function applyMode() {
    setApplyingMode(true);
    setSectionError("mode", null);
    try {
      const res = await apiRequest<{
        trading_mode: string;
        broker_adapter: string;
        live_execution_enabled: boolean;
      }>("/system/mode", {
        method: "POST",
        headers: isLiveTransition && stepUpCode.trim() ? { "X-MFA-Code": stepUpCode.trim() } : undefined,
        body: JSON.stringify({
          trading_mode: pendingMode.tradingMode,
          broker_adapter: pendingMode.brokerAdapter,
          live_execution_enabled: pendingMode.liveEnabled,
          confirmed: true,
          reason: modeReason.trim(),
        }),
      });
      const state: ModeState = {
        tradingMode: res.trading_mode,
        brokerAdapter: res.broker_adapter,
        liveEnabled: res.live_execution_enabled,
      };
      setCurrentMode(state);
      if (state.tradingMode === "PAPER" || state.tradingMode === "LIVE_APPROVAL_REQUIRED") {
        setTradingModeInput(state.tradingMode);
      }
      if (state.brokerAdapter === "mock" || state.brokerAdapter === "angel_one") {
        setBrokerAdapterInput(state.brokerAdapter);
      }
      setLiveEnabledInput(state.liveEnabled);
      setModeReason("");
      setStepUpCode("");
      setStepUpVerifiedUntil(null);
      setShowStepUp(false);
      setModeConfirmOpen(false);
      setSectionNotice(
        "mode",
        `Runtime updated: ${res.trading_mode} (${res.broker_adapter}, live execution ${res.live_execution_enabled ? "ENABLED" : "off"}).`
      );
      await loadCompliance().catch(() => {
        setSectionError("compliance", "Mode applied, but compliance status could not be refreshed.");
      });
    } catch (err) {
      setModeConfirmOpen(false);
      if (isOutcomeUnknownError(err)) {
        // The switch may have applied despite the lost response —
        // refetch readiness so the page cannot show the old mode (M4).
        await loadReadiness();
        setSectionError(
          "mode",
          `Mode switch outcome unknown — the request did not complete (${err instanceof Error ? err.message : "request failed"}). Current mode above has been refreshed; verify it before retrying.`
        );
      } else {
        setSectionError("mode", err instanceof Error ? err.message : "Mode switch blocked");
      }
    } finally {
      setApplyingMode(false);
    }
  }

  async function saveModelConfig(e: React.FormEvent) {
    e.preventDefault();
    setSectionError("models", null);
    setSectionNotice("models", null);
    const temp = Number(temperature);
    const tokens = Number(maxTokens);
    if (!modelId.trim()) {
      setModelFieldError("Enter a model ID.");
      return;
    }
    if (discoveredModels.length > 0 && !discoveredModels.includes(modelId.trim())) {
      setModelFieldError(
        `"${modelId.trim()}" is not in the discovered NIM catalog (${discoveredModels.length} models). Sync the catalog or pick a verified model.`
      );
      return;
    }
    if (!Number.isFinite(temp) || temp < 0 || temp > 2) {
      setModelFieldError("Temperature must be between 0 and 2.");
      return;
    }
    if (!Number.isInteger(tokens) || tokens < 128 || tokens > 8192) {
      setModelFieldError("Max tokens must be an integer between 128 and 8192.");
      return;
    }
    setModelFieldError(null);
    setSavingModel(true);
    try {
      await apiRequest("/ai/models/config", {
        method: "PUT",
        body: JSON.stringify({
          profile_name: selectedProfile,
          model_id: modelId.trim(),
          temperature: temp.toFixed(2),
          max_tokens: tokens,
        }),
      });
      const res = await apiRequest<{ profiles: ModelProfileRow[] }>("/ai/models");
      setProfiles(res.profiles);
      setSectionNotice("models", `Updated ${selectedProfile} → ${modelId.trim()} (temperature ${temp.toFixed(2)}, max tokens ${tokens}).`);
      setModelId("");
    } catch (err) {
      setSectionError("models", err instanceof Error ? err.message : "Failed to save profile");
    } finally {
      setSavingModel(false);
    }
  }

  async function saveBrokerCreds(e: React.FormEvent) {
    e.preventDefault();
    setSectionError("broker", null);
    setSectionNotice("broker", null);
    if (!isValidIpv4(staticIp)) {
      setStaticIpError("Enter a valid IPv4 address, e.g. 203.0.113.10 (four octets, each 0–255).");
      return;
    }
    setStaticIpError(null);
    if (!/^\d{6}$/.test(brokerMfaCode.trim())) {
      setBrokerMfaError("Saving broker credentials requires a fresh MFA code — enter the current 6-digit TOTP code.");
      return;
    }
    setBrokerMfaError(null);
    // Whitespace-only secrets must not be stored as "configured" (L8).
    const missingFields = [
      !apiKey.trim() ? "API key" : null,
      !clientId.trim() ? "Client ID" : null,
      !pin.trim() ? "Password/PIN" : null,
      !totpSecret.replace(/\s+/g, "") ? "TOTP secret" : null,
    ].filter(Boolean);
    if (missingFields.length > 0) {
      setSectionError(
        "broker",
        `Enter ${missingFields.join(", ")} — blank or whitespace-only credentials are not saved.`
      );
      return;
    }
    setSavingBroker(true);
    try {
      await apiRequest("/compliance/broker-credentials", {
        method: "PUT",
        headers: { "X-MFA-Code": brokerMfaCode.trim() },
        body: JSON.stringify({
          api_key: apiKey.trim(),
          client_id: clientId.trim(),
          password_or_pin: pin.trim(),
          // Pasted TOTP secrets often carry grouping spaces — strip them.
          totp_secret: totpSecret.replace(/\s+/g, ""),
          static_ip_registered: staticIp.trim(),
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
      setBrokerMfaCode("");
      setSectionNotice("broker", "Angel One SmartAPI credentials encrypted and stored server-side.");
    } catch (err) {
      if (err instanceof ApiError && (err.code === "MFA_STEP_UP_REQUIRED" || err.code === "MFA_STEP_UP_EXPIRED" || err.code === "INVALID_MFA_CODE")) {
        setBrokerMfaError("MFA verification failed or expired — enter a fresh 6-digit code and retry.");
      } else {
        setSectionError("broker", err instanceof Error ? err.message : "Failed to save broker credentials");
      }
    } finally {
      setSavingBroker(false);
    }
  }

  async function deleteVaultCreds() {
    if (!/^\d{6}$/.test(vaultDeleteMfaCode.trim())) {
      setVaultDeleteError("Enter the current 6-digit MFA code to clear vault.");
      return;
    }
    setVaultDeleteBusy(true);
    setVaultDeleteError(null);
    try {
      const res = await apiRequest<{ active_client_id_masked?: string | null }>(
        "/compliance/broker-credentials",
        { method: "DELETE", headers: { "X-MFA-Code": vaultDeleteMfaCode.trim() } }
      );
      setBrokerConfigured(false);
      setVaultClientMasked(null);
      setActiveClientMasked(res.active_client_id_masked ?? null);
      setVaultDeleteOpen(false);
      setVaultDeleteMfaCode("");
      setSectionNotice("broker", "Cleared DB Vault override; reverted to .env SmartAPI credentials.");
    } catch (err) {
      setVaultDeleteError(err instanceof Error ? err.message : "Failed to clear vault");
    } finally {
      setVaultDeleteBusy(false);
    }
  }

  async function startMfaSetup(currentCode?: string) {
    setMfaError(null);
    setMfaBusy(true);
    try {
      const res = await apiRequest<{ secret: string; provisioning_uri: string }>("/auth/mfa/setup", {
        method: "POST",
        body: currentCode ? JSON.stringify({ current_code: currentCode }) : undefined,
      });
      setMfaSecret(res.secret);
      setMfaUri(res.provisioning_uri);
      setMfaSecretHidden(false);
      setMfaExpiresAt(Date.now() + 60_000);
      setNeedsCurrentCode(false);
      setMfaCurrentCode("");
      setCopiedWhat(null);
    } catch (err) {
      if (err instanceof ApiError && err.code === "CURRENT_MFA_REQUIRED") {
        setNeedsCurrentCode(true);
        setMfaError("MFA is already enabled. Enter your current TOTP code to rotate the secret.");
      } else if (err instanceof ApiError && err.code === "INVALID_MFA_CODE") {
        setMfaError("That current code was not accepted. Enter the 6-digit and retry.");
      } else {
        setMfaError(err instanceof Error ? err.message : "MFA setup error");
      }
    } finally {
      setMfaBusy(false);
    }
  }

  async function verifyMfa(e: React.FormEvent) {
    e.preventDefault();
    if (!/^\d{6}$/.test(mfaCode.trim())) {
      setMfaError("Enter the 6-digit code from your authenticator app.");
      return;
    }
    setMfaBusy(true);
    setMfaError(null);
    try {
      await apiRequest("/auth/mfa/verify", {
        method: "POST",
        body: JSON.stringify({ code: mfaCode.trim() }),
      });
      setSectionNotice("broker", "TOTP MFA enabled on your account. The secret has been hidden.");
      setMfaSecret(null);
      setMfaUri(null);
      setMfaCode("");
      setProfile((prev) => (prev ? { ...prev, mfa_enabled: true } : prev));
    } catch (err) {
      setMfaError(
        err instanceof ApiError && err.code === "INVALID_MFA_CODE"
          ? "That code was not accepted. Check the secret entered correctly and enter current 6-digit code."
          : err instanceof Error
            ? err.message
            : "MFA verification failed"
      );
    } finally {
      setMfaBusy(false);
    }
  }

  async function copyText(text: string, what: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedWhat(what);
    } catch {
      setMfaError("Copy failed — select the text manually instead.");
    }
  }

  function requestAttest(checkCode: string, satisfied: boolean) {
    const note = (evidenceNotes[checkCode] || "").trim();
    if (note.length < 3) {
      setEvidenceErrors((prev) => ({
        ...prev,
        [checkCode]: satisfied
          ? "Evidence is required to verify (at least 3 characters) — describe what you checked."
          : "A reason is required to revoke (at least 3 characters).",
      }));
      return;
    }
    setEvidenceErrors((prev) => ({ ...prev, [checkCode]: "" }));
    setPendingAttest({ checkCode, satisfied });
  }

  async function confirmAttest() {
    if (!pendingAttest) return;
    const { checkCode, satisfied } = pendingAttest;
    const note = (evidenceNotes[checkCode] || "").trim();
    setAttestingCode(checkCode);
    setSectionError("compliance", null);
    try {
      await apiRequest("/compliance/attest", {
        method: "POST",
        body: JSON.stringify({
          check_code: checkCode,
          is_satisfied: satisfied,
          evidence_note: note,
        }),
      });
      await loadCompliance();
      setEvidenceNotes((prev) => ({ ...prev, [checkCode]: "" }));
      setSectionNotice(
        "compliance",
        `Compliance check ${checkCode} ${satisfied ? "VERIFIED" : "revoked (PENDING)"} with recorded evidence.`
      );
      setPendingAttest(null);
    } catch (err) {
      setSectionError("compliance", err instanceof Error ? err.message : "Compliance attestation failed");
      setPendingAttest(null);
    } finally {
      setAttestingCode(null);
    }
  }

  const signedOut = authenticated === false;
  const mfaSecondsLeft =
    mfaExpiresAt !== null && now !== null ? Math.max(0, Math.ceil((mfaExpiresAt - now) / 1000)) : 0;
  const groupedSecret = mfaSecret ? mfaSecret.replace(/(.{4})/g, "$1 ").trim() : "";

  return (
    <AppShell>
      <div className="space-y-4">
        <PageHeader
          title="Model, Broker & Security Settings"
          subtitle="NVIDIA NIM model profiles, encrypted SmartAPI storage, TOTP MFA, and SEBI/NSE compliance gate"
        />

        <nav aria-label="Settings sections" className="flex flex-wrap gap-1.5">
          {SECTION_NAV.map((s) => (
            <a
              key={s.id}
              href={`#${s.id}`}
              className={`inline-flex items-center min-h-[40px] px-3 rounded-md border text-xs font-semibold ${
                s.id === "settings-danger-zone"
                  ? "border-loss-border bg-loss-bg text-loss"
                  : "border-terminal-border bg-terminal-panel text-terminal-secondary hover:bg-terminal-surface"
              }`}
            >
              {s.label}
            </a>
          ))}
        </nav>

        {signedOut && (
          <NoticeBanner
            message="Sign in to configure AI models, broker vault, MFA, compliance checks and execution mode. All forms below are disabled while signed out."
            tone="warning"
            showSignIn
          />
        )}
        {sectionErrors.account && <PanelError message={sectionErrors.account} />}

        <div className="grid grid-cols-1 lg:grid-cols-2 gap-4">
          <section id="settings-models" aria-labelledby="settings-models-title" className="terminal-card p-4 space-y-3 scroll-mt-20">
            <div className="flex items-center justify-between gap-2">
              <h2 id="settings-models-title" className="text-sm font-semibold text-terminal-text">
                Hosted NVIDIA NIM Routing
              </h2>
              <StatusPill tone={aiHealth ? "info" : "warn"}>{aiHealth?.status || "UNAVAILABLE"}</StatusPill>
            </div>
            <div className="text-xs font-mono text-terminal-muted">
              Endpoint: {aiHealth?.base_url || "Unavailable"}
            </div>
            {signedOut && <SignedOutSectionBanner />}
            {sectionErrors.models && <PanelError message={sectionErrors.models} />}
            {sectionNotices.models && <NoticeBanner message={sectionNotices.models} tone="success" />}

            <form onSubmit={saveModelConfig} noValidate>
              <fieldset disabled={signedOut} className="space-y-2.5 text-xs">
                <div className="flex items-center justify-between gap-2 pb-1">
                  <span className="text-data font-mono text-terminal-muted">
                    Verified Catalog: {discoveredModels.length} model(s)
                  </span>
                  <Button
                    variant="outline"
                    busy={syncingModels}
                    busyLabel="Syncing…"
                    onClick={async () => {
                      setSyncingModels(true);
                      setSectionError("models", null);
                      try {
                        const res = await apiRequest<{
                          synced_count: number;
                          models: Array<{ model_id: string }>;
                        }>("/ai/models/sync", { method: "POST" });
                        setDiscoveredModels(res.models.map((m) => m.model_id));
                        setSectionNotice("models", `Synced ${res.synced_count} verified NVIDIA NIM models.`);
                      } catch (err) {
                        setSectionError("models", err instanceof Error ? err.message : "NIM model sync failed");
                      } finally {
                        setSyncingModels(false);
                      }
                    }}
                  >
                    Sync NIM /v1/models
                  </Button>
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
                        if (e.target.value) {
                          setModelId(e.target.value);
                          setModelFieldError(null);
                        }
                      }}
                      className="terminal-input w-full font-mono min-h-[40px]"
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
                    className="terminal-input w-full font-mono min-h-[40px]"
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
                    aria-invalid={modelFieldError ? true : undefined}
                    aria-describedby={modelFieldError ? "settings-model-error" : "settings-model-hint"}
                    value={modelId}
                    onChange={(e) => {
                      setModelId(e.target.value);
                      setModelFieldError(null);
                    }}
                    placeholder="Model ID from GET /v1/models"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                  <p id="settings-model-hint" className="mt-1 text-data text-terminal-muted">
                    {discoveredModels.length > 0
                      ? "Must match a model in the discovered catalog."
                      : "Catalog not loaded yet — sync to validate against verified models."}
                  </p>
                  {modelFieldError && (
                    <p id="settings-model-error" role="alert" className="mt-1 text-xs font-medium text-loss">
                      {modelFieldError}
                    </p>
                  )}
                </div>
                <div className="grid grid-cols-2 gap-2">
                  <div>
                    <label htmlFor="settings-temperature" className="block font-medium text-terminal-secondary mb-1">
                      Temperature (0–2)
                    </label>
                    <input
                      id="settings-temperature"
                      type="number"
                      min={0}
                      max={2}
                      step={0.01}
                      value={temperature}
                      onChange={(e) => setTemperature(e.target.value)}
                      className="terminal-input w-full font-mono min-h-[40px]"
                    />
                  </div>
                  <div>
                    <label htmlFor="settings-max-tokens" className="block font-medium text-terminal-secondary mb-1">
                      Max tokens (128–8192)
                    </label>
                    <input
                      id="settings-max-tokens"
                      type="number"
                      min={128}
                      max={8192}
                      step={1}
                      value={maxTokens}
                      onChange={(e) => setMaxTokens(e.target.value)}
                      className="terminal-input w-full font-mono min-h-[40px]"
                    />
                  </div>
                </div>
                <Button type="submit" variant="primary" busy={savingModel} busyLabel="Saving…">
                  Save Model Profile
                </Button>
              </fieldset>
            </form>

            {profiles.length > 0 && (
              <div className="border-t border-terminal-border pt-2.5 space-y-1.5 text-xs font-mono tabular-nums">
                {profiles.map((p) => {
                  const prov = p.provider || "nvidia_nim";
                  return (
                    <div key={p.profile_name} className="flex flex-wrap justify-between gap-2">
                      <span className="text-terminal-muted">
                        {p.profile_name} <span className="text-meta text-profit">[{prov}]</span>
                      </span>
                      <span className="text-info font-semibold break-all">
                        {p.model_id} · temp {p.temperature} · {p.max_tokens} tok
                      </span>
                    </div>
                  );
                })}
              </div>
            )}
            <MLAndMultiProviderPanel
              selectedProfile={selectedProfile}
              temperature={temperature}
              maxTokens={maxTokens}
              disabled={signedOut}
              onSaved={() => {
                setSectionNotice("models", "Multi-provider model profile updated.");
                apiRequest<{ profiles: ModelProfileRow[] }>("/ai/models")
                  .then((res) => setProfiles(res.profiles))
                  .catch((e) =>
                    setSectionError("models", e instanceof Error ? e.message : "Profile saved but list refresh failed")
                  );
              }}
              onError={(msg) => setSectionError("models", msg)}
            />
          </section>

          <section id="settings-broker" aria-labelledby="settings-broker-title" className="terminal-card p-4 space-y-3 scroll-mt-20">
            <div className="flex items-center justify-between gap-2">
              <h2 id="settings-broker-title" className="text-sm font-semibold text-terminal-text">
                Angel One SmartAPI Vault
              </h2>
              <StatusPill tone={brokerConfigured ? "profit" : "info"}>
                {brokerConfigured ? "ENCRYPTED ON SERVER" : "USING .ENV"}
              </StatusPill>
            </div>
            {signedOut && <SignedOutSectionBanner />}
            {sectionErrors.broker && <PanelError message={sectionErrors.broker} />}
            {sectionNotices.broker && <NoticeBanner message={sectionNotices.broker} tone="success" />}
            <div className="flex flex-wrap items-center justify-between gap-2 text-data font-mono text-terminal-muted">
              <span>
                Active Client: {activeClientMasked ?? "Unavailable"}
                {vaultClientMasked ? ` · Vault: ${vaultClientMasked}` : ""}
              </span>
              <div className="flex items-center gap-1.5">
                <Button
                  variant="outline"
                  busy={verifyingBroker}
                  busyLabel="Verifying…"
                  disabled={signedOut}
                  onClick={async () => {
                    setVerifyingBroker(true);
                    setSectionError("broker", null);
                    try {
                      const res = await apiRequest<{
                        authenticated: boolean;
                        client_id_masked?: string | null;
                        detail: string;
                      }>("/compliance/broker-credentials/verify", { method: "POST" });
                      if (res.authenticated) {
                        setSectionNotice(
                          "broker",
                          `SmartAPI Verification (${res.client_id_masked ?? "Unavailable"}): ${res.detail}`
                        );
                      } else {
                        setSectionError(
                          "broker",
                          `SmartAPI verification failed (${res.client_id_masked ?? "Unavailable"}): ${res.detail}`
                        );
                      }
                    } catch (err) {
                      setSectionError("broker", err instanceof Error ? err.message : "Verification failed");
                    } finally {
                      setVerifyingBroker(false);
                    }
                  }}
                >
                  Verify SmartAPI Login
                </Button>
                {brokerConfigured && (
                  <Button
                    variant="danger"
                    disabled={signedOut}
                    onClick={() => {
                      setVaultDeleteError(null);
                      setVaultDeleteOpen(true);
                    }}
                  >
                    Use .env
                  </Button>
                )}
              </div>
            </div>
            <form onSubmit={saveBrokerCreds} autoComplete="off" noValidate>
              <fieldset disabled={signedOut} className="grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs">
                <div>
                  <label htmlFor="broker-api-key" className="block font-medium text-terminal-secondary mb-1">
                    SmartAPI Key
                  </label>
                  <input
                    id="broker-api-key"
                    type="password"
                    required
                    autoComplete="off"
                    data-1p-ignore
                    value={apiKey}
                    onChange={(e) => setApiKey(e.target.value)}
                    placeholder="SmartAPI key"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                </div>
                <div>
                  <label htmlFor="broker-client-id" className="block font-medium text-terminal-secondary mb-1">
                    Client ID
                  </label>
                  <input
                    id="broker-client-id"
                    type="text"
                    required
                    autoComplete="off"
                    data-1p-ignore
                    name="angel_client_code"
                    value={clientId}
                    onChange={(e) => setClientId(e.target.value)}
                    placeholder="Angel One client ID"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                </div>
                <div>
                  <label htmlFor="broker-pin" className="block font-medium text-terminal-secondary mb-1">
                    PIN / Password
                  </label>
                  <input
                    id="broker-pin"
                    type="password"
                    required
                    autoComplete="off"
                    data-1p-ignore
                    value={pin}
                    onChange={(e) => setPin(e.target.value)}
                    placeholder="PIN or password"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                </div>
                <div>
                  <label htmlFor="broker-totp-secret" className="block font-medium text-terminal-secondary mb-1">
                    TOTP Secret
                  </label>
                  <input
                    id="broker-totp-secret"
                    type="password"
                    required
                    autoComplete="off"
                    data-1p-ignore
                    value={totpSecret}
                    onChange={(e) => setTotpSecret(e.target.value)}
                    placeholder="Base32 TOTP secret"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                </div>
                <div className="sm:col-span-2">
                  <label htmlFor="broker-static-ip" className="block font-medium text-terminal-secondary mb-1">
                    Whitelisted Static IPv4
                  </label>
                  <input
                    id="broker-static-ip"
                    type="text"
                    required
                    inputMode="decimal"
                    autoComplete="off"
                    aria-invalid={staticIpError ? true : undefined}
                    aria-describedby={staticIpError ? "broker-static-ip-error" : undefined}
                    value={staticIp}
                    onChange={(e) => {
                      setStaticIp(e.target.value);
                      setStaticIpError(null);
                    }}
                    placeholder="203.0.113.10"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                  {staticIpError && (
                    <p id="broker-static-ip-error" role="alert" className="mt-1 text-xs font-medium text-loss">
                      {staticIpError}
                    </p>
                  )}
                </div>
                <div className="sm:col-span-2">
                  <label htmlFor="broker-mfa-code" className="block font-medium text-terminal-secondary mb-1">
                    MFA code (required — fresh step-up)
                  </label>
                  <input
                    id="broker-mfa-code"
                    type="text"
                    inputMode="numeric"
                    pattern="[0-9]*"
                    autoComplete="one-time-code"
                    maxLength={6}
                    aria-invalid={brokerMfaError ? true : undefined}
                    aria-describedby={brokerMfaError ? "broker-mfa-error" : undefined}
                    value={brokerMfaCode}
                    onChange={(e) => {
                      setBrokerMfaCode(e.target.value.replace(/\D/g, "").slice(0, 6));
                      setBrokerMfaError(null);
                    }}
                    placeholder="123456"
                    className="terminal-input w-full font-mono min-h-[40px]"
                  />
                  {brokerMfaError && (
                    <p id="broker-mfa-error" role="alert" className="mt-1 text-xs font-medium text-loss">
                      {brokerMfaError}
                    </p>
                  )}
                </div>
                <Button type="submit" variant="primary" busy={savingBroker} busyLabel="Encrypting…" className="sm:col-span-2">
                  Encrypt &amp; Store Credentials
                </Button>
              </fieldset>
            </form>

            <div className="border-t border-terminal-border pt-3 space-y-2">
              <h3 className="text-xs font-semibold text-terminal-text">
                TOTP Multi-Factor Authentication {profile ? (profile.mfa_enabled ? "(enabled)" : "(not enabled)") : ""}
              </h3>
              <fieldset disabled={signedOut} className="space-y-2">
                {!mfaSecret && (
                  <div className="space-y-2">
                    <Button variant="primary" busy={mfaBusy} busyLabel="Generating…" onClick={() => void startMfaSetup()}>
                      {profile?.mfa_enabled ? "Rotate MFA Secret" : "Generate MFA Secret"}
                    </Button>
                    {needsCurrentCode && (
                      <div className="flex flex-wrap gap-2 items-end">
                        <div>
                          <label htmlFor="mfa-current-code" className="block text-xs font-medium text-terminal-secondary mb-1">
                            Current TOTP code
                          </label>
                          <input
                            id="mfa-current-code"
                            type="text"
                            inputMode="numeric"
                            pattern="[0-9]*"
                            autoComplete="one-time-code"
                            maxLength={6}
                            value={mfaCurrentCode}
                            onChange={(e) => setMfaCurrentCode(e.target.value.replace(/\D/g, "").slice(0, 6))}
                            placeholder="123456"
                            className="terminal-input font-mono min-h-[40px]"
                          />
                        </div>
                        <Button
                          variant="outline"
                          busy={mfaBusy}
                          onClick={() => void startMfaSetup(mfaCurrentCode.trim())}
                        >
                          Verify &amp; rotate
                        </Button>
                      </div>
                    )}
                  </div>
                )}
                {mfaSecret && (
                  <form onSubmit={verifyMfa} noValidate className="space-y-2 text-xs">
                    {mfaSecretHidden ? (
                      <div className="rounded border border-warn-border bg-warn-bg text-warn px-3 py-2" role="status">
                        Secret hidden after 60 seconds for safety. If you did not save it in your
                        authenticator, generate a new secret.
                        <div className="mt-2">
                          <Button variant="outline" busy={mfaBusy} onClick={() => void startMfaSetup()}>
                            Generate new secret
                          </Button>
                        </div>
                      </div>
                    ) : (
                      <div className="space-y-2">
                        <div className="font-mono bg-warn-bg p-2.5 rounded border border-warn-border text-warn space-y-1.5">
                          <div>
                            Scan the QR code with your authenticator app, or add the secret manually.
                            Both auto-hide in{" "}
                            <span className="font-semibold tabular-nums">{mfaSecondsLeft}s</span>.
                          </div>
                          {mfaQrDataUrl && (
                            // eslint-disable-next-line @next/next/no-img-element
                            <img
                              src={mfaQrDataUrl}
                              alt="QR code to enrol this TOTP secret in your authenticator app"
                              width={192}
                              height={192}
                              className="rounded border border-warn-border bg-white p-1"
                            />
                          )}
                          <div className="break-all font-semibold text-sm tracking-wider">{groupedSecret}</div>
                          <div className="flex flex-wrap gap-2">
                            <Button variant="outline" onClick={() => void copyText(mfaSecret, "secret")}>
                              {copiedWhat === "secret" ? "Copied secret" : "Copy secret"}
                            </Button>
                            {mfaUri && (
                              <Button variant="outline" onClick={() => void copyText(mfaUri, "uri")}>
                                {copiedWhat === "uri" ? "Copied otpauth URI" : "Copy otpauth URI"}
                              </Button>
                            )}
                          </div>
                          <p className="font-sans text-data">
                            The QR code, secret and otpauth URI all enrol the same account — use
                            whichever your authenticator prefers.
                          </p>
                        </div>
                      </div>
                    )}
                    <div className="flex flex-wrap gap-2 items-end">
                      <div className="flex-1 min-w-[160px]">
                        <label htmlFor="mfa-verify-code" className="block font-medium text-terminal-secondary mb-1">
                          Verification code
                        </label>
                        <input
                          id="mfa-verify-code"
                          type="text"
                          required
                          inputMode="numeric"
                          pattern="[0-9]*"
                          autoComplete="one-time-code"
                          maxLength={6}
                          aria-invalid={mfaError ? true : undefined}
                          aria-describedby={mfaError ? "mfa-verify-error" : undefined}
                          value={mfaCode}
                          onChange={(e) => {
                            setMfaCode(e.target.value.replace(/\D/g, "").slice(0, 6));
                            setMfaError(null);
                          }}
                          placeholder="123456"
                          className="terminal-input w-full font-mono min-h-[40px]"
                        />
                      </div>
                      <Button type="submit" variant="primary" busy={mfaBusy} busyLabel="Verifying…">
                        Verify &amp; enable MFA
                      </Button>
                    </div>
                  </form>
                )}
                {mfaError && (
                  <p id="mfa-verify-error" role="alert" className="text-xs font-medium text-loss">
                    {mfaError}
                  </p>
                )}
              </fieldset>
            </div>
          </section>
        </div>

        <section id="settings-automation" aria-labelledby="settings-automation-title" className="terminal-card p-4 space-y-3 scroll-mt-20">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h2 id="settings-automation-title" className="text-sm font-semibold text-terminal-text">
                Institutional Automation, History Recorder &amp; Telegram Alerts
              </h2>
              <p className="text-xs text-terminal-muted">
                Configure Telegram one-tap paper exit / alert webhooks, Smart Mid-Price Limit Chaser, and Closed-Loop Learning.
              </p>
            </div>
            {(() => {
              const hasToken = tgTokenSet || tgBotToken.trim() !== "";
              const hasChat = tgChatId.trim() !== "";
              const warning = tgDelivery?.telegram_warning;
              const active = tgEnabled && hasToken && hasChat && !warning;
              return (
                <StatusPill tone={active ? "profit" : tgEnabled ? "warn" : "neutral"}>
                  {active
                    ? "TELEGRAM ACTIVE"
                    : tgEnabled
                      ? warning
                        ? "TELEGRAM WARNING"
                        : "TELEGRAM INCOMPLETE"
                      : "TELEGRAM OPTIONAL"}
                </StatusPill>
              );
            })()}
          </div>
          {signedOut && <SignedOutSectionBanner />}
          {sectionErrors.automation && <PanelError message={sectionErrors.automation} />}
          {sectionNotices.automation && <NoticeBanner message={sectionNotices.automation} tone="success" />}
          {tgDelivery?.telegram_warning && <PanelError message={tgDelivery.telegram_warning} />}
          {tgDeliveryError && (
            <PanelError
              message={`Telegram delivery status unavailable: ${tgDeliveryError}${tgDelivery ? " — counts below may be stale." : ""}`}
              onRetry={() => void refreshTgDelivery()}
            />
          )}
          {tgDelivery && (
            <p className="text-xs text-terminal-muted">
              Delivery: {tgDelivery.pending_deliveries} pending · {tgDelivery.dead_deliveries} failed permanently ·{" "}
              {tgDelivery.last_delivered_at
                ? `last delivered ${formatIstDateTime(tgDelivery.last_delivered_at)}`
                : "no deliveries yet"}
              {tgDelivery.last_error ? ` · last error: ${tgDelivery.last_error}` : ""} · Webhook:{" "}
              {tgDelivery.telegram_webhook_registered ? "registered" : "not registered (exit buttons inactive)"}
            </p>
          )}
          <fieldset disabled={signedOut} className="space-y-3">
            <div className="grid sm:grid-cols-4 gap-2.5 text-xs font-mono">
              <div>
                <label htmlFor="tg-bot-token" className="block text-data text-terminal-muted font-sans mb-1">
                  Bot Token {tgTokenSet ? "(configured — leave blank to keep)" : ""}
                </label>
                <input
                  id="tg-bot-token"
                  type="password"
                  autoComplete="off"
                  data-1p-ignore
                  value={tgBotToken}
                  onChange={(e) => setTgBotToken(e.target.value)}
                  placeholder="123456:ABC..."
                  className="terminal-input w-full min-h-[40px]"
                />
              </div>
              <div>
                <label htmlFor="tg-chat-id" className="block text-data text-terminal-muted font-sans mb-1">
                  Telegram Chat ID
                </label>
                <input
                  id="tg-chat-id"
                  type="text"
                  autoComplete="off"
                  value={tgChatId}
                  onChange={(e) => setTgChatId(e.target.value)}
                  placeholder="-100..."
                  className="terminal-input w-full min-h-[40px]"
                />
              </div>
              <div className="sm:col-span-2">
                <label htmlFor="tg-webhook-secret" className="block text-data text-terminal-muted font-sans mb-1">
                  Webhook Secret
                </label>
                <input
                  id="tg-webhook-secret"
                  type="password"
                  autoComplete="off"
                  data-1p-ignore
                  value={tgWebhookSecret}
                  onChange={(e) => setTgWebhookSecret(e.target.value)}
                  placeholder="Optional X-Telegram-Bot-Api-Secret-Token"
                  className="terminal-input w-full min-h-[40px]"
                />
              </div>
            </div>
            <div className="flex flex-wrap items-center gap-4 text-xs">
              <label className="inline-flex items-center gap-1.5 cursor-pointer min-h-[40px]">
                <input
                  type="checkbox"
                  checked={tgEnabled}
                  onChange={(e) => setTgEnabled(e.target.checked)}
                />
                <span>Enable Telegram Alerts</span>
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer min-h-[40px]">
                <input
                  type="checkbox"
                  checked={smartChaseEnabled}
                  onChange={(e) => setSmartChaseEnabled(e.target.checked)}
                />
                <span>Smart Mid-Price Limit Chaser</span>
              </label>
              <label className="inline-flex items-center gap-1.5 cursor-pointer min-h-[40px]">
                <input
                  type="checkbox"
                  checked={adaptiveLearningEnabled}
                  onChange={(e) => setAdaptiveLearningEnabled(e.target.checked)}
                />
                <span>Closed-Loop Self-Learning Calibration</span>
              </label>
            </div>
            <div className="flex flex-wrap gap-2 text-xs">
              <Button
                variant="primary"
                busy={automationBusy === "save"}
                busyLabel="Saving…"
                disabled={automationBusy !== null}
                onClick={async () => {
                  if (tgEnabled && !tgTokenSet && !tgBotToken.trim()) {
                    setSectionError(
                      "automation",
                      "Telegram is enabled but no bot token is configured — paste the bot token or disable Telegram alerts."
                    );
                    return;
                  }
                  if (tgEnabled && !tgChatId.trim()) {
                    setSectionError(
                      "automation",
                      "Telegram is enabled but the chat ID is empty — alerts would have nowhere to go. Enter the chat ID or disable Telegram alerts."
                    );
                    return;
                  }
                  setAutomationBusy("save");
                  setSectionError("automation", null);
                  try {
                    const res = await apiRequest<{
                      telegram_enabled: boolean;
                      telegram_bot_token_configured: boolean;
                      telegram_warning?: string | null;
                    }>("/system/integrations/settings", {
                      method: "PUT",
                      body: JSON.stringify({
                        telegram_enabled: tgEnabled,
                        telegram_bot_token: tgBotToken.trim() || undefined,
                        telegram_chat_id: tgChatId.trim(),
                        telegram_webhook_secret: tgWebhookSecret.trim() || undefined,
                        smart_limit_chase_enabled: smartChaseEnabled,
                        adaptive_learning_enabled: adaptiveLearningEnabled,
                      }),
                    });
                    setTgTokenSet(res.telegram_bot_token_configured);
                    setTgBotToken("");
                    setTgWebhookSecret("");
                    if (res.telegram_warning) {
                      setSectionError("automation", `Settings saved with a warning: ${res.telegram_warning}`);
                    } else {
                      setSectionNotice("automation", "Advanced integration settings saved.");
                    }
                    await refreshTgDelivery();
                  } catch (err) {
                    setSectionError("automation", err instanceof Error ? err.message : "Failed to save integration settings");
                  } finally {
                    setAutomationBusy(null);
                  }
                }}
              >
                Save Automation &amp; Telegram Settings
              </Button>
              <Button
                variant="outline"
                busy={automationBusy === "test"}
                busyLabel="Sending…"
                disabled={automationBusy !== null}
                onClick={async () => {
                  setAutomationBusy("test");
                  setSectionError("automation", null);
                  try {
                    const res = await apiRequest<{ sent: boolean; error: string | null }>(
                      "/notifications/telegram/test",
                      { method: "POST" }
                    );
                    if (res.sent) {
                      setSectionNotice("automation", "Test alert delivered via Telegram.");
                    } else {
                      setSectionError("automation", `Telegram test not delivered: ${res.error ?? "unknown error"}`);
                    }
                    await refreshTgDelivery();
                  } catch (err) {
                    setSectionError("automation", err instanceof Error ? err.message : "Telegram test failed");
                  } finally {
                    setAutomationBusy(null);
                  }
                }}
              >
                Send Test Telegram Alert
              </Button>
              <Button
                variant="outline"
                busy={automationBusy === "history"}
                busyLabel="Recording…"
                disabled={automationBusy !== null}
                onClick={async () => {
                  setAutomationBusy("history");
                  setSectionError("automation", null);
                  try {
                    const res = await apiRequest<{ contracts_saved: number }>("/market/history/record-now", {
                      method: "POST",
                    });
                    setSectionNotice("automation", `Recorded ${res.contracts_saved} live option-chain bars into history.`);
                  } catch (err) {
                    setSectionError("automation", err instanceof Error ? err.message : "History recording failed");
                  } finally {
                    setAutomationBusy(null);
                  }
                }}
              >
                Capture Option History Snapshot
              </Button>
              <Button
                variant="outline"
                busy={automationBusy === "calendar"}
                busyLabel="Syncing…"
                disabled={automationBusy !== null}
                onClick={async () => {
                  setAutomationBusy("calendar");
                  setSectionError("automation", null);
                  try {
                    const res = await apiRequest<{ synced_expiries_added: number }>(
                      "/intel/events/sync-expiry-calendar",
                      { method: "POST" }
                    );
                    setSectionNotice("automation", `Synced ${res.synced_expiries_added} NSE expiry calendar events.`);
                  } catch (err) {
                    setSectionError("automation", err instanceof Error ? err.message : "Calendar sync failed");
                  } finally {
                    setAutomationBusy(null);
                  }
                }}
              >
                Sync NSE Expiry Calendar
              </Button>
            </div>
          </fieldset>
        </section>

        <section id="settings-compliance" aria-labelledby="settings-compliance-title" className="terminal-card p-4 space-y-3 scroll-mt-20">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h2 id="settings-compliance-title" className="text-sm font-semibold text-terminal-text">
              SEBI / NSE Compliance Gate (NSE/INSP/77559)
            </h2>
            {compliance && (
              <StatusPill tone={compliance.live_execution_permitted ? "profit" : "loss"}>
                {compliance.live_execution_permitted ? "LIVE PERMITTED" : "LIVE LOCKED"}
              </StatusPill>
            )}
          </div>
          {signedOut && <SignedOutSectionBanner />}
          {sectionErrors.compliance && <PanelError message={sectionErrors.compliance} onRetry={() => void loadCompliance().catch((e) => setSectionError("compliance", e instanceof Error ? e.message : "Reload failed"))} />}
          {sectionNotices.compliance && <NoticeBanner message={sectionNotices.compliance} tone="success" />}
          {!compliance && !sectionErrors.compliance && !signedOut && (
            <p className="text-xs text-terminal-muted">Loading compliance checks…</p>
          )}
          {compliance && compliance.blockers.length > 0 && (
            <div className="rounded-md border border-warn-border bg-warn-bg text-warn px-3 py-2 text-xs">
              <div className="font-semibold">Live gate blockers reported by the server:</div>
              <ul className="list-disc pl-4 mt-1 space-y-0.5">
                {compliance.blockers.map((b, i) => (
                  <li key={i} className="break-words">{b}</li>
                ))}
              </ul>
            </div>
          )}
          {compliance && (
            <fieldset disabled={signedOut}>
              <div className="grid sm:grid-cols-2 gap-2.5 text-xs">
                {compliance.checks.map((chk) => (
                  <div
                    key={chk.check_code}
                    className="rounded-md border border-terminal-border bg-terminal-bg p-3 space-y-2"
                  >
                    <div className="flex justify-between gap-2 font-mono font-semibold">
                      <span className="text-terminal-text">{chk.check_code}</span>
                      <StatusPill tone={chk.is_satisfied ? "profit" : "warn"}>
                        {chk.is_satisfied ? "VERIFIED" : "PENDING"}
                      </StatusPill>
                    </div>
                    <p className="text-terminal-muted">{chk.description}</p>
                    {chk.is_satisfied ? (
                      <div className="text-data text-terminal-secondary space-y-0.5">
                        <div>
                          Attested {formatIstDateTime(chk.verified_at)}
                          {profile ? ` by ${profile.email}` : " for this account"}
                        </div>
                        <div className="break-words">Evidence on file: {chk.evidence_note || "Unavailable"}</div>
                      </div>
                    ) : (
                      chk.evidence_note && (
                        <div className="text-data text-terminal-secondary break-words">
                          Last note: {chk.evidence_note}
                        </div>
                      )
                    )}
                    <div>
                      <label htmlFor={`evidence-${chk.check_code}`} className="block font-medium text-terminal-secondary mb-1">
                        {chk.is_satisfied ? "Reason to revoke (required)" : "Verification evidence (required)"}
                      </label>
                      <div className="flex flex-wrap items-start gap-1.5">
                        <input
                          id={`evidence-${chk.check_code}`}
                          type="text"
                          value={evidenceNotes[chk.check_code] ?? ""}
                          aria-invalid={evidenceErrors[chk.check_code] ? true : undefined}
                          aria-describedby={evidenceErrors[chk.check_code] ? `evidence-error-${chk.check_code}` : undefined}
                          onChange={(e) => {
                            setEvidenceNotes((prev) => ({ ...prev, [chk.check_code]: e.target.value }));
                            setEvidenceErrors((prev) => ({ ...prev, [chk.check_code]: "" }));
                          }}
                          placeholder={
                            chk.is_satisfied
                              ? "Why is this being revoked?"
                              : "What did you check? (ticket, screenshot, test run…)"
                          }
                          className="terminal-input flex-1 min-w-[180px] text-data font-mono min-h-[40px]"
                        />
                        <Button
                          variant={chk.is_satisfied ? "danger" : "primary"}
                          busy={attestingCode === chk.check_code}
                          busyLabel="Saving…"
                          disabled={attestingCode !== null}
                          onClick={() => requestAttest(chk.check_code, !chk.is_satisfied)}
                        >
                          {chk.is_satisfied ? "Revoke" : "Verify"}
                        </Button>
                      </div>
                      {evidenceErrors[chk.check_code] && (
                        <p id={`evidence-error-${chk.check_code}`} role="alert" className="mt-1 text-xs font-medium text-loss">
                          {evidenceErrors[chk.check_code]}
                        </p>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </fieldset>
          )}
        </section>

        <section
          id="settings-danger-zone"
          aria-labelledby="settings-danger-title"
          className="terminal-card p-4 space-y-3 scroll-mt-20 border-loss-border ring-1 ring-loss-border"
        >
          <SectionHeader
            title={<span id="settings-danger-title" className="text-loss">Danger Zone: Live Execution</span>}
            actions={
              currentMode ? (
                <StatusPill tone={currentMode.liveEnabled ? "live" : "paper"}>
                  Current: {currentMode.tradingMode} · {currentMode.brokerAdapter} · Live {currentMode.liveEnabled ? "ON" : "OFF"}
                </StatusPill>
              ) : (
                <StatusPill tone="warn">Current mode: Unavailable</StatusPill>
              )
            }
          />
          <p className="text-xs text-terminal-muted">
            LIVE_APPROVAL_REQUIRED + angel_one requires the ADMIN role, fresh MFA, vault/.env
            credentials, and every SEBI/NSE compliance check verified. Every switch is audit-logged
            with your reason.
          </p>
          {signedOut && <SignedOutSectionBanner />}
          {sectionErrors.mode && <PanelError message={sectionErrors.mode} />}
          {sectionNotices.mode && <NoticeBanner message={sectionNotices.mode} tone="success" />}

          <fieldset disabled={signedOut} className="space-y-3">
            <div className="grid sm:grid-cols-3 gap-2.5 text-xs font-mono items-end">
              <div>
                <label htmlFor="mode-trading-mode" className="block text-terminal-muted font-sans mb-1">
                  Trading Mode (pending)
                </label>
                <select
                  id="mode-trading-mode"
                  value={tradingModeInput}
                  onChange={(e) => setTradingModeInput(e.target.value as TradingModeInput)}
                  className="terminal-input w-full min-h-[40px]"
                >
                  <option value="PAPER">PAPER</option>
                  <option value="LIVE_APPROVAL_REQUIRED">LIVE_APPROVAL_REQUIRED</option>
                </select>
              </div>
              <div>
                <label htmlFor="mode-broker" className="block text-terminal-muted font-sans mb-1">
                  Broker Adapter (pending)
                </label>
                <select
                  id="mode-broker"
                  value={brokerAdapterInput}
                  onChange={(e) => setBrokerAdapterInput(e.target.value as BrokerInput)}
                  className="terminal-input w-full min-h-[40px]"
                >
                  <option value="mock">mock (Simulated)</option>
                  <option value="angel_one">angel_one (SmartAPI)</option>
                </select>
              </div>
              <label className="flex items-center gap-2 text-terminal-secondary font-sans cursor-pointer min-h-[44px]">
                <input
                  type="checkbox"
                  checked={liveEnabledInput}
                  onChange={(e) => setLiveEnabledInput(e.target.checked)}
                  className="w-4 h-4"
                />
                <span>Enable Live Execution (pending)</span>
              </label>
            </div>

            {currentMode && (
              <div className="text-xs font-mono tabular-nums" aria-live="polite">
                <span className="text-terminal-muted">Current: </span>
                <span className="font-semibold text-terminal-text">
                  {currentMode.tradingMode} · {currentMode.brokerAdapter} · Live {currentMode.liveEnabled ? "ON" : "OFF"}
                </span>
                {modeChanged ? (
                  <>
                    <span className="text-terminal-muted"> → Pending: </span>
                    <span className={`font-semibold ${isLiveTransition ? "text-loss" : "text-info"}`}>
                      {pendingMode.tradingMode} · {pendingMode.brokerAdapter} · Live {pendingMode.liveEnabled ? "ON" : "OFF"}
                    </span>
                  </>
                ) : (
                  <span className="text-terminal-muted"> · No pending changes</span>
                )}
              </div>
            )}

            {modeValidationErrors.length > 0 && (
              <div role="alert" className="rounded-md border border-loss-border bg-loss-bg text-loss px-3 py-2 text-xs space-y-0.5">
                {modeValidationErrors.map((e, i) => (
                  <div key={i}>{e}</div>
                ))}
              </div>
            )}

            {liveBlockers.length > 0 && (
              <div role="alert" className="rounded-md border border-warn-border bg-warn-bg text-warn px-3 py-2 text-xs">
                <div className="font-semibold">Live enable is blocked until these are resolved:</div>
                <ul className="list-disc pl-4 mt-1 space-y-0.5">
                  {liveBlockers.map((b, i) => (
                    <li key={i} className="break-words">{b}</li>
                  ))}
                </ul>
              </div>
            )}

            <div>
              <label htmlFor="mode-reason" className="block text-xs font-medium text-terminal-secondary mb-1">
                Audit reason {isLiveTransition ? "(required, specific — recorded in the audit log)" : "(required)"}
              </label>
              <input
                id="mode-reason"
                type="text"
                value={modeReason}
                aria-invalid={modeReasonError ? true : undefined}
                aria-describedby={modeReasonError ? "mode-reason-error" : undefined}
                onChange={(e) => {
                  setModeReason(e.target.value);
                  setModeReasonError(null);
                }}
                placeholder={isLiveTransition ? "e.g. Enabling live after compliance review 2026-12-18" : "Why is the mode changing?"}
                className="terminal-input w-full min-h-[40px]"
              />
              {modeReasonError && (
                <p id="mode-reason-error" role="alert" className="mt-1 text-xs font-medium text-loss">
                  {modeReasonError}
                </p>
              )}
            </div>

            {showStepUp && isLiveTransition && (
              <div className="rounded-md border border-loss-border bg-loss-bg/60 p-3 space-y-2">
                <div className="text-xs font-semibold text-loss">
                  Fresh MFA step-up required before live execution can be enabled.
                </div>
                {stepUpValid ? (
                  <div className="text-xs text-profit font-medium" role="status">
                    MFA verified — valid for {Math.max(0, Math.ceil(((stepUpVerifiedUntil ?? now ?? 0) - (now ?? 0)) / 1000))}s.
                  </div>
                ) : (
                  <div className="flex flex-wrap gap-2 items-end">
                    <div>
                      <label htmlFor="mode-stepup-code" className="block text-xs font-medium text-terminal-secondary mb-1">
                        TOTP code
                      </label>
                      <input
                        id="mode-stepup-code"
                        type="text"
                        inputMode="numeric"
                        pattern="[0-9]*"
                        autoComplete="one-time-code"
                        maxLength={6}
                        aria-invalid={stepUpError ? true : undefined}
                        aria-describedby={stepUpError ? "mode-stepup-error" : undefined}
                        value={stepUpCode}
                        onChange={(e) => {
                          setStepUpCode(e.target.value.replace(/\D/g, "").slice(0, 6));
                          setStepUpError(null);
                        }}
                        placeholder="123456"
                        className="terminal-input font-mono min-h-[44px]"
                      />
                    </div>
                    <Button variant="live" busy={verifyingStepUp} busyLabel="Verifying…" onClick={() => void verifyStepUp()}>
                      Verify MFA &amp; continue
                    </Button>
                  </div>
                )}
                {stepUpError && (
                  <p id="mode-stepup-error" role="alert" className="text-xs font-medium text-loss">
                    {stepUpError}
                  </p>
                )}
              </div>
            )}

            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant={isLiveTransition ? "live" : "primary"}
                busy={applyingMode}
                busyLabel="Applying…"
                disabled={
                  !modeChanged ||
                  modeValidationErrors.length > 0 ||
                  liveBlockers.length > 0 ||
                  applyingMode
                }
                onClick={handleApplyModeClick}
              >
                {isLiveTransition
                  ? stepUpValid
                    ? "Review & Enable Live Execution"
                    : "Verify MFA to Enable Live"
                  : "Review Mode Switch"}
              </Button>
              {!modeChanged && currentMode && (
                <span className="text-xs text-terminal-muted">Change a pending value to apply a switch.</span>
              )}
            </div>
          </fieldset>
        </section>
      </div>

      <ConfirmAction
        open={modeConfirmOpen}
        title={isLiveTransition ? "Enable live execution?" : "Switch execution mode?"}
        tone={isLiveTransition ? "live" : "default"}
        confirmLabel={isLiveTransition ? "Enable live execution" : "Apply mode switch"}
        busy={applyingMode}
        requireText={isLiveTransition ? "LIVE" : undefined}
        requireCheckboxLabel={
          isLiveTransition
            ? "I understand real orders can be placed with money once proposals are approved."
            : "I understand this changes how orders are routed from now on."
        }
        body={
          <div className="space-y-2">
            <dl className="grid grid-cols-2 gap-2 font-mono tabular-nums">
              <div>
                <dt className="text-terminal-muted">Current</dt>
                <dd className="font-semibold text-terminal-text">
                  {currentMode ? `${currentMode.tradingMode} · ${currentMode.brokerAdapter} · Live ${currentMode.liveEnabled ? "ON" : "OFF"}` : "Unavailable"}
                </dd>
              </div>
              <div>
                <dt className="text-terminal-muted">Pending</dt>
                <dd className={`font-semibold ${isLiveTransition ? "text-loss" : "text-terminal-text"}`}>
                  {pendingMode.tradingMode} · {pendingMode.brokerAdapter} · Live {pendingMode.liveEnabled ? "ON" : "OFF"}
                </dd>
              </div>
            </dl>
            {isLiveTransition && (
              <>
                <div>
                  <div className="font-semibold text-terminal-text">Capital at risk</div>
                  {capitalAtRisk ? (
                    <p className="font-mono tabular-nums">
                      Capital {formatInr(capitalAtRisk.capital, 0)} · Max risk per trade{" "}
                      {capitalAtRisk.perTradeMax !== null ? formatInr(capitalAtRisk.perTradeMax, 0) : "Unavailable"} (
                      {capitalAtRisk.maxRiskPct}%) · Daily loss limit{" "}
                      {capitalAtRisk.dailyLimit !== null ? formatInr(capitalAtRisk.dailyLimit, 0) : "Unavailable"} (
                      {capitalAtRisk.dailyPct}%)
                    </p>
                  ) : (
                    <p>Capital at risk: Unavailable from API.</p>
                  )}
                </div>
                <div>
                  <div className="font-semibold text-terminal-text">Compliance gate</div>
                  {unverifiedChecks.length > 0 ? (
                    <p className="text-loss">
                      {unverifiedChecks.length} check(s) still unverified — the server will reject this switch.
                    </p>
                  ) : (
                    <p>All compliance checks verified. Broker: {brokerConfigured ? "vault credentials stored" : "using .env credentials"} (active client {activeClientMasked ?? "Unavailable"}).</p>
                  )}
                </div>
                <p className="font-mono" role="status">
                  MFA step-up: {stepUpValid ? `verified (${Math.max(0, Math.ceil(((stepUpVerifiedUntil ?? now ?? 0) - (now ?? 0)) / 1000))}s left)` : "not verified"}
                </p>
              </>
            )}
            <p>
              Audit reason: <span className="font-medium text-terminal-text">“{modeReason.trim()}”</span>
            </p>
          </div>
        }
        onConfirm={() => void applyMode()}
        onCancel={() => setModeConfirmOpen(false)}
      />

      <ConfirmAction
        open={pendingAttest !== null}
        title={
          pendingAttest
            ? pendingAttest.satisfied
              ? `Verify compliance check ${pendingAttest.checkCode}?`
              : `Revoke compliance check ${pendingAttest.checkCode}?`
            : "Update compliance check?"
        }
        tone={pendingAttest?.satisfied ? "default" : "danger"}
        confirmLabel={pendingAttest?.satisfied ? "Verify check" : "Revoke check"}
        busy={attestingCode !== null}
        requireCheckboxLabel={
          pendingAttest?.satisfied
            ? "I attest this check is genuinely satisfied and the evidence below accurate."
            : "I understand revoking locks live execution until this check is re-verified."
        }
        body={
          pendingAttest ? (
            <div className="space-y-2">
              <p>
                {pendingAttest.satisfied
                  ? "Verifying this SEBI/NSE check helps unlock live execution. It is recorded with your identity, timestamp and evidence."
                  : "Revoking marks this check PENDING and locks live execution until it is verified again. Your reason recorded."}
              </p>
              <p>
                {pendingAttest.satisfied ? "Evidence" : "Reason"}:{" "}
                <span className="font-medium text-terminal-text">“{(evidenceNotes[pendingAttest.checkCode] || "").trim()}”</span>
              </p>
              <p className="font-mono">
                Check: {pendingAttest.checkCode}
                {profile ? ` · Attesting as ${profile.email} (${profile.role})` : ""}
              </p>
            </div>
          ) : null
        }
        onConfirm={() => void confirmAttest()}
        onCancel={() => setPendingAttest(null)}
      />

      <ConfirmAction
        open={vaultDeleteOpen}
        title="Clear vault credentials and use .env?"
        tone="danger"
        confirmLabel="Clear vault & use .env"
        busy={vaultDeleteBusy}
        requireCheckboxLabel="I understand the encrypted vault credentials will be deactivated and .env take over."
        body={
          <div className="space-y-3">
            <p>
              The DB vault credential (client {vaultClientMasked ?? "Unavailable"}) will be deactivated.
              The terminal falls back to the .env SmartAPI credentials (active client after clear is
              reported by the server). This requires a fresh MFA code.
            </p>
            <div>
              <label htmlFor="vault-delete-mfa" className="block font-medium text-terminal-text mb-1">
                MFA code
              </label>
              <input
                id="vault-delete-mfa"
                type="text"
                inputMode="numeric"
                pattern="[0-9]*"
                autoComplete="one-time-code"
                maxLength={6}
                aria-invalid={vaultDeleteError ? true : undefined}
                aria-describedby={vaultDeleteError ? "vault-delete-error" : undefined}
                value={vaultDeleteMfaCode}
                onChange={(e) => {
                  setVaultDeleteMfaCode(e.target.value.replace(/\D/g, "").slice(0, 6));
                  setVaultDeleteError(null);
                }}
                placeholder="123456"
                className="terminal-input w-full font-mono min-h-[44px]"
              />
              {vaultDeleteError && (
                <p id="vault-delete-error" role="alert" className="mt-1 text-xs font-medium text-loss">
                  {vaultDeleteError}
                </p>
              )}
            </div>
          </div>
        }
        onConfirm={() => void deleteVaultCreds()}
        onCancel={() => setVaultDeleteOpen(false)}
      />
    </AppShell>
  );
}

interface MLArtifactInfo {
  model_active: boolean;
  model_version?: string;
  version?: string;
  oos_roc_auc?: number | null;
  brier_score?: number | null;
  sample_count?: number | null;
  shadow_only?: boolean;
  promoted?: boolean;
}

interface HealthExtended {
  providers?: Record<string, boolean>;
  two_tier_fast_mode?: boolean;
  model_health?: Record<string, { latency_ms?: number; failures?: number; calls?: number }>;
  ml_status?: Record<string, MLArtifactInfo>;
  options_meta_model?: MLArtifactInfo;
  delivery_meta_model?: MLArtifactInfo;
}

function MLAndMultiProviderPanel({
  selectedProfile,
  temperature,
  maxTokens,
  disabled,
  onSaved,
  onError,
}: {
  selectedProfile: string;
  temperature: string;
  maxTokens: string;
  disabled: boolean;
  onSaved: () => void;
  onError: (message: string) => void;
}) {
  const [extHealth, setExtHealth] = useState<HealthExtended | null>(null);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [trainingMl, setTrainingMl] = useState(false);
  const [mlNote, setMlNote] = useState<{ tone: "success" | "error"; text: string } | null>(null);
  const [providerChoice, setProviderChoice] = useState<string>("nvidia_nim");
  const [overrideModelId, setOverrideModelId] = useState<string>("");
  const [assigning, setAssigning] = useState(false);

  const loadHealth = useCallback(async () => {
    try {
      const res = await apiRequest<HealthExtended>("/ai/health");
      setExtHealth(res);
      setHealthError(null);
    } catch (err) {
      setHealthError(err instanceof Error ? err.message : "AI health request failed");
    }
  }, []);

  useEffect(() => {
    if (!disabled) void loadHealth();
  }, [disabled, loadHealth]);

  const trainMl = async () => {
    setTrainingMl(true);
    setMlNote(null);
    try {
      const res = await apiRequest<Record<string, unknown>>("/ai/ml/train", { method: "POST" });
      setMlNote({ tone: "success", text: `Walk-forward training completed: ${JSON.stringify(res)}` });
      await loadHealth();
    } catch (err) {
      setMlNote({ tone: "error", text: err instanceof Error ? err.message : "ML training failed" });
    } finally {
      setTrainingMl(false);
    }
  };

  const assignProviderModel = async () => {
    if (!overrideModelId.trim()) {
      setMlNote({ tone: "error", text: "Enter a provider model ID first." });
      return;
    }
    const temp = Number(temperature);
    const tokens = Number(maxTokens);
    if (!Number.isFinite(temp) || temp < 0 || temp > 2 || !Number.isInteger(tokens) || tokens < 128 || tokens > 8192) {
      setMlNote({ tone: "error", text: "Fix temperature (0–2) and max tokens (128–8192) above before routing." });
      return;
    }
    setAssigning(true);
    setMlNote(null);
    try {
      await apiRequest("/ai/models/config", {
        method: "PUT",
        body: JSON.stringify({
          profile_name: selectedProfile,
          provider: providerChoice,
          model_id: overrideModelId.trim(),
          temperature: temp.toFixed(2),
          max_tokens: tokens,
        }),
      });
      setOverrideModelId("");
      onSaved();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "Provider model update failed";
      setMlNote({ tone: "error", text: msg });
      onError(msg);
    } finally {
      setAssigning(false);
    }
  };

  const mlEntries: Array<[string, MLArtifactInfo]> = extHealth?.ml_status
    ? Object.entries(extHealth.ml_status)
    : [
        ...(extHealth?.options_meta_model ? [["options_meta_model", extHealth.options_meta_model] as [string, MLArtifactInfo]] : []),
        ...(extHealth?.delivery_meta_model ? [["delivery_meta_model", extHealth.delivery_meta_model] as [string, MLArtifactInfo]] : []),
      ];

  return (
    <div className="border-t border-terminal-border pt-3 space-y-2.5 text-xs">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-semibold text-terminal-text">Multi-Provider &amp; LightGBM Meta-Models</span>
        {extHealth?.two_tier_fast_mode && (
          <StatusPill tone="profit">TWO-TIER FAST MODE</StatusPill>
        )}
      </div>
      {healthError && <PanelError message={healthError} onRetry={() => void loadHealth()} />}

      {extHealth?.providers && (
        <div className="flex flex-wrap gap-1.5 text-meta font-mono">
          {Object.entries(extHealth.providers).map(([prov, ok]) => (
            <StatusPill key={prov} tone={ok ? "profit" : "neutral"}>
              {prov}: {ok ? "READY" : "OFF"}
            </StatusPill>
          ))}
        </div>
      )}

      <fieldset disabled={disabled} className="space-y-2">
        <div className="grid grid-cols-1 sm:grid-cols-3 gap-1.5">
          <div>
            <label htmlFor="provider-choice" className="sr-only">Provider</label>
            <select
              id="provider-choice"
              value={providerChoice}
              onChange={(e) => setProviderChoice(e.target.value)}
              className="terminal-input font-mono text-data w-full min-h-[40px]"
            >
              <option value="nvidia_nim">nvidia_nim</option>
              <option value="gemini">gemini</option>
              <option value="openai">openai</option>
              <option value="anthropic">anthropic</option>
              <option value="openrouter">openrouter</option>
            </select>
          </div>
          <div>
            <label htmlFor="provider-model-id" className="sr-only">Provider model ID</label>
            <input
              id="provider-model-id"
              type="text"
              value={overrideModelId}
              onChange={(e) => setOverrideModelId(e.target.value)}
              placeholder="Provider model ID..."
              className="terminal-input font-mono text-data w-full min-h-[40px]"
            />
          </div>
          <Button variant="outline" busy={assigning} busyLabel="Routing…" onClick={() => void assignProviderModel()}>
            Route {selectedProfile}
          </Button>
        </div>
        <p className="text-data text-terminal-muted">
          Routing uses the temperature ({temperature}) and max tokens ({maxTokens}) set above.
          {providerChoice !== "nvidia_nim"
            ? " The NIM catalog validation does not apply to this provider — double-check the model ID."
            : ""}
        </p>

        <div className="flex flex-wrap items-center justify-between gap-2 pt-1">
          <div className="text-data font-mono text-terminal-muted space-y-0.5 tabular-nums">
            {mlEntries.length > 0
              ? mlEntries.map(([name, info]) => (
                  <div key={name}>
                    {name}: {info.shadow_only ? "SHADOW" : info.model_active ? "ACTIVE" : "UNTRAINED"}
                    {info.version ?? info.model_version ? ` · ${info.version ?? info.model_version}` : ""}
                    {typeof info.oos_roc_auc === "number" ? ` · OOS AUC ${info.oos_roc_auc.toFixed(3)}` : ""}
                    {typeof info.brier_score === "number" ? ` · Brier ${info.brier_score.toFixed(3)}` : ""}
                    {typeof info.sample_count === "number" ? ` · n=${info.sample_count}` : ""}
                  </div>
                ))
              : disabled
                ? "Sign in to view ML artifact status."
                : healthError
                  ? "ML artifact status unavailable."
                  : "Checking LightGBM artifacts..."}
          </div>
          <Button variant="primary" busy={trainingMl} busyLabel="Training…" onClick={() => void trainMl()}>
            Train &amp; Walk-Forward ML
          </Button>
        </div>
      </fieldset>
      {mlNote && (
        <div
          role={mlNote.tone === "error" ? "alert" : "status"}
          className={`text-data font-mono break-words ${mlNote.tone === "error" ? "text-loss" : "text-profit"}`}
        >
          {mlNote.text}
        </div>
      )}
    </div>
  );
}
