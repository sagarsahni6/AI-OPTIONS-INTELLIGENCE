"use client";

import React, { useState } from "react";
import { ChevronDown, ChevronUp, RefreshCw, Target } from "lucide-react";
import { Button, StatusPill } from "@/components/common/ui";
import {
  GENERATOR_FAMILIES,
  GENERATOR_UNDERLYINGS,
  PRESETS,
  applyPreset,
  type GeneratorDirection,
  type GeneratorExpiryMode,
  type GeneratorFormErrors,
  type GeneratorFormState,
  type GeneratorHorizon,
  type GeneratorPayoffType,
  type GeneratorPreflight,
} from "@/components/tools/generatorData";
import { formatInr, formatIstDateTime, formatNumber } from "@/lib/format";

const CAPITAL_CHIPS: Array<{ label: string; value: string }> = [
  { label: "Profile", value: "" },
  { label: "₹50k", value: "50000" },
  { label: "₹1L", value: "100000" },
  { label: "₹2L", value: "200000" },
  { label: "₹5L", value: "500000" },
  { label: "₹10L", value: "1000000" },
];

function formatAge(seconds: number | null): string {
  if (seconds === null) return "unknown";
  if (seconds < 60) return `${seconds}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s ago`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m ago`;
}

export function GeneratorControlBar({
  form,
  onChange,
  errors,
  onClearErrors,
  preflight,
  preflightLoading,
  onRefreshPreflight,
  generating,
  onGenerate,
  minCapHint,
}: {
  form: GeneratorFormState;
  onChange: (updater: (prev: GeneratorFormState) => GeneratorFormState) => void;
  errors: GeneratorFormErrors;
  onClearErrors: () => void;
  preflight: GeneratorPreflight | null;
  preflightLoading: boolean;
  onRefreshPreflight: () => void;
  generating: boolean;
  onGenerate: () => void;
  minCapHint: number | null;
}) {
  const [filtersOpen, setFiltersOpen] = useState(false);

  const selectedFamilies = form.families ?? [];
  const activeFilterCount =
    selectedFamilies.length +
    ((form.direction ?? "ALL") !== "ALL" ? 1 : 0) +
    ((form.payoffType ?? "ALL") !== "ALL" ? 1 : 0) +
    ((form.wingWidthMinSteps ?? "").trim() !== "" || (form.wingWidthMaxSteps ?? "").trim() !== "" ? 1 : 0);

  const toggleFamily = (code: string) => {
    onChange((prev) => {
      const cur = prev.families ?? [];
      const next = cur.includes(code) ? cur.filter((c) => c !== code) : [...cur, code];
      return { ...prev, families: next };
    });
  };

  const liveStale = preflight?.liveChain.isStale ?? false;

  return (
    <section aria-label="Generator controls" className="terminal-card p-3.5 space-y-3">
      {/* Pre-flight freshness strip */}
      <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-terminal-border bg-terminal-bg px-3 py-2 text-data">
        <div className="flex flex-wrap items-center gap-2">
          {preflight ? (
            <>
              <StatusPill tone={preflight.market.isOpen ? "profit" : "warn"}>
                Market: {preflight.market.label}
              </StatusPill>
              <StatusPill tone={liveStale ? "warn" : "profit"}>
                Live chain:{" "}
                {preflight.liveChain.available
                  ? `${formatAge(preflight.liveChain.ageSeconds)}${liveStale ? " (stale)" : ""}`
                  : "unavailable"}
              </StatusPill>
              {preflight.liveChain.spotPrice !== null && (
                <span className="font-mono text-terminal-secondary tabular-nums">
                  {preflight.underlying} {formatNumber(preflight.liveChain.spotPrice, 2)}
                </span>
              )}
              {preflight.recordedChain.available && preflight.recordedChain.latestSnapshotTsUtc && (
                <span className="text-terminal-muted">
                  Recorded: {formatIstDateTime(preflight.recordedChain.latestSnapshotTsUtc)} (
                  {formatNumber(preflight.recordedChain.snapshotCount, 0)} snaps)
                </span>
              )}
            </>
          ) : (
            <span className="text-terminal-muted">
              {preflightLoading ? "Checking chain freshness…" : "Pre-flight status unavailable."}
            </span>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {preflight && liveStale && preflight.recordedChain.available && form.source === "LIVE" && (
            <Button
              variant="outline"
              onClick={() => onChange((prev) => ({ ...prev, source: "RECORDED" }))}
            >
              Use recorded snapshot
            </Button>
          )}
          <Button
            variant="outline"
            busy={preflightLoading}
            onClick={onRefreshPreflight}
            aria-label="Refresh pre-flight status"
          >
            <RefreshCw className="h-3.5 w-3.5" aria-hidden="true" />
            Refresh
          </Button>
        </div>
      </div>

      {/* Presets row */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Presets">
          <span className="text-data font-semibold uppercase tracking-wide text-terminal-muted mr-1">
            Presets
          </span>
          {PRESETS.map((preset) => (
            <Button
              key={preset.code}
              variant="outline"
              pressed={form.presetCode === preset.code}
              title={preset.description}
              onClick={() => {
                onChange((prev) => applyPreset(prev, preset));
                onClearErrors();
              }}
            >
              {preset.label}
            </Button>
          ))}
        </div>
        <Button
          variant="outline"
          aria-expanded={filtersOpen}
          onClick={() => setFiltersOpen((v) => !v)}
        >
          {filtersOpen ? <ChevronUp className="h-3.5 w-3.5" aria-hidden="true" /> : <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />}
          Filters{activeFilterCount > 0 ? ` (${activeFilterCount})` : ""}
        </Button>
      </div>

      {/* Primary controls */}
      <div className="grid grid-cols-1 gap-3 lg:grid-cols-12 lg:items-end">
        <div className="lg:col-span-2 space-y-1">
          <label htmlFor="gen-underlying" className="block text-data font-medium text-terminal-text">
            Underlying
          </label>
          <select
            id="gen-underlying"
            value={form.underlying}
            onChange={(e) =>
              onChange((prev) => ({
                ...prev,
                underlying: e.target.value,
                expiryDate: "",
              }))
            }
            className="terminal-input w-full min-h-[40px]"
          >
            {GENERATOR_UNDERLYINGS.map((u) => (
              <option key={u} value={u}>
                {u}
              </option>
            ))}
          </select>
        </div>

        <div className="lg:col-span-2 space-y-1">
          <label htmlFor="gen-expiry" className="block text-data font-medium text-terminal-text">
            Expiry
          </label>
          <select
            id="gen-expiry"
            value={form.expiryMode === "MULTI" ? "__MULTI__" : form.expiryDate ?? ""}
            onChange={(e) => {
              const val = e.target.value;
              if (val === "__MULTI__") {
                onChange((prev) => ({ ...prev, expiryMode: "MULTI" as GeneratorExpiryMode, expiryDate: "" }));
              } else {
                onChange((prev) => ({ ...prev, expiryMode: "SINGLE" as GeneratorExpiryMode, expiryDate: val }));
              }
            }}
            className="terminal-input w-full min-h-[40px]"
          >
            <option value="">Nearest active</option>
            <option value="__MULTI__">Compare all active (≤3)</option>
            {(preflight?.expiries ?? []).map((exp) => (
              <option key={exp.expiryDate} value={exp.expiryDate}>
                {exp.expiryDate} ({exp.dte}d · {exp.tag === "MONTHLY" ? "M" : "W"})
              </option>
            ))}
          </select>
        </div>

        <div className="lg:col-span-2 space-y-1">
          <label htmlFor="gen-horizon" className="block text-data font-medium text-terminal-text">
            Holding horizon
          </label>
          <select
            id="gen-horizon"
            value={form.horizon ?? "AUTO"}
            onChange={(e) =>
              onChange((prev) => ({ ...prev, horizon: e.target.value as GeneratorHorizon }))
            }
            className="terminal-input w-full min-h-[40px]"
          >
            <option value="AUTO">Auto (match DTE)</option>
            <option value="INTRADAY">Intraday (≤4h)</option>
            <option value="TO_EXPIRY">To expiry</option>
          </select>
        </div>

        <div className="lg:col-span-2 space-y-1">
          <label htmlFor="gen-pop" className="flex items-baseline justify-between text-data font-medium text-terminal-text">
            <span>POP target</span>
            <output htmlFor="gen-pop" className="font-mono font-bold tabular-nums text-info">
              {formatNumber(form.popTargetPct, 0)}%
            </output>
          </label>
          <input
            id="gen-pop"
            type="range"
            min={5}
            max={95}
            step={1}
            value={form.popTargetPct}
            aria-invalid={errors.popTargetPct ? true : undefined}
            onChange={(e) =>
              onChange((prev) => ({ ...prev, popTargetPct: Number(e.target.value), presetCode: null }))
            }
            className="w-full min-h-[40px] accent-[var(--info-solid)]"
          />
          {errors.popTargetPct && (
            <p role="alert" className="text-data font-semibold text-loss">{errors.popTargetPct}</p>
          )}
        </div>

        <div className="lg:col-span-1 space-y-1">
          <label htmlFor="gen-profit" className="block text-data font-medium text-terminal-text">
            Profit %
          </label>
          <input
            id="gen-profit"
            type="number"
            inputMode="decimal"
            step="0.5"
            min="0"
            value={form.profitTargetPct}
            placeholder="opt"
            onChange={(e) =>
              onChange((prev) => ({ ...prev, profitTargetPct: e.target.value, presetCode: null }))
            }
            className="terminal-input w-full min-h-[40px]"
          />
        </div>

        <div className="lg:col-span-1 space-y-1">
          <label htmlFor="gen-maxloss" className="block text-data font-medium text-terminal-text">
            Loss %
          </label>
          <input
            id="gen-maxloss"
            type="number"
            inputMode="decimal"
            step="0.5"
            min="0"
            max="100"
            value={form.maxLossPct}
            placeholder="opt"
            onChange={(e) =>
              onChange((prev) => ({ ...prev, maxLossPct: e.target.value, presetCode: null }))
            }
            className="terminal-input w-full min-h-[40px]"
          />
        </div>

        <div className="lg:col-span-2 flex items-end gap-2">
          <div className="flex-1 space-y-1">
            <label htmlFor="gen-source" className="block text-data font-medium text-terminal-text">
              Source
            </label>
            <select
              id="gen-source"
              value={form.source}
              onChange={(e) =>
                onChange((prev) => ({ ...prev, source: e.target.value as "LIVE" | "RECORDED" }))
              }
              className="terminal-input w-full min-h-[40px]"
            >
              <option value="LIVE">Live</option>
              <option value="RECORDED">Recorded</option>
            </select>
          </div>
          <Button variant="primary" busy={generating} busyLabel="Running…" onClick={onGenerate}>
            <Target className="h-3.5 w-3.5" aria-hidden="true" />
            Generate
          </Button>
        </div>
      </div>

      {/* Capital row with resolved profile capital + quick chips + min 1-lot hint */}
      <div className="flex flex-wrap items-center gap-2 text-data">
        <label htmlFor="gen-capital" className="font-medium text-terminal-text">
          Capital ₹
        </label>
        <input
          id="gen-capital"
          type="number"
          inputMode="numeric"
          step="5000"
          min="0"
          value={form.capitalInr}
          placeholder={
            preflight?.profile.capitalInr
              ? `Profile (${formatInr(preflight.profile.capitalInr, 0)})`
              : "Profile capital"
          }
          onChange={(e) =>
            onChange((prev) => ({ ...prev, capitalInr: e.target.value, presetCode: null }))
          }
          className="terminal-input w-44 min-h-[36px]"
        />
        <div className="flex flex-wrap gap-1" role="group" aria-label="Quick capital presets">
          {CAPITAL_CHIPS.map((chip) => {
            const active = form.capitalInr.trim() === chip.value;
            return (
              <button
                key={chip.label}
                type="button"
                onClick={() => onChange((prev) => ({ ...prev, capitalInr: chip.value, presetCode: null }))}
                className={`rounded border px-2 py-1 text-data font-medium transition-colors ${
                  active
                    ? "border-info-border bg-info-bg text-info"
                    : "border-terminal-border bg-terminal-bg text-terminal-secondary hover:bg-terminal-surface"
                }`}
              >
                {chip.label}
              </button>
            );
          })}
        </div>
        {preflight?.profile.riskPerTradePct !== null && preflight?.profile.riskPerTradePct !== undefined && (
          <span className="text-terminal-muted">
            Tier risk: {formatNumber(preflight.profile.riskPerTradePct, 2)}%
            {preflight.profile.tierRiskBudgetInr !== null
              ? ` (${formatInr(preflight.profile.tierRiskBudgetInr, 0)} on profile)`
              : ""}
          </span>
        )}
        {minCapHint !== null && (
          <span className="font-medium text-warn">
            Min capital for 1 lot on last run: {formatInr(minCapHint, 0)}
          </span>
        )}
        {(errors.capitalInr || errors.profitTargetPct || errors.maxLossPct || errors.wingWidth) && (
          <span role="alert" className="font-semibold text-loss">
            {errors.capitalInr ?? errors.profitTargetPct ?? errors.maxLossPct ?? errors.wingWidth}
          </span>
        )}
      </div>

      {/* Expandable filters: 8 existing families, direction, credit/debit, wing width */}
      {filtersOpen && (
        <div className="space-y-3 rounded-md border border-terminal-border bg-terminal-bg p-3">
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <span className="text-data font-semibold uppercase tracking-wide text-terminal-muted">
                Structure families (leave empty for all 8)
              </span>
              {selectedFamilies.length > 0 && (
                <button
                  type="button"
                  onClick={() => onChange((prev) => ({ ...prev, families: [] }))}
                  className="text-data text-info hover:underline"
                >
                  Clear families
                </button>
              )}
            </div>
            <div className="flex flex-wrap gap-1.5">
              {GENERATOR_FAMILIES.map((fam) => {
                const active = selectedFamilies.includes(fam.code);
                return (
                  <button
                    key={fam.code}
                    type="button"
                    aria-pressed={active}
                    onClick={() => toggleFamily(fam.code)}
                    className={`rounded border px-2.5 py-1 text-data font-medium transition-colors ${
                      active
                        ? "border-info-border bg-info-bg text-info"
                        : "border-terminal-border bg-terminal-panel text-terminal-secondary hover:bg-terminal-surface"
                    }`}
                  >
                    {fam.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <div className="space-y-1">
              <label htmlFor="gen-direction" className="block text-data font-medium text-terminal-text">
                Direction
              </label>
              <select
                id="gen-direction"
                value={form.direction ?? "ALL"}
                onChange={(e) =>
                  onChange((prev) => ({ ...prev, direction: e.target.value as GeneratorDirection }))
                }
                className="terminal-input w-full min-h-[38px]"
              >
                <option value="ALL">All directions</option>
                <option value="BULLISH">Bullish</option>
                <option value="BEARISH">Bearish</option>
                <option value="NEUTRAL">Neutral</option>
              </select>
            </div>
            <div className="space-y-1">
              <label htmlFor="gen-payoff" className="block text-data font-medium text-terminal-text">
                Credit / Debit
              </label>
              <select
                id="gen-payoff"
                value={form.payoffType ?? "ALL"}
                onChange={(e) =>
                  onChange((prev) => ({ ...prev, payoffType: e.target.value as GeneratorPayoffType }))
                }
                className="terminal-input w-full min-h-[38px]"
              >
                <option value="ALL">All (credit &amp; debit)</option>
                <option value="CREDIT">Credit only</option>
                <option value="DEBIT">Debit only</option>
              </select>
            </div>
            <div className="grid grid-cols-2 gap-2">
              <div className="space-y-1">
                <label htmlFor="gen-wmin" className="block text-data font-medium text-terminal-text">
                  Min wing (steps)
                </label>
                <input
                  id="gen-wmin"
                  type="number"
                  min={1}
                  max={6}
                  step={1}
                  value={form.wingWidthMinSteps ?? ""}
                  placeholder="1"
                  onChange={(e) => onChange((prev) => ({ ...prev, wingWidthMinSteps: e.target.value }))}
                  className="terminal-input w-full min-h-[38px]"
                />
              </div>
              <div className="space-y-1">
                <label htmlFor="gen-wmax" className="block text-data font-medium text-terminal-text">
                  Max wing (steps)
                </label>
                <input
                  id="gen-wmax"
                  type="number"
                  min={1}
                  max={6}
                  step={1}
                  value={form.wingWidthMaxSteps ?? ""}
                  placeholder="6"
                  onChange={(e) => onChange((prev) => ({ ...prev, wingWidthMaxSteps: e.target.value }))}
                  className="terminal-input w-full min-h-[38px]"
                />
              </div>
            </div>
          </div>
        </div>
      )}
    </section>
  );
}
