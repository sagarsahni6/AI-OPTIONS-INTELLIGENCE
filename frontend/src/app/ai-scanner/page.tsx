"use client";

import React, { useState } from "react";
import { Radar } from "lucide-react";
import { AppShell } from "@/components/common/AppShell";
import { ProvenanceBadge } from "@/components/common/ProvenanceBadge";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface ScanCandidate {
  strategy_code: string;
  direction: string;
  trading_style: string;
  rationale: string;
  invalidation_rule: string;
  ttl_seconds: number;
}

interface ScanAnalysis {
  analysis_id: string;
  timestamp: string;
  instrument: string;
  market_regime: string;
  bias: string;
  confidence: number;
  supporting_evidence: string[];
  contradictory_evidence: string[];
  strategy_candidates: ScanCandidate[];
  data_quality: string;
  risk_flags: string[];
  decision: "CANDIDATE" | "WAIT" | "REJECT";
  explanation: string;
}

interface ScanResultItem {
  run_id: string;
  trigger_reason: string;
  validation_verdict: string;
  nim_configured: boolean;
  analysis: ScanAnalysis;
}

export default function AIScannerPage() {
  const [results, setResults] = useState<ScanResultItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function runScan() {
    if (!getStoredAccessToken()) {
      setError("Sign in on /login as TRADER or ADMIN to execute AI market scans.");
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const res = await apiRequest<{ count: number; results: ScanResultItem[] }>("/ai/scan", {
        method: "POST",
        body: JSON.stringify({
          instruments: ["NIFTY", "BANKNIFTY", "FINNIFTY"],
          timeframe: "5m",
        }),
      });
      setResults(res.results);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Scan failed");
    } finally {
      setLoading(false);
    }
  }

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2 border-b border-terminal-border pb-3">
          <div>
            <div className="flex items-center gap-2">
              <h1 className="text-lg font-semibold text-white">AI Market Scanner</h1>
              <ProvenanceBadge label="PAPER" />
            </div>
            <p className="text-xs text-terminal-muted">
              Multi-agent evaluation gated by Independent Validation — sorted by validation quality, not raw confidence
            </p>
          </div>
          <button
            type="button"
            onClick={runScan}
            disabled={loading}
            className="inline-flex items-center gap-2 px-3 py-1.5 rounded bg-sky-600 hover:bg-sky-500 disabled:opacity-60 text-xs font-medium text-white"
          >
            <Radar className="w-3.5 h-3.5" />
            <span>{loading ? "Scanning..." : "Run Multi-Agent Scan"}</span>
          </button>
        </div>

        {error && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {error}
          </div>
        )}

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          {results.map((item) => {
            const a = item.analysis;
            const decisionStyle =
              a.decision === "CANDIDATE"
                ? "border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                : a.decision === "REJECT"
                  ? "border-rose-500/40 bg-rose-500/10 text-rose-300"
                  : "border-amber-500/40 bg-amber-500/10 text-amber-300";

            return (
              <div
                key={item.run_id}
                className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-3"
              >
                <div className="flex items-center justify-between">
                  <div>
                    <div className="text-base font-mono font-semibold text-white">{a.instrument}</div>
                    <div className="text-[11px] font-mono text-terminal-muted">
                      {a.market_regime} · {a.bias}
                    </div>
                  </div>
                  <span className={`text-[11px] font-mono px-2 py-0.5 rounded border ${decisionStyle}`}>
                    {a.decision}
                  </span>
                </div>

                <div className="text-xs text-slate-300">{a.explanation}</div>

                <div className="grid grid-cols-2 gap-2 text-[11px] font-mono">
                  <div className="rounded bg-terminal-bg/60 border border-terminal-border p-2">
                    <span className="text-terminal-muted">Validation: </span>
                    <span className="text-sky-300">{item.validation_verdict}</span>
                  </div>
                  <div className="rounded bg-terminal-bg/60 border border-terminal-border p-2">
                    <span className="text-terminal-muted">Data Quality: </span>
                    <span className="text-white">{a.data_quality}</span>
                  </div>
                </div>

                {a.strategy_candidates.length > 0 && (
                  <div className="space-y-1.5 border-t border-terminal-border pt-2">
                    <div className="text-[11px] font-mono uppercase text-terminal-muted">
                      Strategy Candidates
                    </div>
                    {a.strategy_candidates.map((c) => (
                      <div
                        key={c.strategy_code}
                        className="rounded border border-terminal-border bg-terminal-surface/50 p-2 text-xs space-y-1"
                      >
                        <div className="flex justify-between font-mono text-sky-300">
                          <span>{c.strategy_code}</span>
                          <span>{c.trading_style} · TTL {c.ttl_seconds}s</span>
                        </div>
                        <div className="text-slate-300">{c.rationale}</div>
                        <div className="text-[11px] text-amber-300">Invalidation: {c.invalidation_rule}</div>
                      </div>
                    ))}
                  </div>
                )}

                {a.risk_flags.length > 0 && (
                  <div className="text-[11px] font-mono text-amber-300">
                    Flags: {a.risk_flags.join(", ")}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>
    </AppShell>
  );
}
