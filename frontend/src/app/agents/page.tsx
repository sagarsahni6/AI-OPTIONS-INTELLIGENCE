"use client";

import React, { useEffect, useState } from "react";
import { AppShell } from "@/components/common/AppShell";
import { apiRequest, getStoredAccessToken } from "@/lib/api";

interface AgentCard {
  id: string;
  agent_key: string;
  name: string;
  role_description: string;
  model_profile: string;
  is_enabled: boolean;
  latest_status: string;
  latest_model_id: string | null;
  latest_latency_ms: number | null;
  latest_validation: string | null;
  latest_run_at: string | null;
  latest_output: {
    summary?: string;
    bias?: string;
    confidence?: number;
    warnings?: string[];
    validation_verdict?: string | null;
  } | null;
}

export default function AgentsPage() {
  const [agents, setAgents] = useState<AgentCard[]>([]);
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!getStoredAccessToken()) {
      setNotice("Sign in on /login to monitor all nine specialized AI agents.");
      return;
    }
    apiRequest<AgentCard[]>("/ai/agents")
      .then(setAgents)
      .catch((e) => setNotice(e instanceof Error ? e.message : "Failed to load agents"));
  }, []);

  return (
    <AppShell>
      <div className="space-y-4">
        <div className="border-b border-terminal-border pb-3">
          <h1 className="text-lg font-semibold text-white">AI Agent Monitor (9 Specialized Agents)</h1>
          <p className="text-xs text-terminal-muted">
            Model routing, latency, validation status, and concise evidence-based summaries
          </p>
        </div>

        {notice && (
          <div className="rounded border border-amber-500/40 bg-amber-500/10 text-amber-200 px-3 py-2 text-xs">
            {notice}
          </div>
        )}

        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {agents.map((a) => (
            <div
              key={a.agent_key}
              className="rounded-lg border border-terminal-border bg-terminal-panel p-4 space-y-2.5"
            >
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="text-sm font-semibold text-white">{a.name}</div>
                  <div className="text-[11px] font-mono text-sky-300">{a.model_profile}</div>
                </div>
                <span className="text-[10px] font-mono px-2 py-0.5 rounded border border-terminal-border bg-terminal-bg text-slate-300">
                  {a.latest_status}
                </span>
              </div>

              <p className="text-xs text-terminal-muted">{a.role_description}</p>

              <div className="grid grid-cols-2 gap-1.5 text-[11px] font-mono border-t border-terminal-border/70 pt-2">
                <div>
                  <span className="text-terminal-muted">Model: </span>
                  <span className="text-slate-200 truncate block">{a.latest_model_id || "Default"}</span>
                </div>
                <div>
                  <span className="text-terminal-muted">Latency / Validation: </span>
                  <span className="text-slate-200 block">
                    {a.latest_latency_ms ?? 0}ms · {a.latest_validation || "-"}
                  </span>
                </div>
              </div>

              {a.latest_output?.summary && (
                <div className="rounded border border-terminal-border bg-terminal-bg/60 p-2 text-xs text-slate-300">
                  <div>{a.latest_output.summary}</div>
                  {a.latest_output.validation_verdict && (
                    <div className="mt-1 text-[11px] font-mono text-amber-300">
                      Verdict: {a.latest_output.validation_verdict}
                    </div>
                  )}
                </div>
              )}
            </div>
          ))}
        </div>
      </div>
    </AppShell>
  );
}
